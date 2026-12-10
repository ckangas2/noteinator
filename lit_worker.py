#!/usr/bin/env python3
"""
lit_worker.py - hand flagged notes to an openclaw agent for a literature pass.

scribe_v12 sets needs_lit_search / lit_query on each entry. This walks the
flagged rows, sends each to an agent with a prompt chosen by category, and
stores the markdown that comes back. The agent uses whatever tools it has --
abstractinator, web search, whatever -- and answers with inline citation links.

The prompts are deliberately tight. An open-ended "search the literature for X"
sent pig_2-0 into 49 turns and a timeout, so every prompt here carries a tool
budget, a word budget, and an explicit instruction to answer in this turn
rather than end with a plan.

Idempotent: one run row per note, retried up to MAX_ATTEMPTS on failure.

Redo: the notebook's Redo button tags a recording's rows with a redo_request.
Each run handles those first -- re-extracts the entries from the transcript as
it reads now (after a misheard word was corrected, say), replaces the old
literature results, and searches again. What it replaces is archived in
extraction_history, which the notebook shows under Versions. Requests that arrive while a run is
busy are picked up before it exits.

Memory: each run also keeps memory.py's embeddings current, so every entry can
be found by meaning. That's why scribe starts the worker after every new note,
not just flagged ones.

Settings missing from the environment are read from noteinator.env, so the
worker behaves the same whether scribe, the timer or the notebook started it.

    python lit_worker.py --dry-run           # print the prompts, call nothing
    python lit_worker.py --limit 3           # process at most 3 notes
    python lit_worker.py --agent pig_2-0     # try a different agent
"""
import argparse
import fcntl
import json
import logging
import os
import sqlite3
import sys
import urllib.error
import urllib.request

from extract import extract_entries
import memory


def load_env_file():
    """Fill in settings this process was started without.

    scribe and the systemd timer hand the worker a full environment, but the
    notebook UI runs without the gateway token or the Ollama model. So read
    noteinator.env and set only what is missing -- the environment always wins.
    """
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (os.getenv("NOTEINATOR_ENV_FILE"),
                 os.path.join(os.path.expanduser("~"), "noteinator.env"),
                 os.path.join(here, "noteinator.env")):
        if not path or not os.path.isfile(path):
            continue
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.removeprefix("export ").split("=", 1)
                key, value = key.strip(), value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                    value = value[1:-1]
                os.environ.setdefault(key, value)
        return path
    return None


ENV_FILE = load_env_file()   # before any setting below is read

LOCKFILE = os.path.join(os.path.expanduser("~"), ".noteinator-lit.lock")
DEFAULT_AGENT = os.getenv("OPENCLAW_AGENT", "grounded-pig")

# The Gateway's OpenAI-compatible endpoint. Agents are addressed as
# openclaw/<agentId>. This takes the bearer token directly, which sidesteps the
# CLI's secret-reference resolution -- that only works from an interactive
# session and fails inside a systemd service.
GATEWAY_URL = os.getenv("OPENCLAW_GATEWAY_URL", "http://127.0.0.1:18789")
GATEWAY_TOKEN = os.getenv("OPENCLAW_GATEWAY_TOKEN", "")
DEFAULT_TIMEOUT = 600
MAX_ATTEMPTS = 3

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("lit")


# --- PROMPTS -----------------------------------------------------------------
# Shared rules first: these are what stop the agent exploring forever.
RULES = """
Rules, which matter more than completeness:
- Use at most 3 tool calls. Prefer the abstractinator literature search.
- Do not refine or repeat a search that already returned results.
- Answer IN THIS TURN. Do not reply with a plan, an outline, or a promise to
  continue. If you have partial results when you reach the tool budget, write
  the answer from what you have.
- Cite with inline markdown links: [paper title](url). Every factual claim must
  point at something you actually retrieved this turn. Do not cite from memory.
- If you found nothing relevant, say exactly that and name the search terms you
  tried. An honest miss is more useful than a vague answer.
- A search that ran and matched nothing IS a result. Report it as a zero, not as
  unverified. Never guess that a database is down or having an outage: every
  search result carries a status for each database it queried (ok, partial or
  failed) and how many matches that database reported, so say what the status
  said instead of speculating.
- Records are drawn in equal shares from the databases that have hits, so a
  narrow phrase can fill every slot with papers and leave no room for grants or
  trials. If funding or trials matter for this note, spend one call with
  sources="grants" or sources="trials" rather than reporting the gap.
- Under 200 words. Markdown. No preamble, no sign-off.
- End with one last line, exactly in this shape:
  Searched: term one; term two
  List the terms you actually passed to the search tool, in the order you tried
  them, separated by semicolons -- not a description of what you looked for. Add
  the sources in brackets after a term when you restricted them, e.g.
  "cavitation peristaltic pump (grants)". This line is shown with the briefing, so
  it must be the real terms even when they found nothing.
"""

CATEGORY_PROMPTS = {
    "Idea": """A researcher recorded this idea at the bench:

"{content}"

Search terms: {query}

Tell them, briefly:
1. **Known already?** Has this been done or published? Link the closest work.
2. **Nearest prior art.** Two or three papers, with one line each on what they
   actually did and how it differs from the idea above.
3. **Anyone funded on it?** Check grant records if you can reach them.

End with a one-line verdict: CROWDED, SOME PRIOR WORK, or LITTLE FOUND.
""" + RULES,

    "Protocol": """A researcher described this protocol step at the bench:

"{content}"

Search terms: {query}

Tell them, briefly:
1. **Published versions.** Two or three validated or widely used protocols for
   this, linked.
2. **Key parameters** those sources use, where they differ from what was said
   above (concentrations, timings, temperatures).
3. **Common pitfalls** named in the sources.
""" + RULES,

    "Observation": """A researcher recorded this observation at the bench:

"{content}"

Search terms: {query}

Tell them, briefly:
1. **Reported before?** Has anyone described this effect or artifact? Link it.
2. **Likely explanations** that the literature actually offers, with links.

If nothing matches, say so plainly rather than reaching for something adjacent.
""" + RULES,
}

FALLBACK_PROMPT = """A researcher recorded this note at the bench:

"{content}"

Search terms: {query}

Give them a short literature briefing: what is known, with linked sources.
""" + RULES


def build_prompt(category, content, query):
    tmpl = CATEGORY_PROMPTS.get(category, FALLBACK_PROMPT)
    return tmpl.format(content=content.strip(), query=query.strip())


# --- DB ----------------------------------------------------------------------
def resolve_db(explicit=None) -> str:
    if explicit:
        return explicit
    base = (os.getenv("NOTES_DIR") or os.getenv("NOTEINATOR_BASE_DIR")
            or os.path.join(os.path.expanduser("~"), "noteinator-data"))
    return os.path.join(base, "lab_notebook.db")


def init_schema(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS note_literature (
            lit_id     INTEGER PRIMARY KEY AUTOINCREMENT,
            parent_id  INTEGER NOT NULL UNIQUE,
            category   TEXT,
            query      TEXT,
            response   TEXT,              -- markdown with inline citation links
            agent      TEXT,
            status     TEXT,
            attempts   INTEGER DEFAULT 0,
            ran_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(parent_id) REFERENCES lab_notes(id)
        )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_lit_parent ON note_literature(parent_id)")
    # What a Redo replaced: one row per old entry, grouped by the Redo that
    # replaced it. The notebook shows these under Versions (app.R creates it too).
    conn.execute("""
        CREATE TABLE IF NOT EXISTS extraction_history (
            archive_id     INTEGER PRIMARY KEY AUTOINCREMENT,
            anchor_id      INTEGER,     -- the recording's lowest id, where Versions looks
            redo_request   TEXT,        -- rows replaced by the same Redo share this
            note_id        INTEGER,     -- the lab_notes row this was
            category       TEXT,
            content        TEXT,
            lit_query      TEXT,
            lit_response   TEXT,        -- the literature briefing, if one succeeded
            lit_agent      TEXT,
            lit_ran_at     TEXT,
            raw_transcript TEXT,        -- the transcript it was extracted from
            archived_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")
    memory.init_schema(conn)
    # Written by the notebook's Redo button (app.R creates them too).
    cols = {r[1] for r in conn.execute("PRAGMA table_info(lab_notes)")}
    for col in ("redo_request", "redo_requested_at"):
        if col not in cols:
            conn.execute(f"ALTER TABLE lab_notes ADD COLUMN {col} TEXT")
    conn.commit()


def pending_notes(conn, limit):
    """Flagged notes with no successful pass yet, under the attempt ceiling."""
    return conn.execute("""
        SELECT l.id, l.category, l.content, l.lit_query,
               COALESCE(x.attempts, 0) AS attempts
        FROM lab_notes l
        LEFT JOIN note_literature x ON x.parent_id = l.id
        WHERE l.needs_lit_search = 1
          AND l.lit_query IS NOT NULL AND TRIM(l.lit_query) != ''
          AND l.deleted_at IS NULL
          AND (x.parent_id IS NULL
               OR (x.status != 'ok' AND COALESCE(x.attempts, 0) < ?))
        ORDER BY l.id DESC
        LIMIT ?""", (MAX_ATTEMPTS, limit)).fetchall()


def store(conn, note_id, category, query, response, agent, status, attempts):
    with conn:
        conn.execute("""
            INSERT INTO note_literature
                (parent_id, category, query, response, agent, status, attempts, ran_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(parent_id) DO UPDATE SET
                category = excluded.category,
                query    = excluded.query,
                response = excluded.response,
                agent    = excluded.agent,
                status   = excluded.status,
                attempts = excluded.attempts,
                ran_at   = CURRENT_TIMESTAMP
        """, (note_id, category, query, response, agent, status, attempts))


# --- REDO --------------------------------------------------------------------
def open_redo_requests(conn):
    return [r[0] for r in conn.execute(
        "SELECT DISTINCT redo_request FROM lab_notes "
        "WHERE redo_request IS NOT NULL AND deleted_at IS NULL")]


def _table_exists(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (name,)).fetchone() is not None


def rebuild_entries(conn, request):
    """Re-extract one recording's entries from its current transcript.

    The old entries and their literature are archived in extraction_history
    first, in the same transaction, so a Redo never loses anything.

    Rows are updated in place, so their ids -- and the tags, attachments and
    edit history hanging off them -- survive. Extra entries become new rows;
    rows no longer needed are soft-deleted after their tags, attachments and
    history move to the recording's first (lowest-id) row, which is where the
    notebook anchors a recording. Old literature results are cleared.

    Returns the recording's row ids afterwards, or None if nothing changed.
    Raises if the LLM fails, so a bad call never overwrites good entries.
    """
    rows = conn.execute(
        "SELECT id, timestamp, recorded_at, audio_file, raw_transcript, content, manual_note "
        "FROM lab_notes WHERE redo_request = ? AND deleted_at IS NULL ORDER BY id",
        (request,)).fetchall()
    if not rows:
        return None
    # Legacy rows have no transcript; the notebook shows their content instead.
    transcript = (rows[0]["raw_transcript"] or rows[0]["content"] or "").strip()
    if not transcript:
        return None
    entries = extract_entries(transcript)

    ids = [r["id"] for r in rows]
    anchor, first = ids[0], rows[0]
    keep, extra = ids[:len(entries)], ids[len(entries):]
    marks = ",".join("?" * len(ids))
    with conn:
        conn.execute(f"""
            INSERT INTO extraction_history (anchor_id, redo_request, note_id, category, content,
                lit_query, lit_response, lit_agent, lit_ran_at, raw_transcript)
            SELECT ?, ?, l.id, l.category, l.content, l.lit_query,
                   CASE WHEN x.status = 'ok' THEN x.response END, x.agent, x.ran_at, l.raw_transcript
            FROM lab_notes l LEFT JOIN note_literature x ON x.parent_id = l.id
            WHERE l.id IN ({marks}) ORDER BY l.id""", [anchor, request] + ids)
        for row_id, e in zip(keep, entries):
            conn.execute(
                "UPDATE lab_notes SET category = ?, content = ?, needs_lit_search = ?, "
                "lit_query = ?, raw_transcript = ? WHERE id = ?",
                (e["category"], e["content"], 1 if e["needs_lit_search"] else 0,
                 e["lit_query"], transcript, row_id))
        for e in entries[len(ids):]:
            cur = conn.execute(
                "INSERT INTO lab_notes (timestamp, recorded_at, audio_file, raw_transcript, "
                "category, content, needs_lit_search, lit_query, redo_request, redo_requested_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)",
                (first["timestamp"], first["recorded_at"], first["audio_file"], transcript,
                 e["category"], e["content"], 1 if e["needs_lit_search"] else 0,
                 e["lit_query"], request))
            keep.append(cur.lastrowid)
        if extra:
            extra_marks = ",".join("?" * len(extra))
            for table in ("entry_attachments", "entry_history"):
                if _table_exists(conn, table):
                    conn.execute(f"UPDATE {table} SET parent_id = ? WHERE parent_id IN ({extra_marks})",
                                 [anchor] + extra)
            tags = []
            for r in rows:
                for t in (r["manual_note"] or "").split(";"):
                    if t.strip() and t.strip() not in tags:
                        tags.append(t.strip())
            conn.execute("UPDATE lab_notes SET manual_note = ? WHERE id = ?",
                         (";".join(tags) or None, anchor))
            conn.execute(f"UPDATE lab_notes SET deleted_at = CURRENT_TIMESTAMP, "
                         f"redo_request = NULL, redo_requested_at = NULL WHERE id IN ({extra_marks})", extra)
        conn.execute(f"DELETE FROM note_literature WHERE parent_id IN ({marks})", ids)
    logger.info("redo %s: rebuilt %d entr%s from the transcript",
                request[:8], len(entries), "y" if len(entries) == 1 else "ies")
    return keep


def run_redo(conn, request, args):
    """Rebuild one recording, search its flagged entries, then clear the request.
    The request is always cleared, so a failure can't make the worker loop; the
    notebook's Redo button simply comes back."""
    tried = set()
    try:
        ids = rebuild_entries(conn, request)
        if ids:
            marks = ",".join("?" * len(ids))
            notes = conn.execute(f"""
                SELECT id, category, content, lit_query, 0 AS attempts FROM lab_notes
                WHERE id IN ({marks}) AND needs_lit_search = 1
                  AND lit_query IS NOT NULL AND TRIM(lit_query) != ''
                ORDER BY id""", ids).fetchall()
            if notes and not GATEWAY_TOKEN:
                logger.warning("redo %s: entries rebuilt, but no OPENCLAW_GATEWAY_TOKEN "
                               "so no literature pass", request[:8])
            elif notes:
                search_notes(conn, notes, args)
                tried.update(n["id"] for n in notes)
            else:
                logger.info("redo %s: no entry needs a literature search", request[:8])
    except Exception as e:
        logger.error("redo %s failed, entries left as they were: %s", request[:8], e)
    finally:
        with conn:
            conn.execute("UPDATE lab_notes SET redo_request = NULL, redo_requested_at = NULL "
                         "WHERE redo_request = ?", (request,))
    return tried


def drain_redo_requests(conn, args):
    """Serve redo requests until none are left, including any that arrive while
    we work. Each request clears itself, so this ends; the cap is a backstop."""
    tried = set()
    for _ in range(50):
        pending = open_redo_requests(conn)
        if not pending:
            break
        for r in pending:
            tried |= run_redo(conn, r, args)
    return tried


# --- AGENT -------------------------------------------------------------------
def ask_agent(agent, note_id, prompt, timeout):
    """POST one turn to the Gateway. Returns (status, text, raw).

    Never raises for an agent-side failure; `raw` carries a short diagnostic so
    a bad run explains itself in the log instead of costing a round trip.
    """
    if not GATEWAY_TOKEN:
        logger.error("OPENCLAW_GATEWAY_TOKEN is not set "
                     "(get it with: openclaw gateway auth-token --show)")
        sys.exit(2)

    body = json.dumps({
        "model": f"openclaw/{agent}",
        "messages": [{"role": "user", "content": prompt}],
    }).encode("utf-8")
    req = urllib.request.Request(
        GATEWAY_URL.rstrip("/") + "/v1/chat/completions",
        data=body,
        headers={"Authorization": f"Bearer {GATEWAY_TOKEN}",
                 "Content-Type": "application/json"},
        method="POST")

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as e:
        return f"http_{e.code}", "", e.read()[:300].decode("utf-8", "replace")
    except (urllib.error.URLError, OSError) as e:
        return "unreachable", "", f"{GATEWAY_URL}: {e}"[:300]
    except json.JSONDecodeError as e:
        return "unparseable", "", str(e)[:300]

    choices = data.get("choices") or []
    if not choices:
        return "empty", "", json.dumps(data)[:300]
    text = ((choices[0].get("message") or {}).get("content") or "").strip()
    usage = data.get("usage") or {}
    raw = (f"finish={choices[0].get('finish_reason')} "
           f"tokens={usage.get('total_tokens')}")
    return ("ok" if text else "empty"), text, raw


# --- MAIN --------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db")
    ap.add_argument("--agent", default=DEFAULT_AGENT)
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    ap.add_argument("--dry-run", action="store_true",
                    help="print the prompt that would be sent, call nothing")
    args = ap.parse_args()

    # One pass at a time. scribe fires this on every flagged note, so bursts
    # would otherwise overlap and re-ask the agent the same questions.
    lock = open(LOCKFILE, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        logger.info("another pass is already running, nothing to do")
        return

    db = resolve_db(args.db)
    if not os.path.exists(db):
        logger.error("no database at %s -- set NOTES_DIR or pass --db", db)
        sys.exit(1)

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    init_schema(conn)

    if ENV_FILE:
        logger.info("settings filled in from %s", ENV_FILE)

    if args.dry_run:
        for r in open_redo_requests(conn):
            logger.info("dry run: would rebuild redo request %s", r[:8])
        search_notes(conn, pending_notes(conn, args.limit), args)
        return

    # Redo requests first: someone is looking at the notebook, waiting on these.
    tried = drain_redo_requests(conn, args)
    refresh_memory(conn)

    notes = [n for n in pending_notes(conn, args.limit + len(tried))
             if n["id"] not in tried][:args.limit]
    if not notes:
        logger.info("nothing pending")
    else:
        search_notes(conn, notes, args)

    # A Redo clicked during that pass found our lock taken and left the request
    # for us; serve it before leaving.
    drain_redo_requests(conn, args)
    refresh_memory(conn)          # catches anything a late Redo rewrote
    conn.close()


def refresh_memory(conn):
    """Embed new and changed entries. Never fatal: the literature pass and Redo
    don't depend on it, and the next run catches up."""
    try:
        n = memory.embed_pending(conn)
        if n:
            logger.info("memory: embedded %d entr%s", n, "y" if n == 1 else "ies")
    except Exception as e:
        logger.warning("memory: embedding skipped this run: %s", e)


def search_notes(conn, notes, args):
    """Ask the agent about each note and store what comes back."""
    if not notes:
        return
    logger.info("%d note(s) for %s", len(notes), args.agent)
    # Mark the whole pass as being searched, so the notebook shows a spinner on each
    # note from now until its briefing arrives. Attempts aren't counted yet: if this
    # process dies, the notes are still pending and the next pass picks them up.
    if not args.dry_run:
        for n in notes:
            store(conn, n["id"], n["category"], n["lit_query"], None, args.agent, "searching", n["attempts"])
    for n in notes:
        prompt = build_prompt(n["category"], n["content"], n["lit_query"])
        label = f"[{n['id']}] [{n['category']}] {n['lit_query'][:50]}"

        if args.dry_run:
            print(f"\n{'=' * 70}\n{label}\n{'=' * 70}\n{prompt}")
            continue

        attempts = n["attempts"] + 1
        store(conn, n["id"], n["category"], n["lit_query"], None, args.agent,
              "searching", n["attempts"])            # restarts its 30-minute clock
        logger.info("asking %s (attempt %d) %s", args.agent, attempts, label)
        status, text, raw = ask_agent(args.agent, n["id"], prompt, args.timeout)

        if status == "ok" and text:
            store(conn, n["id"], n["category"], n["lit_query"], text,
                  args.agent, "ok", attempts)
            logger.info("  ok, %d chars, %d link(s)", len(text), text.count("](http"))
        else:
            store(conn, n["id"], n["category"], n["lit_query"], text or None,
                  args.agent, status, attempts)
            logger.warning("  %s (attempt %d of %d)", status, attempts, MAX_ATTEMPTS)
            logger.warning("  openclaw said: %s", raw)


if __name__ == "__main__":
    main()
