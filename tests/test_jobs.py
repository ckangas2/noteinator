"""Tests for the processing cards: jobs.py, and scribe's worker driving it.

Runs scribe's real Worker and save_notes. Only the speech model and the LLM are
stand-ins, and each one records which stage the notebook would be showing at the
moment it runs. Standard library only (plus watchdog, which scribe imports).

    python3 tests/test_jobs.py
"""
import sealed   # first: keeps this machine's real settings out (see sealed.py)
import os, sqlite3, sys, tempfile, time
from pathlib import Path
HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
BASE = tempfile.mkdtemp(prefix="noteinator-jobs-")
os.environ.update(NOTEINATOR_BASE_DIR=BASE, NOTEINATOR_LIT_TRIGGER="0", OLLAMA_MODEL="test-model")
sys.path.insert(0, REPO)
import jobs
import scribe_v12 as scribe

results = []
def check(name, ok): results.append(ok); print(("PASS " if ok else "FAIL ") + name)

DB = Path(BASE) / "lab_notebook.db"
for d in (scribe.WATCH_FOLDER, scribe.ARCHIVE_FOLDER, scribe.FAILED_FOLDER):
    d.mkdir(parents=True, exist_ok=True)
scribe.init_db()

def job_rows():
    c = sqlite3.connect(DB)
    try:
        return c.execute("SELECT job_id, source, stage, detail FROM processing_jobs ORDER BY job_id").fetchall()
    except sqlite3.Error:
        return []                 # the table has been broken on purpose below
    finally:
        c.close()

def stage_now():
    rows = [r for r in job_rows() if r[2] != "failed"]
    return rows[-1][2] if rows else None

def entries():
    c = sqlite3.connect(DB); n = c.execute("SELECT COUNT(*) FROM lab_notes").fetchone()[0]; c.close(); return n

SEEN = {}
class Transcriber:
    def __init__(self, text="So the widget hums when the lid is open, worth checking the fan.", boom=False):
        self.text, self.boom = text, boom
    def transcribe(self, path):
        SEEN["while transcribing"] = stage_now()
        if self.boom: raise RuntimeError("model fell over")
        return self.text

def extract(text):
    SEEN["while extracting"] = stage_now()
    return [{"category": "Observation", "content": "The widget hums when the lid is open."},
            {"category": "ToDo", "content": "Check the fan."}]
scribe.llm_extract_notes = extract

def drop(name, size=4096):
    p = scribe.WATCH_FOLDER / name
    p.write_bytes(b"\0" * size)
    return p

def run_one(worker, path):
    """Enqueue as the watcher would, then process on this thread, as the worker thread would."""
    worker.enqueue(path)
    queued = worker.q.get_nowait()
    key = str(queued.resolve())
    job_id = worker.jobs.get(key)
    SEEN["right after arriving"] = stage_now()
    worker.process(queued, job_id)
    worker.pending.discard(key); worker.jobs.pop(key, None)
    return job_id

scribe.STABLE_SECONDS = 0.2

# --- a recording that goes all the way through ---------------------------------------------
w = scribe.Worker(Transcriber())
job = run_one(w, drop("note-1.m4a"))
check("a card appears the moment a recording arrives", SEEN["right after arriving"] == "receiving")
check("it says transcribing while the model runs", SEEN["while transcribing"] == "transcribing")
check("it says extracting while the LLM runs", SEEN["while extracting"] == "extracting")
check("when the notes are saved the card is gone and the entries are there",
      job is not None and job_rows() == [] and entries() == 2)
check("the audio was archived", any(scribe.ARCHIVE_FOLDER.iterdir()))

# --- the same file seen twice by the watcher is one card ----------------------------------
w = scribe.Worker(Transcriber())
p = drop("note-2.m4a")
w.enqueue(p); w.enqueue(p)
check("a file the watcher reports twice gets one card", len(job_rows()) == 1)
k = str(p.resolve()); w.process(w.q.get_nowait(), w.jobs[k])
check("and it clears normally", job_rows() == [])

# --- failures say why, and stay visible ---------------------------------------------------
w = scribe.Worker(Transcriber(text="uh"))
before = entries()
run_one(w, drop("silent.m4a"))
rows = job_rows()
check("a silent recording leaves a failed card that says why",
      len(rows) == 1 and rows[0][2] == "failed" and "silent" in rows[0][3] and entries() == before)

w = scribe.Worker(Transcriber(boom=True))
run_one(w, drop("broken.m4a"))
check("a transcription error leaves a failed card",
      any(r[2] == "failed" and "transcribe" in r[3] for r in job_rows()))

# --- saving is one transaction: entries and the card removal together ---------------------
c = sqlite3.connect(DB); c.execute("DELETE FROM processing_jobs"); c.commit(); c.close()
w = scribe.Worker(Transcriber())
scribe.llm_extract_notes = lambda text: [{"category": "Idea", "content": "fine"}, {"content": "no category"}]
before = entries()
run_one(w, drop("half.m4a"))
rows = job_rows()
check("if saving fails partway, no half-saved entries and the card says it failed",
      entries() == before and len(rows) == 1 and rows[0][2] == "failed" and "save" in rows[0][3])
scribe.llm_extract_notes = extract

# --- startup tidies up --------------------------------------------------------------------
c = sqlite3.connect(DB)
c.execute("DELETE FROM processing_jobs")
c.execute("INSERT INTO processing_jobs (source, stage, received_at) VALUES ('was-mid-flight.m4a', 'transcribing', 'x')")
c.execute("INSERT INTO processing_jobs (source, stage, received_at, detail) VALUES ('recent-failure.m4a', 'failed', 'x', 'silent')")
c.execute("INSERT INTO processing_jobs (source, stage, received_at, detail, updated_at) "
          "VALUES ('old-failure.m4a', 'failed', 'x', 'silent', datetime('now', '-2 hours'))")
c.commit(); c.close()
jobs.clear_stale(DB)
check("startup clears cards from a run that's over, keeps recent failures",
      [r[1] for r in job_rows()] == ["recent-failure.m4a"])

# --- a broken jobs table never costs a recording -----------------------------------------
c = sqlite3.connect(DB); c.execute("DROP TABLE processing_jobs"); c.execute("CREATE TABLE processing_jobs (nonsense TEXT)"); c.commit(); c.close()
w = scribe.Worker(Transcriber())
before = entries()
run_one(w, drop("resilient.m4a"))
check("if the jobs table is unusable, the recording is still transcribed and saved", entries() == before + 2)

# --- the table breaking mid-flight still doesn't cost the recording ---------------------
c = sqlite3.connect(DB); c.execute("DROP TABLE processing_jobs"); c.commit(); c.close()
jobs.clear_stale(DB)                                  # recreates it properly
w = scribe.Worker(Transcriber())
p = drop("mid-flight.m4a"); w.enqueue(p)
k = str(p.resolve()); job = w.jobs[k]
c = sqlite3.connect(DB); c.execute("DROP TABLE processing_jobs"); c.commit(); c.close()   # breaks after arrival
before = entries()
w.process(w.q.get_nowait(), job)
check("if the table vanishes mid-flight, the notes still save", job is not None and entries() == before + 2)

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
