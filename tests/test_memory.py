"""Tests for memory.py and ask.py against a fake Ollama. Standard library only.

    python3 tests/test_memory.py
"""
import sealed   # first: keeps this machine's real settings out (see sealed.py)
import io, math, os, sqlite3, subprocess, sys, tempfile, contextlib
HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE); sys.path.insert(0, REPO)
import fakes
srv = fakes.start()
URL = f"http://127.0.0.1:{srv.server_port}"
os.environ.update(OLLAMA_URL=f"{URL}/api/generate", OLLAMA_MODEL="test-model",
                  OLLAMA_EMBED_MODEL="test-embed", OLLAMA_TIMEOUT="5")
import memory

results = []
def check(name, ok): results.append(ok); print(("PASS " if ok else "FAIL ") + name)

NOTES = [  # id, timestamp (recording), category, content, deleted
    (1, "2026-02-09 09:43", "Idea", "The wash buffer dries out on the plates overnight", None),
    (2, "2026-02-09 09:43", "Idea", "A longer soak in wash buffer might help", None),   # same recording as 1
    (3, "2026-02-10 22:01", "ToDo", "Order more pipette tips", None),
    (4, "2026-02-13 10:04", "Observation", "The plates dried because the wash buffer evaporates overnight", None),
    (5, "2026-02-14 08:27", "Protocol", "Run the plate reader at thirty seven degrees", None),
    (6, "2026-02-15 09:56", "Idea", "Deleted thought about the wash buffer", "2026-02-16"),
]

def fresh():
    d = tempfile.mkdtemp(); db = os.path.join(d, "lab_notebook.db")
    c = sqlite3.connect(db)
    c.execute("""CREATE TABLE lab_notes (id INTEGER PRIMARY KEY, timestamp DATETIME, category TEXT, content TEXT,
                 raw_transcript TEXT, recorded_at TEXT, audio_file TEXT, deleted_at TIMESTAMP)""")
    for i, ts, cat, content, deleted in NOTES:
        c.execute("INSERT INTO lab_notes VALUES (?,?,?,?,?,NULL,?,?)", (i, ts, cat, content, f"transcript {ts}", f"{ts}.m4a", deleted))
    c.commit(); memory.init_schema(c)
    return d, db, c

def reset():
    fakes.STATE.update({"entries": [], "ollama_status": 200, "ollama_mode": ""}); fakes.GENERATE_ANSWER["text"] = ""
    fakes.EMBED_CALLS.clear(); fakes.OLLAMA_CALLS.clear()

# --- embedding upkeep ------------------------------------------------------------------
reset(); d, db, c = fresh()
check("endpoint derived from OLLAMA_URL", memory.ollama_endpoint("/api/embed") == f"{URL}/api/embed")
n = memory.embed_pending(c)
check("every live entry embedded, the deleted one skipped",
      n == 5 and sorted(r[0] for r in c.execute("SELECT note_id FROM note_embeddings")) == [1, 2, 3, 4, 5])
check("embedded in batches with the configured model", fakes.EMBED_CALLS[0]["model"] == "test-embed")
v = memory.unpack(c.execute("SELECT vector FROM note_embeddings WHERE note_id = 1").fetchone()[0])
check("vectors stored at unit length", abs(math.sqrt(sum(x * x for x in v)) - 1) < 1e-4)
check("a second pass has nothing to do", memory.embed_pending(c) == 0)
c.execute("UPDATE lab_notes SET content = 'Rewritten by Redo' WHERE id = 3"); c.commit()
check("changed text is re-embedded, and only that", memory.stale_entries(c) == [(3, "ToDo: Rewritten by Redo")]
      and memory.embed_pending(c) == 1)
os.environ["OLLAMA_EMBED_MODEL"] = "other-embed"
check("switching embedding model re-embeds everything", memory.embed_pending(c) == 5)
os.environ["OLLAMA_EMBED_MODEL"] = "test-embed"; memory.embed_pending(c)

# --- search ----------------------------------------------------------------------------
vectors = memory.load_vectors(c)
q = memory.unpack(memory.pack(fakes.fake_embedding("the wash buffer on the plates overnight")))
top = [nid for _, nid in memory.nearest(vectors, q, 3)]
check("search finds the wash-buffer entries first", set(top[:2]) <= {1, 2, 4} and 3 not in top[:2])
check("deleted entries never come back", 6 not in vectors)
rel = [nid for _, nid in memory.related(c, 1, k=4)]
check("related leaves out the entry's own recording", 2 not in rel and 1 not in rel and rel[0] == 4)

# --- ask -------------------------------------------------------------------------------
fakes.GENERATE_ANSWER["text"] = "The wash buffer keeps drying out [#1] [#4]."
answer, sources = memory.ask(c, "what have I said about the wash buffer drying out?", k=3)
prompt = fakes.OLLAMA_CALLS[-1]["prompt"]
check("answer comes back with ranked sources", answer.startswith("The wash buffer") and [s[1] for s in sources][:1][0] in (1, 2, 4)
      and sources[0][0] >= sources[-1][0])
check("prompt carries the entries with ids, dates and the question",
      "[#1] 2026-02-09 Idea: The wash buffer dries" in prompt and "QUESTION: what have I said" in prompt
      and "pipette tips" not in prompt)
check("answers with the main model, no thinking pass", fakes.OLLAMA_CALLS[-1]["model"] == "test-model"
      and fakes.OLLAMA_CALLS[-1]["think"] is False)
_, _, empty = fresh()
check("an empty memory says how to fill it", "--backfill" in memory.ask(empty, "anything")[0])

# --- failure and privacy --------------------------------------------------------------
fakes.STATE["ollama_status"] = 500
try: memory.embed_pending(fresh()[2]); check("Ollama down raises (the worker catches it)", False)
except RuntimeError: check("Ollama down raises (the worker catches it)", True)
fakes.STATE["ollama_status"] = 200
out = io.StringIO()
with contextlib.redirect_stdout(out): memory.stats(c)
check("--stats prints numbers, never note text", "entries: 5" in out.getvalue() and "p50=" in out.getvalue()
      and not any(w in out.getvalue() for w in ("buffer", "pipette", "plate", "Rewritten")))

# --- the ask.py command ----------------------------------------------------------------
env = {**os.environ, "HOME": d, "NOTEINATOR_ENV_FILE": sealed.ENV_FILE}
r = subprocess.run([sys.executable, os.path.join(REPO, "ask.py"), "--db", db, "--sources", "-k", "2",
                    "the wash buffer on the plates overnight"], capture_output=True, text=True, env=env)
check("ask.py --sources lists the closest entries", r.returncode == 0 and "Sources:" in r.stdout
      and r.stdout.count("[#") == 2, )
c.execute("INSERT INTO lab_notes VALUES (7,'2026-03-01','Idea','A brand new idea about the plate reader','t','x','x.m4a',NULL)"); c.commit()
r = subprocess.run([sys.executable, os.path.join(REPO, "ask.py"), "--db", db, "plate reader ideas?"],
                   capture_output=True, text=True, env=env)
check("ask.py embeds new entries first, then answers", r.returncode == 0 and "embedding 1 new" in r.stdout
      and "The wash buffer keeps" in r.stdout)

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
