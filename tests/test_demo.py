"""Tests for demo.py: the demo notebook is invented, self-contained, and never
touches the real one.  python3 tests/test_demo.py"""
import sealed   # first: keeps this machine's real settings out (see sealed.py)
import json, os, sqlite3, subprocess, sys, tempfile
from pathlib import Path
HERE = os.path.dirname(os.path.abspath(__file__)); REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)
import demo

results = []
def check(name, ok): results.append(ok); print(("PASS " if ok else "FAIL ") + name)

folder = Path(tempfile.mkdtemp()) / "demo-data"
db, entries, recordings = demo.build(folder)
con = sqlite3.connect(db)
q = lambda sql: con.execute(sql).fetchone()[0]

check("it builds a notebook with a few weeks of entries", entries > 20 and recordings > 10)
check("every recording became one or more entries",
      q("SELECT COUNT(DISTINCT raw_transcript) FROM lab_notes") == recordings)
check("the categories are varied", q("SELECT COUNT(DISTINCT category) FROM lab_notes") >= 6)
import datetime as _dt
span = q("SELECT julianday(MAX(recorded_at)) - julianday(MIN(recorded_at)) FROM lab_notes")
latest = q("SELECT substr(MAX(recorded_at), 1, 10) FROM lab_notes")
check("entries are spread over weeks, with the newest today",
      span > 14 and latest == _dt.date.today().isoformat())
check("some recordings have literature, so that button has something behind it", q("SELECT COUNT(*) FROM note_literature") >= 1)
check("one has history, so Versions does too",
      q("SELECT COUNT(*) FROM entry_history") >= 1 and q("SELECT COUNT(*) FROM extraction_history") >= 1)
check("tags are there", q("SELECT COUNT(*) FROM lab_notes WHERE manual_note IS NOT NULL AND manual_note != ''") >= 5)
check("the tables the notebook needs all exist",
      {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")} >=
      {"lab_notes", "entry_history", "entry_attachments", "note_literature", "extraction_history", "processing_jobs"})
check("the demo briefing says it's a demo",
      "Demo briefing" in q("SELECT response FROM note_literature LIMIT 1"))
con.close()

check("rebuilding gives the same notebook, not a doubled one",
      demo.build(folder)[1] == entries)

# --- it must never open the real notebook --------------------------------------------------
real = Path(tempfile.mkdtemp()) / "noteinator-data"
real.mkdir(parents=True)
(real / "lab_notebook.db").write_bytes(b"not a database")
env = {**os.environ, "NOTES_DIR": str(real)}
r = subprocess.run([sys.executable, os.path.join(REPO, "demo.py"), "--build", "--dir", str(real)],
                   capture_output=True, text=True, env=env)
check("it refuses to build on top of the real notebook",
      r.returncode != 0 and "refusing" in (r.stdout + r.stderr)
      and (real / "lab_notebook.db").read_bytes() == b"not a database")
r = subprocess.run([sys.executable, os.path.join(REPO, "demo.py"), "--simulate", "--dir", str(real)],
                   capture_output=True, text=True, env=env)
check("and refuses to simulate into it",
      r.returncode != 0 and "demo notebook" in (r.stdout + r.stderr))

# --- simulate drives the stages and saves real entries --------------------------------------
import threading, time
import jobs
stages = []
watch = threading.Event()
def poll():
    c = sqlite3.connect(db)
    while not watch.is_set():
        try:
            row = c.execute("SELECT stage FROM processing_jobs ORDER BY job_id DESC LIMIT 1").fetchone()
            if row and (not stages or stages[-1] != row[0]):
                stages.append(row[0])
        except sqlite3.Error:
            pass
        time.sleep(0.02)
    c.close()
t = threading.Thread(target=poll); t.start()
before = sqlite3.connect(db).execute("SELECT COUNT(*) FROM lab_notes").fetchone()[0]
saved = demo.simulate(folder, pace=0.05)
watch.set(); t.join()
con = sqlite3.connect(db)
check("simulate walks through every stage in order",
      stages == ["receiving", "transcribing", "extracting", "saving"])
check("it leaves no card behind", con.execute("SELECT COUNT(*) FROM processing_jobs").fetchone()[0] == 0)
check("and the entries it saved are in the notebook",
      saved >= 1 and con.execute("SELECT COUNT(*) FROM lab_notes").fetchone()[0] == before + saved)
check("the saved entries carry the spoken transcript",
      con.execute("SELECT COUNT(*) FROM lab_notes WHERE raw_transcript = ?", (demo.SIM_TRANSCRIPT,)).fetchone()[0] == saved)
con.close()

# --- with no local model, it still shows proper extraction ---------------------------------
before = sqlite3.connect(db).execute("SELECT COUNT(*) FROM lab_notes").fetchone()[0]
saved = demo.simulate(folder, pace=0.01)              # no model: sealed.py cleared the settings
con = sqlite3.connect(db)
rows = con.execute("SELECT category, content FROM lab_notes ORDER BY id DESC LIMIT ?", (saved,)).fetchall()
check("with no local model it falls back to written-out notes, not one General blob",
      saved == len(demo.SIM_FALLBACK)
      and not any(c == "General" and t.strip() == demo.SIM_TRANSCRIPT.strip() for c, t in rows)
      and {c for c, _ in rows} == {n["category"] for n in demo.SIM_FALLBACK})
con.close()

# --- the simulated recording also shows a literature search running, then its briefing ---
lit_seen = []
def poll_lit():
    c = sqlite3.connect(db)
    while True:
        done = watch2.is_set()                 # read once more after simulate returns
        row = c.execute("SELECT status FROM note_literature ORDER BY lit_id DESC LIMIT 1").fetchone()
        if row and (not lit_seen or lit_seen[-1] != row[0]):
            lit_seen.append(row[0])
        if done: break
        time.sleep(0.02)
    c.close()
watch2 = threading.Event(); t2 = threading.Thread(target=poll_lit); t2.start()
demo.simulate(folder, pace=0.1)
watch2.set(); t2.join()
con = sqlite3.connect(db)
last = con.execute("SELECT l.category, x.status, x.response FROM note_literature x "
                   "JOIN lab_notes l ON l.id = x.parent_id ORDER BY x.lit_id DESC LIMIT 1").fetchone()
con.close()
check("it shows a literature search in progress, then the briefing",
      lit_seen[-2:] == ["searching", "ok"] and last[0] == "Idea" and "Demo briefing" in last[2])

# --- the bug the simulate button hit: the demo app sets NOTES_DIR to the demo folder,
# --- and the button's child process inherits it. The guard must not read that as
# --- "this is the real notebook".
env_as_app = {**os.environ, "NOTES_DIR": str(folder), "NOTEINATOR_DEMO": "1"}
r = subprocess.run([sys.executable, os.path.join(REPO, "demo.py"), "--check", "--dir", str(folder)],
                   capture_output=True, text=True, env=env_as_app)
check("--check says ready when run the way the button runs it",
      r.returncode == 0 and "ready" in r.stdout)
r = subprocess.run([sys.executable, os.path.join(REPO, "demo.py"), "--simulate", "--pace", "0.01",
                    "--dir", str(folder)], capture_output=True, text=True, env=env_as_app)
check("and the simulated recording actually runs, rather than refusing itself",
      r.returncode == 0 and "saved" in r.stdout)

# --- the marker is what makes a folder ours ------------------------------------------------
check("building leaves a marker explaining what the folder is",
      (folder / demo.MARKER).exists() and "demo" in (folder / demo.MARKER).read_text().lower())
(folder / demo.MARKER).unlink()
r = subprocess.run([sys.executable, os.path.join(REPO, "demo.py"), "--simulate", "--dir", str(folder)],
                   capture_output=True, text=True, env=env_as_app)
check("without the marker it refuses, even though it built the folder itself",
      r.returncode != 0 and "isn't a demo notebook" in (r.stdout + r.stderr))
r = subprocess.run([sys.executable, os.path.join(REPO, "demo.py"), "--build", "--dir", str(folder)],
                   capture_output=True, text=True, env=env_as_app)
check("rebuilding refuses too, rather than overwriting a notebook it can't vouch for",
      r.returncode != 0)
# Same situation, but without NOTES_DIR pointing at it: the message should say how to
# get unstuck rather than call it the real notebook.
r = subprocess.run([sys.executable, os.path.join(REPO, "demo.py"), "--build", "--dir", str(folder)],
                   capture_output=True, text=True, env={**os.environ, "NOTES_DIR": str(real)})
check("and says how to get unstuck", r.returncode != 0 and "delete" in (r.stdout + r.stderr))
(folder / demo.MARKER).write_text("demo")      # put the marker back for what follows
demo.build(folder)

# --- an empty folder is fine to build in ---------------------------------------------------
import tempfile as _tf
fresh = Path(_tf.mkdtemp()) / "somewhere-new"
r = subprocess.run([sys.executable, os.path.join(REPO, "demo.py"), "--build", "--dir", str(fresh)],
                   capture_output=True, text=True, env={**os.environ, "NOTES_DIR": str(real)})
check("a fresh folder builds without complaint", r.returncode == 0 and (fresh / "lab_notebook.db").exists())

# --- demo entries carry no audio, so no Play button with nothing behind it -----------------
con = sqlite3.connect(db)
check("no demo entry claims an audio file",
      con.execute("SELECT COUNT(*) FROM lab_notes WHERE audio_file IS NOT NULL AND audio_file != ''").fetchone()[0] == 0)
con.close()

# --- on a machine set up for real, Simulate uses the local model ---------------------------
# This is how it runs on the lab machine: the model is named in noteinator.env, not in the
# environment the notebook was started with. A fake Ollama stands in for the real one.
import fakes
srv = fakes.start()
fakes.STATE["entries"] = [{"category": "Observation", "content": "Buffer B kept the protein soluble",
                           "needs_lit_search": False, "lit_query": None}]
with open(sealed.ENV_FILE, "w") as f:
    f.write(f"OLLAMA_MODEL=test-model\nOLLAMA_URL=http://127.0.0.1:{srv.server_port}/api/generate\n")
fakes.OLLAMA_CALLS.clear()
saved = demo.simulate(folder, pace=0.01)
con = sqlite3.connect(db)
newest = con.execute("SELECT content FROM lab_notes ORDER BY id DESC LIMIT 1").fetchone()[0]
con.close()
check("with a model named in noteinator.env, Simulate asks it and saves what it wrote",
      len(fakes.OLLAMA_CALLS) >= 1 and saved == 1 and newest == "Buffer B kept the protein soluble")

# --- Ask and Related work in the demo, which means the entries must be embedded ----------
con = sqlite3.connect(db)
live = con.execute("SELECT COUNT(*) FROM lab_notes WHERE deleted_at IS NULL").fetchone()[0]
embedded = con.execute("SELECT COUNT(*) FROM note_embeddings").fetchone()[0]
con.close()
check("the simulated recording is embedded as it is saved", embedded == live)

out = os.path.join(str(folder), "q.json")
def query(*args, floor=None):
    env = {**os.environ}
    if floor is not None:
        env["NOTEINATOR_RELATED_MIN"] = floor
    r = subprocess.run([sys.executable, os.path.join(REPO, "notebook_query.py"),
                        "--db", str(db), "--out", out, *args], capture_output=True, text=True, env=env)
    return r, (json.load(open(out)) if os.path.exists(out) else None)
r, ask = query("--mode", "ask", "--question", "what did the plate washer do?")
check("Ask answers in the demo notebook",
      bool(r.returncode == 0 and ask and ask.get("ok") and ask.get("sources")))
# Related with no floor: whether a real model rates any demo entry close enough to
# clear the usual 0.5 is the model's judgment, not something this code decides. What
# must hold is that the demo's vectors are there and the search runs over them.
anchor = sqlite3.connect(db).execute("SELECT MAX(id) FROM lab_notes").fetchone()[0]
r, rel = query("--mode", "related", "--id", str(anchor), floor="0")
ok = bool(r.returncode == 0 and rel and rel.get("ok") and rel.get("sources"))
if not ok:
    print("    (Related returned:", (rel or {}).get("error") or f"{len((rel or {}).get('sources') or [])} sources",
          "| stderr:", (r.stderr or "").strip()[-200:], ")")
check("Related searches the demo notebook's own entries", ok)

# a demo built with no model running still works, minus Ask
blank = Path(tempfile.mkdtemp()) / "demo-data"
with open(sealed.ENV_FILE, "w") as f:
    f.write("OLLAMA_URL=http://127.0.0.1:1/api/generate\n")   # nothing listening
os.environ["OLLAMA_URL"] = "http://127.0.0.1:1/api/generate"
db2, entries2, _ = demo.build(blank)
con = sqlite3.connect(db2)
check("with no model running the demo still builds, with nothing embedded",
      entries2 > 20 and con.execute("SELECT COUNT(*) FROM note_embeddings").fetchone()[0] == 0)
con.close()
srv.shutdown()

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
