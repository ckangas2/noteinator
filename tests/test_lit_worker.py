"""Tests for lit_worker.py: the literature pass and the notebook's Redo button.

Runs the worker as a subprocess, the way scribe and the notebook do, against a
fake Ollama and a fake OpenClaw gateway, with settings coming from an env file.
Nothing real is touched. Standard library only.

    python3 tests/test_lit_worker.py
"""
import sealed   # first: keeps this machine's real settings out (see sealed.py)
import os, sqlite3, subprocess, sys, tempfile, time
HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
SCRATCH = tempfile.mkdtemp(prefix="noteinator-test-")
sys.path.insert(0, HERE); import fakes
srv = fakes.start(); URL = f"http://127.0.0.1:{srv.server_port}"
results = []
def check(name, ok): results.append(ok); print(("PASS " if ok else "FAIL ") + name)

def fresh(token=True, model="qwen-q8:latest"):
    d = tempfile.mkdtemp(dir=SCRATCH); db = os.path.join(d, "lab_notebook.db")
    with open(os.path.join(d, "noteinator.env"), "w") as f:
        f.write(f"# test settings\nOLLAMA_MODEL={model}\nOLLAMA_URL={URL}/api/generate\n"
                f"OPENCLAW_GATEWAY_URL={URL}\n" + ('OPENCLAW_GATEWAY_TOKEN="tok123"\n' if token else ""))
    c = sqlite3.connect(db)
    c.executescript("""
    CREATE TABLE lab_notes (id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
      category TEXT DEFAULT 'General', content TEXT NOT NULL, raw_transcript TEXT, recorded_at TEXT, audio_file TEXT,
      needs_lit_search INTEGER DEFAULT 0, lit_query TEXT, manual_note TEXT, deleted_at TIMESTAMP);
    -- added by app.R's startup migration, as on bigtop
    ALTER TABLE lab_notes ADD COLUMN redo_request TEXT;
    ALTER TABLE lab_notes ADD COLUMN redo_requested_at TEXT;
    CREATE TABLE entry_history (history_id INTEGER PRIMARY KEY AUTOINCREMENT, parent_id INTEGER, old_transcript TEXT,
      archived_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE entry_attachments (attach_id INTEGER PRIMARY KEY AUTOINCREMENT, parent_id INTEGER, filename TEXT,
      uploaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE note_literature (lit_id INTEGER PRIMARY KEY AUTOINCREMENT, parent_id INTEGER NOT NULL UNIQUE,
      category TEXT, query TEXT, response TEXT, agent TEXT, status TEXT, attempts INTEGER DEFAULT 0,
      ran_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
    """); c.commit()
    return d, db, c

def note(c, i, tr, cat="Idea", lit=1, q="acoustic pipettor calibration", ts="2026-11-29 17:16:03", audio="a.m4a", tags=None, content="old"):
    c.execute("INSERT INTO lab_notes (id,timestamp,category,content,raw_transcript,recorded_at,audio_file,"
              "needs_lit_search,lit_query,manual_note) VALUES (?,?,?,?,?,?,?,?,?,?)",
              (i, ts, cat, content, tr, "2026-11-29T11:16:00-06:00", audio, lit, q, tags))

def request(c, ids, req="req-0001"):
    c.execute(f"UPDATE lab_notes SET redo_request=?, redo_requested_at=CURRENT_TIMESTAMP "
              f"WHERE id IN ({','.join(map(str, ids))})", (req,)); c.commit()

def worker(d, db, *extra, env_extra=None, wait=True):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OLLAMA", "OPENCLAW", "NOTES_DIR", "NOTEINATOR"))}
    env_file = os.path.join(d, "noteinator.env")
    if not os.path.exists(env_file):
        open(env_file, "w").close()     # an empty file stops the search before a real one (see sealed.py)
    env.update(HOME=d, NOTEINATOR_ENV_FILE=env_file, **(env_extra or {}))
    cmd = [sys.executable, os.path.join(REPO, "lit_worker.py"), "--db", db, "--limit", "3", *extra]
    if not wait: return subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    return subprocess.run(cmd, env=env, capture_output=True, text=True)

E = lambda cat, content, q=None: {"category": cat, "content": content, "needs_lit_search": q is not None, "lit_query": q}
def reset(**kw):
    fakes.STATE.update({"entries": [], "ollama_status": 200, "ollama_mode": "", "gateway_delay": 0, "gateway_fail_for": "", **kw})
    fakes.OLLAMA_CALLS.clear(); fakes.GATEWAY_CALLS.clear()

# --- 1. the real case: same number of entries ----------------------------------------
reset(entries=[E("Idea", "robotic pipettor calibration drift", "robotic pipettor calibration"),
               E("Idea", "log the calibration each run", "pipettor calibration logging")])
d, db, c = fresh()
note(c, 911, "set up the robotic pipettor", tags="automation;big idea"); note(c, 912, "set up the robotic pipettor")
c.execute("INSERT INTO entry_history (parent_id, old_transcript) VALUES (911, 'set up the robotic pipe header')")
c.execute("INSERT INTO entry_attachments (parent_id, filename) VALUES (911, 'gel.png')")
c.execute("INSERT INTO note_literature (parent_id,category,query,response,agent,status,attempts) "
          "VALUES (911,'Idea','acoustic pipettor','old answer','grounded-pig','ok',1)")
request(c, [911, 912]); r = worker(d, db)
rows = {i: (cat, ct, q) for i, cat, ct, q in c.execute("SELECT id, category, content, lit_query FROM lab_notes WHERE deleted_at IS NULL")}
lit = {p: (q, resp) for p, q, resp in c.execute("SELECT parent_id, query, response FROM note_literature")}
check("1 same ids, rebuilt content", set(rows) == {911, 912} and rows[911][1] == "robotic pipettor calibration drift")
check("1 literature replaced with the corrected queries", lit.get(911, ("",))[0] == "robotic pipettor calibration" and 912 in lit)
check("1 the agent never saw the misheard word", all("acoustic" not in g["messages"][0]["content"] for g in fakes.GATEWAY_CALLS)
      and len(fakes.GATEWAY_CALLS) == 2)
check("1 extraction read the corrected transcript", "robotic" in fakes.OLLAMA_CALLS[0]["prompt"])
check("1 tags, attachment and history kept", c.execute("SELECT manual_note FROM lab_notes WHERE id=911").fetchone()[0] == "automation;big idea"
      and c.execute("SELECT parent_id FROM entry_attachments").fetchone()[0] == 911
      and c.execute("SELECT parent_id FROM entry_history").fetchone()[0] == 911)
arch = c.execute("SELECT anchor_id, redo_request, note_id, content, lit_query, lit_response, raw_transcript "
                 "FROM extraction_history ORDER BY archive_id").fetchall()
check("1 old entries and literature archived under the anchor",
      [(a[0], a[1], a[2], a[3]) for a in arch] == [(911, "req-0001", 911, "old"), (911, "req-0001", 912, "old")]
      and arch[0][4] == "acoustic pipettor calibration" and arch[0][5] == "old answer" and arch[1][5] is None
      and arch[0][6] == "set up the robotic pipettor")
check("1 request cleared", c.execute("SELECT COUNT(*) FROM lab_notes WHERE redo_request IS NOT NULL").fetchone()[0] == 0)
check("1 settings came from the env file (token, model)", fakes.GATEWAY_CALLS[0]["auth"] == "Bearer tok123"
      and fakes.OLLAMA_CALLS[0]["model"] == "qwen-q8:latest" and "settings filled in from" in r.stderr)

# --- 2. shrink 3 -> 1 ------------------------------------------------------------------
reset(entries=[E("ToDo", "Order pipette tips")])
d, db, c = fresh()
note(c, 1, "t", tags="a"); note(c, 2, "t", tags="b;a"); note(c, 3, "t", tags="c")
c.execute("INSERT INTO entry_attachments (parent_id, filename) VALUES (3, 'x.png')")
c.execute("INSERT INTO entry_history (parent_id, old_transcript) VALUES (2, 'old')")
c.execute("INSERT INTO note_literature (parent_id,status,attempts) VALUES (2,'ok',1)")
request(c, [1, 2, 3]); worker(d, db)
live = [r[0] for r in c.execute("SELECT id FROM lab_notes WHERE deleted_at IS NULL")]
check("2 extras soft-deleted, anchor kept", live == [1] and c.execute("SELECT COUNT(*) FROM lab_notes WHERE deleted_at IS NOT NULL").fetchone()[0] == 2)
check("2 tags merged onto the anchor", c.execute("SELECT manual_note FROM lab_notes WHERE id=1").fetchone()[0] == "a;b;c")
check("2 attachment and history moved to the anchor", c.execute("SELECT parent_id FROM entry_attachments").fetchone()[0] == 1
      and c.execute("SELECT parent_id FROM entry_history").fetchone()[0] == 1)
check("2 all three replaced entries archived",
      [r[0] for r in c.execute("SELECT note_id FROM extraction_history WHERE anchor_id = 1 ORDER BY note_id")] == [1, 2, 3])
check("2 old literature cleared; ToDo not searched", c.execute("SELECT COUNT(*) FROM note_literature").fetchone()[0] == 0 and not fakes.GATEWAY_CALLS)

# --- 3. grow 1 -> 3 --------------------------------------------------------------------
reset(entries=[E("Idea", "a", "qa"), E("Protocol", "b", "qb"), E("Data", "c")])
d, db, c = fresh()
note(c, 7, "longer recording", ts="2026-12-01 09:00:00", audio="g.m4a")
request(c, [7]); worker(d, db)
new = c.execute("SELECT id, timestamp, audio_file, raw_transcript, recorded_at FROM lab_notes WHERE deleted_at IS NULL ORDER BY id").fetchall()
check("3 two new rows in the same recording", len(new) == 3 and all(r[1:] == new[0][1:] for r in new))
check("3 both flagged entries searched, request cleared", len(fakes.GATEWAY_CALLS) == 2
      and c.execute("SELECT COUNT(*) FROM lab_notes WHERE redo_request IS NOT NULL").fetchone()[0] == 0)

# --- 4. Ollama down: nothing overwritten ----------------------------------------------
reset(ollama_status=500)
d, db, c = fresh()
note(c, 5, "t", content="good summary")
c.execute("INSERT INTO note_literature (parent_id,query,response,status,attempts) VALUES (5,'q','good answer','ok',1)")
request(c, [5]); r = worker(d, db)
check("4 failed extraction leaves entries and literature alone",
      c.execute("SELECT content FROM lab_notes WHERE id=5").fetchone()[0] == "good summary"
      and c.execute("SELECT response FROM note_literature WHERE parent_id=5").fetchone()[0] == "good answer")
check("4 nothing archived when nothing was replaced",
      c.execute("SELECT COUNT(*) FROM extraction_history").fetchone()[0] == 0)
check("4 request still cleared, failure logged", c.execute("SELECT redo_request FROM lab_notes WHERE id=5").fetchone()[0] is None
      and "failed, entries left as they were" in r.stderr)

# --- 5. no gateway token: entries still rebuilt ---------------------------------------
reset(entries=[E("Idea", "rebuilt", "q")])
d, db, c = fresh(token=False)
note(c, 6, "t"); request(c, [6]); r = worker(d, db)
check("5 rebuilt without a token, no search, request cleared",
      c.execute("SELECT content, redo_request FROM lab_notes WHERE id=6").fetchone() == ("rebuilt", None)
      and not fakes.GATEWAY_CALLS and "no OPENCLAW_GATEWAY_TOKEN" in r.stderr)

# --- 6. Redo clicked while another pass holds the lock --------------------------------
reset(entries=[E("Idea", "redone", "qr")], gateway_delay=2)
d, db, c = fresh()
note(c, 20, "busy", q="slow search", ts="2026-12-02 10:00:00", audio="s.m4a")       # pending normal note
note(c, 21, "redo me", ts="2026-12-02 11:00:00", audio="r.m4a"); c.commit()
c.execute("INSERT INTO note_literature (parent_id,status,attempts) VALUES (21,'ok',1)"); c.commit()
a = worker(d, db, wait=False); time.sleep(1.0)            # A is now waiting on the slow agent
request(c, [21]); b = worker(d, db)                       # B finds the lock taken
out_a, _ = a.communicate(timeout=60)
check("6 second worker backs off", "another pass is already running" in b.stderr)
check("6 the busy worker serves the Redo before exiting",
      c.execute("SELECT content, redo_request FROM lab_notes WHERE id=21").fetchone() == ("redone", None))

# --- 7. the environment beats the env file; agent name is configurable ---------------
reset(entries=[E("Idea", "x", "q")])
d, db, c = fresh()
note(c, 30, "t"); request(c, [30])
worker(d, db, env_extra={"OLLAMA_MODEL": "from-environment", "OPENCLAW_AGENT": "other-pig"})
check("7 environment wins over the file", fakes.OLLAMA_CALLS[0]["model"] == "from-environment")
check("7 OPENCLAW_AGENT picks the agent", fakes.GATEWAY_CALLS[0]["model"] == "openclaw/other-pig")

# --- 8. dry run changes nothing --------------------------------------------------------
reset(entries=[E("Idea", "x", "q")])
d, db, c = fresh()
note(c, 40, "t"); request(c, [40])
before = c.execute("SELECT * FROM lab_notes").fetchall()
r = worker(d, db, "--dry-run")
check("8 dry run leaves the database alone", c.execute("SELECT * FROM lab_notes").fetchall() == before
      and not fakes.OLLAMA_CALLS and "would rebuild" in r.stderr)

# --- 9. legacy row without a transcript ---------------------------------------------
reset(entries=[E("Observation", "obs")])
d, db, c = fresh()
note(c, 50, None, content="the old v10 summary"); request(c, [50]); worker(d, db)
check("9 legacy row rebuilt from its content", "the old v10 summary" in fakes.OLLAMA_CALLS[0]["prompt"]
      and c.execute("SELECT raw_transcript FROM lab_notes WHERE id=50").fetchone()[0] == "the old v10 summary")

# --- 10. a failed Redo search isn't retried in the same run ---------------------------
reset(entries=[E("Idea", "x", "boom query")], gateway_fail_for="boom query")
d, db, c = fresh()
note(c, 60, "t"); request(c, [60]); worker(d, db)
check("10 failed search counted once, left for a later run",
      c.execute("SELECT status, attempts FROM note_literature WHERE parent_id=60").fetchone() == ("http_500", 1)
      and len(fakes.GATEWAY_CALLS) == 1)

# --- 11. ordinary flagged notes still work as before --------------------------------
reset()
d, db, c = fresh()
note(c, 70, "t", q="plain query", ts="2026-12-03 10:00:00", audio="p.m4a"); c.commit(); worker(d, db)
check("11 normal literature pass unchanged", c.execute("SELECT status, query FROM note_literature WHERE parent_id=70").fetchone() == ("ok", "plain query"))

# --- 12. two Redos keep two snapshots ---------------------------------------------
reset(entries=[E("Idea", "first redo", "q1")])
d, db, c = fresh()
note(c, 80, "t", content="original"); request(c, [80], "req-aaaa"); worker(d, db)
fakes.STATE["entries"] = [E("Idea", "second redo", "q2")]
request(c, [80], "req-bbbb"); worker(d, db)
snaps = c.execute("SELECT redo_request, content FROM extraction_history WHERE anchor_id = 80 ORDER BY archive_id").fetchall()
check("12 each Redo archives what it replaced", snaps == [("req-aaaa", "original"), ("req-bbbb", "first redo")]
      and c.execute("SELECT content FROM lab_notes WHERE id = 80").fetchone()[0] == "second redo")

# --- 13. notes show as "searching" from the start of the pass until done ------------
reset(gateway_delay=2)
d, db, c = fresh()
note(c, 90, "t", q="slow query", ts="2026-12-03 10:00:00", audio="s.m4a")
note(c, 91, "u", q="queued query", ts="2026-12-03 10:01:00", audio="u.m4a"); c.commit()
a = worker(d, db, wait=False); seen = []
for _ in range(60):
    time.sleep(0.05)
    seen = c.execute("SELECT parent_id, status, attempts FROM note_literature ORDER BY parent_id").fetchall()
    if len(seen) == 2: break
check("13 every note of the pass is marked searching, attempt not yet counted",
      seen == [(90, "searching", 0), (91, "searching", 0)])
a.kill(); a.wait()                                     # the worker dies mid-search
reset(); worker(d, db)
check("13 a pass cut short is picked up by the next one",
      c.execute("SELECT status, attempts FROM note_literature ORDER BY parent_id").fetchall() == [("ok", 1), ("ok", 1)])

# --- 14. the agent is told how to report an empty database ---------------------------
reset()
d, db, c = fresh()
note(c, 95, "t", q="a query no database will match"); c.commit()
r = worker(d, db, "--dry-run")
prompt = r.stdout
check("14 the prompt tells the agent to read each database's status, not guess at an outage",
      "outage" in prompt and "status" in prompt and "a query no database will match" in prompt)
check("14 and to spend a call on grants rather than report the gap",
      'sources="grants"' in prompt)
check("14 and to end with the terms it actually searched",
      "Searched: term one; term two" in prompt and "actually passed to the search tool" in prompt)

import shutil; shutil.rmtree(SCRATCH, ignore_errors=True)
print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
