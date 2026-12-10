"""Tests for notebook_query.py -- what the notebook UI calls for Ask and Related.

Runs it as a subprocess, the way the notebook does, against a fake Ollama.
Standard library only.

    python3 tests/test_notebook_query.py
"""
import sealed   # first: keeps this machine's real settings out (see sealed.py)
import json, os, sqlite3, subprocess, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE); sys.path.insert(0, REPO)
import fakes
srv = fakes.start()
URL = f"http://127.0.0.1:{srv.server_port}"

results = []
def check(name, ok): results.append(ok); print(("PASS " if ok else "FAIL ") + name)

NOTES = [  # id, recording timestamp, audio, category, content
    (1, "2026-02-09 09:43", "a.m4a", "Idea", "the wash buffer dries out on the plates overnight"),
    (2, "2026-02-09 09:43", "a.m4a", "Idea", "a longer soak might help"),      # same recording as 1
    (3, "2026-03-11 22:01", "b.m4a", "Idea", "the wash buffer dries out on the plates overnight"),  # word-for-word repeat
    (4, "2026-04-02 10:04", "c.m4a", "Observation", "the plates dried because the wash buffer evaporates overnight"),
    (5, "2026-04-14 08:27", "d.m4a", "Protocol", "run the plate reader at thirty seven degrees"),
]

def fresh():
    d = tempfile.mkdtemp(); db = os.path.join(d, "lab_notebook.db")
    c = sqlite3.connect(db)
    c.execute("""CREATE TABLE lab_notes (id INTEGER PRIMARY KEY, timestamp DATETIME, category TEXT, content TEXT,
                 raw_transcript TEXT, recorded_at TEXT, audio_file TEXT, deleted_at TIMESTAMP)""")
    for i, ts, audio, cat, content in NOTES:
        c.execute("INSERT INTO lab_notes VALUES (?,?,?,?,?,?,?,NULL)",
                  (i, ts, cat, content, f"transcript {audio}", ts[:10], audio))
    c.commit(); c.close()
    return d, db

def run(db, *args, env_extra=None):
    """Run it the way the notebook will, and read back what it wrote."""
    out = os.path.join(os.path.dirname(db), "result.json")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OLLAMA", "OPENCLAW", "NOTEINATOR"))}
    env.update(HOME=os.path.dirname(db), NOTEINATOR_ENV_FILE=sealed.ENV_FILE,
               OLLAMA_URL=f"{URL}/api/generate", OLLAMA_MODEL="test-model",
               OLLAMA_EMBED_MODEL="test-embed", OLLAMA_TIMEOUT="10", **(env_extra or {}))
    p = subprocess.run([sys.executable, os.path.join(REPO, "notebook_query.py"),
                        "--db", db, "--out", out, *args], capture_output=True, text=True, env=env)
    data = json.load(open(out)) if os.path.exists(out) else None
    return p, data

def embed(db, model="test-embed"):
    env = {**os.environ, "OLLAMA_URL": f"{URL}/api/generate", "OLLAMA_EMBED_MODEL": model,
           "NOTEINATOR_ENV_FILE": sealed.ENV_FILE, "HOME": os.path.dirname(db)}
    subprocess.run([sys.executable, os.path.join(REPO, "memory.py"), "--db", db, "--backfill"],
                   capture_output=True, text=True, env=env, check=True)

fakes.STATE.update({"entries": [], "ollama_status": 200, "ollama_mode": ""})
fakes.GENERATE_ANSWER["text"] = "The wash buffer keeps drying out [#1] [#4]."

# --- related ---------------------------------------------------------------------------
# The fake embeddings are bag-of-words, so they score lower than bge-m3 does on
# the same pair; the threshold used here matches them, not the shipped default.
FAKE_MIN = {"NOTEINATOR_RELATED_MIN": "0.4"}
d, db = fresh(); embed(db)
p, data = run(db, "--mode", "related", "--id", "1", "-k", "4", env_extra=FAKE_MIN)
ids = [s["id"] for s in data["sources"]]
check("related returns entries from other recordings", data["ok"] and ids and 1 not in ids and 2 not in ids)
check("a word-for-word repeat of the entry itself is dropped", 3 not in ids)
check("the related entry we expect is there, with its date and category",
      ids[0] == 4 and data["sources"][0]["date"] == "2026-04-02"
      and data["sources"][0]["category"] == "Observation")
check("every hit is at or above the threshold",
      all(s["score"] >= data["threshold"] for s in data["sources"]))
p, high = run(db, "--mode", "related", "--id", "1", env_extra={"NOTEINATOR_RELATED_MIN": "0.999"})
check("the threshold is a setting", high["threshold"] == 0.999 and high["sources"] == [])
p, low = run(db, "--mode", "related", "--id", "1", "-k", "4", env_extra={"NOTEINATOR_RELATED_MIN": "0"})
check("duplicates stay out even with no threshold", 3 not in [s["id"] for s in low["sources"]]
      and len({s["content"] for s in low["sources"]}) == len(low["sources"]))
p, none = run(db, "--mode", "related", "--id", "999", env_extra=FAKE_MIN)
check("an unknown id is an empty answer, not a crash", none["ok"] and none["sources"] == [])

# --- ask -------------------------------------------------------------------------------
p, data = run(db, "--mode", "ask", "--question", "what about the wash buffer?", "-k", "3")
check("ask returns the answer and its sources", data["ok"] and data["answer"].startswith("The wash buffer")
      and len(data["sources"]) >= 1 and data["model"] == "test-model")
check("sources carry id, date, category and score",
      set(data["sources"][0]) == {"id", "date", "category", "content", "score"})
check("how long it took is reported", isinstance(data["seconds"], float) or data["seconds"] == 0)
p, blank = run(db, "--mode", "ask", "--question", "   ")
check("an empty question is refused politely", blank["ok"] is False and "ask what" in blank["error"])

# --- failures --------------------------------------------------------------------------
fakes.STATE["ollama_status"] = 500
p, down = run(db, "--mode", "ask", "--question", "anything")
check("Ollama being down is a sentence, not a traceback",
      down["ok"] is False and "HTTP 500" in down["error"] and "\n" not in down["error"])
check("a failure exits non-zero but still writes the file", p.returncode == 1)
fakes.STATE["ollama_status"] = 200

d2, db2 = fresh()        # never embedded
p, empty = run(db2, "--mode", "ask", "--question", "anything")
check("an un-embedded notebook says what to run", empty["ok"] and "--backfill" in empty["answer"])
p, empty_rel = run(db2, "--mode", "related", "--id", "1")
check("related on an un-embedded notebook is empty, not an error", empty_rel["ok"] and empty_rel["sources"] == [])

out = os.path.join(d, "result.json")
check("the result file is written whole, never half", not os.path.exists(out + ".part"))

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
