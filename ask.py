#!/usr/bin/env python3
"""
ask.py - ask your notebook a question. The answer comes from your own entries,
retrieved by meaning and written by your local model, with the entry ids cited.

    python ask.py "what have I decided about the wash buffer?"
    python ask.py --sources "plate reader trouble"        # just the closest entries
    python ask.py -k 15 "everything about the incubator"  # consider more entries

This prints note text: it's your notebook, in your own terminal. Everything stays
on this machine. Settings come from the environment or ~/noteinator.env.
"""
import argparse
import sqlite3
import textwrap

import memory
from lit_worker import resolve_db      # importing this also loads ~/noteinator.env


def main():
    ap = argparse.ArgumentParser(description="Ask your notebook a question.")
    ap.add_argument("question")
    ap.add_argument("-k", type=int, default=8, help="how many entries to consider (default 8)")
    ap.add_argument("--sources", action="store_true", help="list the closest entries, skip the answer")
    ap.add_argument("--db")
    args = ap.parse_args()

    conn = sqlite3.connect(resolve_db(args.db))
    memory.init_schema(conn)
    waiting = len(memory.stale_entries(conn))
    if waiting:
        print(f"(embedding {waiting} new or changed entr{'y' if waiting == 1 else 'ies'} first...)")
        memory.embed_pending(conn)

    if args.sources:
        vectors = memory.load_vectors(conn)
        q = memory.unpack(memory.pack(memory.embed([args.question])[0]))
        ids = [nid for _, nid in memory.nearest(vectors, q, args.k)]
        rows = {r[0]: r for r in conn.execute(
            f"SELECT id, COALESCE(recorded_at, timestamp), category, content FROM lab_notes "
            f"WHERE id IN ({','.join('?' * len(ids))})", ids)} if ids else {}
        sources = [(score, *rows[nid]) for score, nid in memory.nearest(vectors, q, args.k) if nid in rows]
    else:
        answer, sources = memory.ask(conn, args.question, args.k)
        print("\n" + "\n".join(textwrap.fill(p, 88) for p in answer.split("\n")) + "\n")

    print("Sources:")
    for score, nid, date, category, content in sources:
        print(f"  [#{nid}] {str(date)[:10]}  {category:<11} {score:.2f}  "
              f"{textwrap.shorten(content or '', 70)}")


if __name__ == "__main__":
    main()
