#!/usr/bin/env python3
"""
notebook_query.py -- what the notebook UI calls to ask a question or find related
entries. Writes one JSON object to a file, so the notebook can start this in the
background and poll for the answer instead of freezing while a local model thinks.

    python notebook_query.py --mode ask     --question "the wash buffer?" --out /tmp/a.json
    python notebook_query.py --mode related --id 912 --out /tmp/r.json

Output, always one object:

    {"ok": true,  "mode": "ask", "answer": "...", "sources": [{id, date, category,
     content, score}, ...], "model": "...", "seconds": 12.4}
    {"ok": false, "error": "a sentence the notebook can show"}

Everything stays on this machine: the only calls are to Ollama. Settings come
from the environment or ~/noteinator.env, the same as the worker.
"""
import argparse
import json
import os
import sqlite3
import sys
import time

import memory

# Below this similarity, two entries aren't worth calling related. At most six
# are shown either way, closest first; memory.py --stats shows the spread of
# similarities in your own notebook if this needs tuning.
DEFAULT_RELATED_MIN = 0.5


def related_min():
    try:
        return float(os.getenv("NOTEINATOR_RELATED_MIN", DEFAULT_RELATED_MIN))
    except ValueError:
        return DEFAULT_RELATED_MIN


def row_fields(conn, ids):
    """{id: (date, category, content)} for the ids given."""
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    return {r[0]: r[1:] for r in conn.execute(
        f"SELECT id, COALESCE(recorded_at, timestamp), category, content "
        f"FROM lab_notes WHERE id IN ({marks})", list(ids))}


def as_sources(conn, hits, drop_duplicates_of=None):
    """Turn (score, id) pairs into JSON-ready entries, newest wording first.

    Entries whose text is identical to one already listed -- or to the entry
    being asked about -- are dropped, so a recording said twice doesn't fill the
    list with the same words three times.
    """
    fields = row_fields(conn, [nid for _, nid in hits])
    seen = set()
    if drop_duplicates_of is not None:
        anchor = row_fields(conn, [drop_duplicates_of]).get(drop_duplicates_of)
        if anchor:
            seen.add(memory.text_hash(memory.entry_text(anchor[1], anchor[2])))
    out = []
    for score, nid in hits:
        if nid not in fields:
            continue
        date, category, content = fields[nid]
        key = memory.text_hash(memory.entry_text(category, content))
        if key in seen:
            continue
        seen.add(key)
        out.append({"id": nid, "date": str(date)[:10], "category": category,
                    "content": content, "score": round(score, 3)})
    return out


def do_ask(conn, question, k):
    answer, hits = memory.ask(conn, question, k)
    return {"mode": "ask", "answer": answer,
            "sources": as_sources(conn, [(s, nid) for s, nid, *_ in hits]),
            "model": os.getenv("OLLAMA_MODEL", "")}


def do_related(conn, note_id, k):
    floor = related_min()
    hits = [(s, nid) for s, nid in memory.related(conn, note_id, k=k * 3) if s >= floor]
    return {"mode": "related", "id": note_id, "threshold": floor,
            "sources": as_sources(conn, hits, drop_duplicates_of=note_id)[:k]}


def main():
    ap = argparse.ArgumentParser(description="Answer a notebook question, or find related entries.")
    ap.add_argument("--mode", choices=("ask", "related"), required=True)
    ap.add_argument("--question")
    ap.add_argument("--id", type=int)
    ap.add_argument("-k", type=int, default=8)
    ap.add_argument("--db")
    ap.add_argument("--out", required=True, help="where to write the JSON result")
    args = ap.parse_args()

    started = time.time()
    try:
        from lit_worker import load_env_file, resolve_db
        load_env_file()
        conn = sqlite3.connect(resolve_db(args.db))
        memory.init_schema(conn)
        if args.mode == "ask":
            if not (args.question or "").strip():
                raise ValueError("ask what?")
            result = do_ask(conn, args.question.strip(), args.k)
        else:
            if args.id is None:
                raise ValueError("--id is required for related")
            result = do_related(conn, args.id, args.k)
        result.update(ok=True, seconds=round(time.time() - started, 1))
    except Exception as e:
        # The notebook shows this, so it has to read as a sentence, and must not
        # carry a token or a file path from a traceback.
        kind = type(e).__name__
        result = {"ok": False, "mode": args.mode, "seconds": round(time.time() - started, 1),
                  "error": f"{kind}: {e}"[:300]}

    tmp = args.out + ".part"          # written then moved, so the UI never reads half a file
    with open(tmp, "w") as f:
        json.dump(result, f)
    os.replace(tmp, args.out)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
