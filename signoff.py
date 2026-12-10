#!/usr/bin/env python3
"""
signoff.py -- close out a day's notebook and make it tamper-evident.

At the end of the day you review what you said, add a line if you want, and sign.
Signing records a digest of that day's entries together with the previous signed
day's digest, so each day's signature depends on every day before it. Change an
entry after it was signed and the day stops matching its own signature; change a
past signature to cover it up and every later day stops matching too.

That is the whole mechanism. It needs no server, no clock you don't control and
no third party -- just the chain and the fact that you keep the database.

    python signoff.py                      # today: what's in it, signed or not
    python signoff.py --day 2026-12-09     # another day
    python signoff.py --sign               # sign today
    python signoff.py --sign --note "ran the split, fridge died"
    python signoff.py --verify             # check every signature in order
    python signoff.py --list 14            # the last fortnight at a glance

What it does NOT do: prove *when* you signed to someone else. The timestamp is
your machine's. It proves the entries haven't changed since, which is the claim
a lab notebook actually needs to make.

Prints ids, counts, dates and hashes -- never note text, so the output is safe
to paste.
"""
import argparse
import hashlib
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta

GENESIS = "0" * 64          # what the first signed day chains to


def init_schema(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS day_signoff (
            day          TEXT PRIMARY KEY,   -- local date, YYYY-MM-DD
            entry_ids    TEXT,               -- the ids covered, comma separated
            entry_count  INTEGER,
            content_hash TEXT,               -- digest of those entries as they read
            prev_hash    TEXT,               -- the previous signed day's chain_hash
            chain_hash   TEXT,               -- sha256(prev_hash + content_hash)
            note         TEXT,               -- your own line about the day
            signed_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")
    conn.commit()


def day_of(row_date):
    """The local day an entry belongs to. recorded_at carries the phone's offset,
    so its first ten characters are already the local date."""
    return str(row_date)[:10]


def day_entries(conn, day):
    """(id, category, content, when) for every live entry of that day, id order."""
    return conn.execute("""
        SELECT id, category, content, COALESCE(recorded_at, timestamp)
        FROM lab_notes
        WHERE deleted_at IS NULL
          AND substr(COALESCE(recorded_at, timestamp), 1, 10) = ?
        ORDER BY id""", (day,)).fetchall()


def content_hash(entries):
    """A digest of the day's entries as they currently read.

    Deliberately covers id, category, content and the recorded time: an edit, a
    recategorisation, a deletion or a Redo all change it. It does not cover the
    transcript, so correcting a misheard word without changing the notes keeps a
    signed day intact -- the notes are what was signed.
    """
    h = hashlib.sha256()
    for note_id, category, content, when in entries:
        h.update(json.dumps([note_id, category or "", content or "", str(when)],
                            ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def chain_hash(prev_hash, content):
    return hashlib.sha256((prev_hash + content).encode("utf-8")).hexdigest()


def last_signed(conn, before_day=None):
    """The most recently signed day, optionally the latest one before a date."""
    if before_day:
        return conn.execute("SELECT day, chain_hash FROM day_signoff WHERE day < ? "
                            "ORDER BY day DESC LIMIT 1", (before_day,)).fetchone()
    return conn.execute("SELECT day, chain_hash FROM day_signoff "
                        "ORDER BY day DESC LIMIT 1").fetchone()


def status(conn, day):
    """What the notebook knows about one day, without changing anything."""
    entries = day_entries(conn, day)
    now = content_hash(entries)
    row = conn.execute("SELECT entry_ids, entry_count, content_hash, prev_hash, chain_hash, "
                       "note, signed_at FROM day_signoff WHERE day = ?", (day,)).fetchone()
    out = {"day": day, "entry_count": len(entries),
           "entry_ids": [e[0] for e in entries], "content_hash": now, "signed": False}
    if not row:
        return out
    ids, count, signed_content, prev, chain, note, signed_at = row
    out.update(signed=True, signed_at=signed_at, note=note, chain_hash=chain,
               prev_hash=prev, signed_entry_count=count,
               signed_entry_ids=[int(i) for i in ids.split(",") if i],
               unchanged=(signed_content == now))
    return out


def sign_day(conn, day, note=None, force=False):
    """Sign a day. Signing again is refused unless force, which re-signs in place
    and leaves the chain consistent from that day forward."""
    existing = conn.execute("SELECT content_hash FROM day_signoff WHERE day = ?", (day,)).fetchone()
    if existing and not force:
        raise ValueError(f"{day} is already signed (use --force to sign it again)")
    entries = day_entries(conn, day)
    if not entries:
        raise ValueError(f"nothing to sign: no entries on {day}")
    content = content_hash(entries)
    prev_row = last_signed(conn, before_day=day)
    prev = prev_row[1] if prev_row else GENESIS
    chain = chain_hash(prev, content)
    with conn:
        conn.execute("""
            INSERT INTO day_signoff (day, entry_ids, entry_count, content_hash, prev_hash,
                                     chain_hash, note, signed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(day) DO UPDATE SET entry_ids = excluded.entry_ids,
                entry_count = excluded.entry_count, content_hash = excluded.content_hash,
                prev_hash = excluded.prev_hash, chain_hash = excluded.chain_hash,
                note = excluded.note, signed_at = CURRENT_TIMESTAMP""",
            (day, ",".join(str(e[0]) for e in entries), len(entries), content, prev, chain, note))
    return status(conn, day)


def verify(conn):
    """Walk every signed day oldest first. Returns (days_checked, problems).

    A problem is (day, what) where what is 'entries changed since signing' or
    'chain broken: expected <hash>' -- the first means that day's notes were
    edited after it was signed, the second means an earlier signature was
    altered, which breaks every day after it.
    """
    rows = conn.execute("SELECT day, content_hash, prev_hash, chain_hash FROM day_signoff "
                        "ORDER BY day").fetchall()
    problems, prev = [], GENESIS
    for day, signed_content, stored_prev, stored_chain in rows:
        if stored_prev != prev:
            problems.append((day, f"chain broken: expected prev {prev[:12]}"))
        elif chain_hash(stored_prev, signed_content) != stored_chain:
            problems.append((day, "chain broken: this day's hash doesn't match its own contents"))
        if content_hash(day_entries(conn, day)) != signed_content:
            problems.append((day, "entries changed since signing"))
        prev = stored_chain
    return len(rows), problems


# --- CLI ---------------------------------------------------------------------
def describe(st):
    line = f"{st['day']}: {st['entry_count']} entr{'y' if st['entry_count'] == 1 else 'ies'}"
    if not st["signed"]:
        return line + "  -- not signed"
    mark = "unchanged since signing" if st["unchanged"] else "CHANGED SINCE SIGNING"
    line += f"  -- signed {st['signed_at']}, {mark}"
    if st["entry_count"] != st.get("signed_entry_count"):
        line += f" ({st['signed_entry_count']} at the time)"
    return line + f"\n  chain {st['chain_hash'][:16]}  <- prev {st['prev_hash'][:16]}"


def main():
    ap = argparse.ArgumentParser(description="Sign off a day of the notebook.")
    ap.add_argument("--day", help="YYYY-MM-DD (default: today)")
    ap.add_argument("--sign", action="store_true", help="sign the day")
    ap.add_argument("--note", help="a line of your own about the day")
    ap.add_argument("--force", action="store_true", help="sign a day that's already signed")
    ap.add_argument("--verify", action="store_true", help="check every signature in order")
    ap.add_argument("--list", type=int, metavar="N", help="show the last N days")
    ap.add_argument("--db")
    ap.add_argument("--out", help="write the result to this file as JSON, for the notebook UI")
    args = ap.parse_args()

    try:
        from lit_worker import load_env_file, resolve_db
        load_env_file()
        db = resolve_db(args.db)
    except Exception:
        base = (os.getenv("NOTES_DIR") or os.getenv("NOTEINATOR_BASE_DIR")
                or os.path.join(os.path.expanduser("~"), "noteinator-data"))
        db = args.db or os.path.join(base, "lab_notebook.db")
    conn = sqlite3.connect(db)
    init_schema(conn)
    day = args.day or datetime.now().strftime("%Y-%m-%d")

    # The notebook UI asks for JSON and reads it from a file, the same contract
    # notebook_query.py uses: one object, written whole, errors as a sentence.
    if args.out:
        try:
            if args.verify:
                checked, problems = verify(conn)
                result = {"mode": "verify", "days": checked,
                          "problems": [{"day": d, "what": w} for d, w in problems]}
            elif args.sign:
                result = {"mode": "sign", **sign_day(conn, day, args.note, args.force)}
            else:
                result = {"mode": "status", **status(conn, day)}
            result["ok"] = True
        except Exception as e:
            result = {"ok": False, "mode": "sign" if args.sign else "status",
                      "day": day, "error": str(e)[:300]}
        tmp = args.out + ".part"
        with open(tmp, "w") as f:
            json.dump(result, f)
        os.replace(tmp, args.out)
        return 0 if result["ok"] else 1

    if args.verify:
        checked, problems = verify(conn)
        if not problems:
            print(f"{checked} signed day(s), chain intact")
            return 0
        print(f"{checked} signed day(s), {len(problems)} problem(s):")
        for d, what in problems:
            print(f"  {d}: {what}")
        return 1

    if args.list:
        today = datetime.now()
        for i in range(args.list - 1, -1, -1):
            d = (today - timedelta(days=i)).strftime("%Y-%m-%d")
            st = status(conn, d)
            if st["entry_count"] or st["signed"]:
                print(describe(st))
        return 0

    if args.sign:
        try:
            st = sign_day(conn, day, args.note, args.force)
        except ValueError as e:
            print(f"not signed -- {e}")
            return 1
        print("signed.\n" + describe(st))
        return 0

    print(describe(status(conn, day)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
