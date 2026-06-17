#!/usr/bin/env python3
"""wachat — CLI pour exports WhatsApp → SQLite."""

import argparse
import hashlib
import re
import sqlite3
import sys
import zipfile
from datetime import datetime, date
from pathlib import Path

DB = Path.home() / ".wachat" / "db.sqlite"
EXPORTS = Path.home() / "Documents" / "wachat" / "exports"

# Patterns WhatsApp : iOS et Android
# Android: 01/15/2024, 14:32 - Sender: message
# iOS:     [15/01/2024, 14:32:00] Sender: message
_ANDROID = re.compile(
    r'^(\d{1,2}/\d{1,2}/\d{2,4}),\s+(\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AP]M)?)\s+-\s+([^:]+?):\s+(.+)$'
)
_IOS = re.compile(
    r'^\[(\d{1,2}/\d{1,2}/\d{2,4}),?\s+(\d{1,2}:\d{2}:\d{2})\]\s+([^:]+?):\s+(.+)$'
)
_SYSTEM = re.compile(
    r'(Messages and calls are end-to-end encrypted|added|removed|left|joined|changed|created|image omitted|video omitted|audio omitted|sticker omitted|GIF omitted|document omitted)',
    re.IGNORECASE
)
_MEDIA = re.compile(r'^<[^>]+>$|omitted$', re.IGNORECASE)


def get_db():
    DB.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY,
            conversation_id TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            sender TEXT NOT NULL,
            body TEXT NOT NULL,
            hash TEXT NOT NULL UNIQUE
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_conv ON messages(conversation_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ts ON messages(timestamp)")
    conn.commit()
    return conn


def _parse_dt(date_str, time_str):
    date_str = date_str.strip()
    time_str = time_str.strip()
    for fmt in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%m/%d/%Y %H:%M:%S",
                "%m/%d/%Y %H:%M", "%d/%m/%y %H:%M:%S", "%d/%m/%y %H:%M",
                "%m/%d/%y %H:%M:%S", "%m/%d/%y %H:%M"):
        try:
            return datetime.strptime(f"{date_str} {time_str}", fmt).isoformat()
        except ValueError:
            pass
    return None


def parse_lines(lines):
    msgs = []
    current = None
    for line in lines:
        line = line.rstrip('\n')
        m = _ANDROID.match(line) or _IOS.match(line)
        if m:
            d, t, sender, body = m.groups()
            ts = _parse_dt(d, t)
            if ts is None:
                continue
            if _SYSTEM.search(body) or _SYSTEM.search(sender):
                current = None
                continue
            if _MEDIA.search(body.strip()):
                current = None
                continue
            current = {"ts": ts, "sender": sender.strip(), "body": body.strip()}
            msgs.append(current)
        elif current and line.startswith(' '):
            # continuation line
            current["body"] += '\n' + line.strip()
    return msgs


def conv_id_from_filename(name):
    # strip .txt, normalize
    stem = Path(name).stem
    # WhatsApp exports: "WhatsApp Chat with Foo Bar" → "foo_bar"
    for prefix in ("WhatsApp Chat with ", "WhatsApp-Verlauf mit ", "Discussion WhatsApp avec "):
        if stem.startswith(prefix):
            stem = stem[len(prefix):]
            break
    return re.sub(r'\s+', '_', stem.strip().lower())


def cmd_ingest(args):
    src = Path(args.file)
    if not src.exists():
        sys.exit(f"Fichier introuvable : {src}")

    files_to_parse = []  # list of (conv_id, lines)

    if src.suffix.lower() == '.zip':
        conv_id = args.name or conv_id_from_filename(src.name)
        with zipfile.ZipFile(src) as zf:
            for name in zf.namelist():
                if name.endswith('.txt'):
                    lines = zf.read(name).decode('utf-8', errors='replace').splitlines()
                    files_to_parse.append((conv_id, lines))
    else:
        conv_id = args.name or conv_id_from_filename(src.name)
        lines = src.read_text(encoding='utf-8', errors='replace').splitlines()
        files_to_parse.append((conv_id, lines))

    conn = get_db()
    total_ingested = 0
    total_dupes = 0

    for conv_id, lines in files_to_parse:
        msgs = parse_lines(lines)
        ingested = dupes = 0
        for msg in msgs:
            h = hashlib.sha1(f"{conv_id}|{msg['ts']}|{msg['sender']}|{msg['body']}".encode()).hexdigest()
            try:
                conn.execute(
                    "INSERT INTO messages(conversation_id,timestamp,sender,body,hash) VALUES(?,?,?,?,?)",
                    (conv_id, msg['ts'], msg['sender'], msg['body'], h)
                )
                ingested += 1
            except sqlite3.IntegrityError:
                dupes += 1
        conn.commit()

        if msgs:
            timestamps = [m['ts'] for m in msgs]
            period = f"{min(timestamps)[:10]} → {max(timestamps)[:10]}"
        else:
            period = "—"

        print(f"[{conv_id}] ingérés={ingested} doublons={dupes} période={period}")
        total_ingested += ingested
        total_dupes += dupes

    conn.close()
    if len(files_to_parse) > 1:
        print(f"\nTotal : {total_ingested} ingérés, {total_dupes} doublons")


def cmd_list(args):
    conn = get_db()
    rows = conn.execute("""
        SELECT conversation_id,
               COUNT(*) as n,
               MIN(timestamp) as first,
               MAX(timestamp) as last
        FROM messages
        GROUP BY conversation_id
        ORDER BY last DESC
    """).fetchall()
    conn.close()
    if not rows:
        print("Aucune conversation.")
        return
    for r in rows:
        print(f"{r[0]:40s}  {r[1]:>5} msgs  {r[2][:10]} → {r[3][:10]}")


def cmd_chunks(args):
    conn = get_db()
    rows = conn.execute(
        "SELECT timestamp, sender, body FROM messages WHERE conversation_id=? ORDER BY timestamp",
        (args.conversation_id,)
    ).fetchall()
    conn.close()

    if not rows:
        sys.exit(f"Conversation introuvable : {args.conversation_id}")

    max_tokens = args.max_tokens
    period = args.by_period or 'month'

    # build alias map: sorted unique senders → A, B, C…
    senders = sorted({r[1] for r in rows})
    alias = {s: chr(65 + i) for i, s in enumerate(senders)}
    header_lines = ["Participants:"] + [f"  {v} = {k}" for k, v in alias.items()] + [""]

    def period_key(ts):
        d = ts[:10]
        if period == 'year':  return d[:4]
        if period == 'week':  return datetime.fromisoformat(ts[:19]).strftime('%Y-W%W')
        return d[:7]

    from itertools import groupby
    import shutil
    out_dir = EXPORTS / args.conversation_id
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)

    def flush_chunk(lines, pkey, chunk_n):
        fname = out_dir / f"{pkey}_part{chunk_n:02d}.txt"
        content = '\n'.join(header_lines + lines)
        fname.write_text(content, encoding='utf-8')
        print(f"  {fname.name}  ({len(content)//4} tokens)")

    for pkey, group in groupby(rows, key=lambda r: period_key(r[0])):
        lines, tokens, chunk_n = [], 0, 1
        for ts, sender, body in group:
            short_ts = ts[5:16].replace('T', ' ')
            line = f"[{short_ts}] {alias[sender]}: {body}"
            t = len(line) // 4
            if lines and tokens + t > max_tokens:
                flush_chunk(lines, pkey, chunk_n)
                lines, tokens, chunk_n = [], 0, chunk_n + 1
            lines.append(line)
            tokens += t
        if lines:
            flush_chunk(lines, pkey, chunk_n)


def cmd_delta(args):
    conn = get_db()
    if args.since:
        since = args.since
    else:
        # last ingest = max timestamp already in DB for this conv
        row = conn.execute(
            "SELECT MAX(timestamp) FROM messages WHERE conversation_id=?",
            (args.conversation_id,)
        ).fetchone()
        since = row[0][:10] if row and row[0] else '1970-01-01'

    rows = conn.execute(
        "SELECT timestamp, sender, body FROM messages WHERE conversation_id=? AND timestamp>=? ORDER BY timestamp",
        (args.conversation_id, since)
    ).fetchall()
    conn.close()

    if not rows:
        print("Rien de nouveau.")
        return

    EXPORTS.mkdir(parents=True, exist_ok=True)
    fname = EXPORTS / f"{args.conversation_id}_delta_{since}.txt"
    lines = [f"[{r[0][:16]}] {r[1]}: {r[2]}" for r in rows]
    fname.write_text('\n'.join(lines), encoding='utf-8')
    print(f"{fname}  ({len(rows)} messages depuis {since})")


def main():
    p = argparse.ArgumentParser(prog='wachat')
    sub = p.add_subparsers(dest='cmd', required=True)

    pi = sub.add_parser('ingest')
    pi.add_argument('file')
    pi.add_argument('--name')

    sub.add_parser('list')

    pc = sub.add_parser('chunks')
    pc.add_argument('conversation_id')
    pc.add_argument('--by-period', choices=['month', 'week', 'year'], default='month')
    pc.add_argument('--max-tokens', type=int, default=100000)

    pd = sub.add_parser('delta')
    pd.add_argument('conversation_id')
    pd.add_argument('--since')

    args = p.parse_args()
    {'ingest': cmd_ingest, 'list': cmd_list, 'chunks': cmd_chunks, 'delta': cmd_delta}[args.cmd](args)


if __name__ == '__main__':
    main()
