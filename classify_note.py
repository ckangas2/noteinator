#!/usr/bin/env python3
"""File a typed note the way a recording is filed, without rewriting it.

A recording goes through extraction, which decides its category and whether it
is worth looking up in the literature. A note typed into the notebook is already
written, so its text is left exactly as typed -- but the same model still reads
it to answer those two questions, so a typed note behaves like any other entry
afterwards.

    python3 classify_note.py --db lab_notebook.db --id 912 --fill category,lit

--fill says which answers to take; anything chosen by hand in the dialog is left
alone. The literature worker is started at the end, exactly as scribe starts it
after saving a recording: it embeds the note for Ask and Related, and searches
it if this pass flagged it.

Nothing here is allowed to lose the note. It is already saved before this runs;
if the model is down or says something unusable, the note keeps the category it
was given and simply isn't flagged for a search.
"""
import argparse
import logging
import os
import shlex
import sqlite3
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
logger = logging.getLogger("classify_note")


def classify(text):
    """Ask the extraction model to read the note. Returns (category, lit_query).

    Only the first entry is used: a typed note is one note, however many the
    model would have split a rambling recording into.
    """
    from extract import llm_extract_notes

    entries = llm_extract_notes(text) or []
    if not entries:
        return None, None
    # When the model can't be reached, extraction hands back the whole text as one
    # General entry rather than failing, so a recording is never lost. That is not
    # an answer to either question here, so treat it as none.
    if (len(entries) == 1 and entries[0].get("category") == "General"
            and (entries[0].get("content") or "").strip() == text.strip()):
        logger.info("the model didn't answer; leaving the note as typed")
        return None, None
    first = entries[0]
    category = first.get("category") or None
    query = None
    for entry in entries:                      # the first entry worth looking up
        if entry.get("needs_lit_search") and (entry.get("lit_query") or "").strip():
            query = entry["lit_query"].strip()
            break
    return category, query


def apply_to_note(db, note_id, fill, category, query):
    """Write back only what was asked for, and only to a note that still exists."""
    sets, params = [], []
    if "category" in fill and category:
        sets.append("category = ?")
        params.append(category)
    if "lit" in fill and query:
        sets.append("needs_lit_search = ?")
        params.append(1)
        sets.append("lit_query = ?")
        params.append(query)
    if not sets:
        return False
    conn = sqlite3.connect(db)
    try:
        with conn:
            changed = conn.execute(
                f"UPDATE lab_notes SET {', '.join(sets)} WHERE id = ? AND deleted_at IS NULL",
                (*params, note_id)).rowcount
    finally:
        conn.close()
    return changed > 0


def note_text(db, note_id):
    conn = sqlite3.connect(db)
    try:
        row = conn.execute(
            "SELECT COALESCE(raw_transcript, content) FROM lab_notes "
            "WHERE id = ? AND deleted_at IS NULL", (note_id,)).fetchone()
    finally:
        conn.close()
    return row[0] if row else None


def trigger_lit_worker(db):
    """Start the worker on this database, the way scribe does after a recording.

    Fire and forget: a login shell, so it sees the same environment a terminal
    does, and its output goes to the log beside the database.
    """
    if os.getenv("NOTEINATOR_LIT_TRIGGER", "1") == "0":
        return False
    script = os.path.join(HERE, "lit_worker.py")
    if not os.path.exists(script):
        return False
    log_path = os.path.join(os.path.dirname(os.path.abspath(db)), "lit_worker.log")
    cmd = (f"python3 {shlex.quote(script)} --db {shlex.quote(os.path.abspath(db))} "
           f"--limit 3 >> {shlex.quote(log_path)} 2>&1")
    try:
        subprocess.Popen(["/bin/bash", "-lc", cmd], start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except Exception as exc:
        logger.warning("could not start the literature worker: %s", exc)
        return False


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--db", required=True)
    ap.add_argument("--id", type=int, required=True)
    ap.add_argument("--fill", default="category,lit",
                    help="which answers to take from the model: category, lit, or both")
    ap.add_argument("--no-trigger", action="store_true",
                    help="don't start the literature worker afterwards")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    # The notebook UI is started by systemd without the Ollama model in its
    # environment, and it is the UI that launches this. So read noteinator.env
    # first, the way the worker and Ask do; the environment still wins over it.
    from lit_worker import load_env_file
    load_env_file()

    fill = {part.strip() for part in args.fill.split(",") if part.strip()}
    text = note_text(args.db, args.id)
    if not text:
        logger.warning("note %s is not there any more; nothing to do", args.id)
        return 0

    category = query = None
    try:
        category, query = classify(text)
        logger.info("note %s read as %s, %s", args.id, category or "no category",
                    "worth looking up" if query else "nothing to look up")
    except Exception as exc:
        # The note is already saved. Keep it as typed rather than fail.
        logger.warning("note %s could not be read by the model (%s); leaving it as typed",
                       args.id, type(exc).__name__)

    try:
        apply_to_note(args.db, args.id, fill, category, query)
    except sqlite3.Error as exc:
        logger.warning("note %s could not be updated: %s", args.id, exc)

    if not args.no_trigger:
        trigger_lit_worker(args.db)
    return 0


if __name__ == "__main__":
    sys.exit(main())
