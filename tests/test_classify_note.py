"""classify_note.py: a typed note read by the model, without being rewritten.

Runs the real script against a fake Ollama, so what is checked is the whole path
the notebook uses -- including the parts that must not lose the note when the
model is unavailable or answers with nonsense.
"""
import sealed   # first: keeps this machine's real settings out (see sealed.py)
import json
import os
import sqlite3
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, REPO)
import fakes

results = []


def check(name, ok):
    results.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name)


def fresh(text="The washer streaked the outer wells again.", category="General",
          flagged=0, query=None):
    db = os.path.join(tempfile.mkdtemp(), "lab_notebook.db")
    con = sqlite3.connect(db)
    con.executescript("""
        CREATE TABLE lab_notes (id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp DATETIME,
          category TEXT, content TEXT NOT NULL, raw_transcript TEXT, recorded_at TEXT,
          audio_file TEXT, needs_lit_search INTEGER DEFAULT 0, lit_query TEXT,
          manual_note TEXT, deleted_at TIMESTAMP)""")
    con.execute("INSERT INTO lab_notes (category, content, raw_transcript, needs_lit_search, lit_query) "
                "VALUES (?,?,?,?,?)", (category, text, text, flagged, query))
    con.commit()
    note_id = con.execute("SELECT MAX(id) FROM lab_notes").fetchone()[0]
    con.close()
    return db, note_id


def row(db, note_id):
    con = sqlite3.connect(db)
    try:
        return con.execute("SELECT category, needs_lit_search, lit_query, content, raw_transcript "
                           "FROM lab_notes WHERE id = ?", (note_id,)).fetchone()
    finally:
        con.close()


def run(db, note_id, fill="category,lit", env_extra=None, model=True):
    env = {**os.environ, "NOTEINATOR_LIT_TRIGGER": "0"}   # don't start a worker in a test
    if model:
        env["OLLAMA_MODEL"] = "test-model"
        env["OLLAMA_URL"] = f"http://127.0.0.1:{srv.server_port}/api/generate"
    else:
        env.pop("OLLAMA_MODEL", None)
    env.update(env_extra or {})
    return subprocess.run([sys.executable, os.path.join(REPO, "classify_note.py"),
                           "--db", db, "--id", str(note_id), "--fill", fill],
                          capture_output=True, text=True, env=env, timeout=120)


srv = fakes.start()

# --- the ordinary case: the model reads it and both answers are taken ---------------
fakes.STATE["entries"] = [{"category": "Observation", "content": "rewritten by the model",
                           "needs_lit_search": True, "lit_query": "plate washer edge wells"}]
db, nid = fresh()
r = run(db, nid)
cat, flagged, query, content, transcript = row(db, nid)
check("it finishes cleanly", r.returncode == 0)
check("the category comes from the model", cat == "Observation")
check("so does the literature query", flagged == 1 and query == "plate washer edge wells")
check("THE NOTE ITSELF IS NOT REWRITTEN",
      content == "The washer streaked the outer wells again." and transcript == content)

# --- only what was left to the model is filled in ------------------------------------
db, nid = fresh(category="Idea")
run(db, nid, fill="lit")
cat, flagged, query, _, _ = row(db, nid)
check("a category chosen by hand is left alone", cat == "Idea")
check("and the search is still decided for it", flagged == 1 and query == "plate washer edge wells")

db, nid = fresh(flagged=1, query="my own search terms")
run(db, nid, fill="category")
cat, flagged, query, _, _ = row(db, nid)
check("search terms typed by hand are left alone", query == "my own search terms" and flagged == 1)
check("and the category is still decided", cat == "Observation")

# --- a note the model says is not worth looking up -----------------------------------
fakes.STATE["entries"] = [{"category": "ToDo", "content": "x",
                           "needs_lit_search": False, "lit_query": None}]
db, nid = fresh()
run(db, nid)
cat, flagged, query, _, _ = row(db, nid)
check("a note that needs no search isn't flagged", cat == "ToDo" and flagged == 0 and query is None)

# --- the model splits it: a typed note is still one note ----------------------------
fakes.STATE["entries"] = [
    {"category": "Observation", "content": "first", "needs_lit_search": False, "lit_query": None},
    {"category": "Idea", "content": "second", "needs_lit_search": True, "lit_query": "the second one"}]
db, nid = fresh()
run(db, nid)
cat, flagged, query, content, _ = row(db, nid)
check("a split answer still files one note, under the first category", cat == "Observation")
check("and takes the first query worth having", flagged == 1 and query == "the second one")
check("still without rewriting it", content == "The washer streaked the outer wells again.")

# --- nothing here may lose the note --------------------------------------------------
db, nid = fresh()                                   # "General" is what the dialog stores
r = run(db, nid, model=False)                       # while the model decides
cat, flagged, _, content, _ = row(db, nid)
check("with no model it stays as typed, under the category it was given",
      r.returncode == 0 and cat == "General" and flagged == 0
      and content == "The washer streaked the outer wells again.")

db, nid = fresh()
r = run(db, nid, env_extra={"OLLAMA_URL": "http://127.0.0.1:1/api/generate",
                            "OLLAMA_TIMEOUT": "2"})  # nothing listening
cat, flagged, _, content, _ = row(db, nid)
check("with the model unreachable, likewise -- extraction's General fallback is not an answer",
      r.returncode == 0 and cat == "General" and flagged == 0 and content.startswith("The washer"))

fakes.STATE["entries"] = []                          # the model answers with nothing
db, nid = fresh(category="Protocol")
r = run(db, nid, fill="lit")
cat, flagged, _, _, _ = row(db, nid)
check("an empty answer flags nothing and leaves a hand-picked category",
      r.returncode == 0 and cat == "Protocol" and flagged == 0)

db, nid = fresh(flagged=1, query="my own search terms")
fakes.STATE["entries"] = [{"category": "ToDo", "content": "x", "needs_lit_search": False, "lit_query": None}]
run(db, nid, fill="category,lit")
_, flagged, query, _, _ = row(db, nid)
check("a search already asked for is never cancelled by the model saying no",
      flagged == 1 and query == "my own search terms")

db, nid = fresh()
con = sqlite3.connect(db)
con.execute("UPDATE lab_notes SET deleted_at = CURRENT_TIMESTAMP WHERE id = ?", (nid,))
con.commit(); con.close()
fakes.STATE["entries"] = [{"category": "Idea", "content": "x", "needs_lit_search": False, "lit_query": None}]
r = run(db, nid)
check("a note deleted while the model was reading it is left deleted",
      r.returncode == 0 and row(db, nid)[0] == "General")

r = run(db, 99999)
check("an id that isn't there is not an error", r.returncode == 0)

# --- the way bigtop is actually set up: the model is named in noteinator.env, not
# --- in the environment the notebook was started with -------------------------------
fakes.STATE["entries"] = [{"category": "Idea", "content": "x",
                           "needs_lit_search": True, "lit_query": "from the env file"}]
with open(sealed.ENV_FILE, "w") as f:
    f.write(f"OLLAMA_MODEL=test-model\nOLLAMA_URL=http://127.0.0.1:{srv.server_port}/api/generate\n")
db, nid = fresh()
r = run(db, nid, model=False)                       # nothing in the environment
cat, flagged, query, _, _ = row(db, nid)
check("a model named only in noteinator.env is found, as the worker and Ask find it",
      r.returncode == 0 and cat == "Idea" and flagged == 1 and query == "from the env file")
open(sealed.ENV_FILE, "w").close()

srv.shutdown()
print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
