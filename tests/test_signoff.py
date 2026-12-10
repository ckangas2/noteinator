"""Tests for signoff.py -- the day sign-off and its hash chain.

The notebook contents here are invented. Standard library only.

    python3 tests/test_signoff.py
"""
import sealed   # first: keeps this machine's real settings out (see sealed.py)
import os, sqlite3, subprocess, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)
import signoff

results = []
def check(name, ok): results.append(ok); print(("PASS " if ok else "FAIL ") + name)

# Three days of invented entries. Recorded times carry an offset, as the phone sends them.
NOTES = [
    (1, "2026-03-02T09:12:00-06:00", "Idea", "try the longer soak before the second rinse"),
    (2, "2026-03-02T16:40:00-06:00", "ToDo", "order another box of gloves"),
    (3, "2026-03-03T08:05:00-06:00", "Observation", "the widget hums when the lid is open"),
    (4, "2026-03-04T11:30:00-06:00", "Protocol", "warm the bath for twenty minutes first"),
]

def fresh(notes=NOTES):
    d = tempfile.mkdtemp(); db = os.path.join(d, "lab_notebook.db")
    c = sqlite3.connect(db)
    c.execute("""CREATE TABLE lab_notes (id INTEGER PRIMARY KEY, timestamp DATETIME, category TEXT,
                 content TEXT, raw_transcript TEXT, recorded_at TEXT, audio_file TEXT,
                 deleted_at TIMESTAMP)""")
    for i, when, cat, content in notes:
        c.execute("INSERT INTO lab_notes VALUES (?,?,?,?,?,?,?,NULL)",
                  (i, when.replace("T", " ")[:19], cat, content, "transcript", when, "a.m4a"))
    c.commit()
    signoff.init_schema(c)
    return d, db, c

# --- grouping by day ---------------------------------------------------------------------
d, db, c = fresh()
check("entries group by the local day they were recorded",
      [e[0] for e in signoff.day_entries(c, "2026-03-02")] == [1, 2]
      and [e[0] for e in signoff.day_entries(c, "2026-03-03")] == [3])
check("a day with nothing in it is empty, not an error", signoff.day_entries(c, "2026-03-09") == [])
st = signoff.status(c, "2026-03-02")
check("an unsigned day says so", st["entry_count"] == 2 and st["signed"] is False)

# --- signing ------------------------------------------------------------------------------
st = signoff.sign_day(c, "2026-03-02", note="quiet morning")
check("signing records the entries it covered",
      st["signed"] and st["signed_entry_ids"] == [1, 2] and st["note"] == "quiet morning")
check("the first signed day chains to the genesis hash", st["prev_hash"] == signoff.GENESIS)
check("a signed day starts out unchanged", st["unchanged"] is True)
try:
    signoff.sign_day(c, "2026-03-02"); check("signing twice is refused", False)
except ValueError as e:
    check("signing twice is refused", "already signed" in str(e))
try:
    signoff.sign_day(c, "2026-03-09"); check("signing an empty day is refused", False)
except ValueError as e:
    check("signing an empty day is refused", "nothing to sign" in str(e))

st2 = signoff.sign_day(c, "2026-03-03")
check("the next day chains to the one before it", st2["prev_hash"] == st["chain_hash"])
check("each day's hash differs", st2["chain_hash"] != st["chain_hash"])
checked, problems = signoff.verify(c)
check("a fresh chain verifies", checked == 2 and problems == [])

# --- tamper evidence ----------------------------------------------------------------------
c.execute("UPDATE lab_notes SET content = 'quietly rewritten later' WHERE id = 1"); c.commit()
checked, problems = signoff.verify(c)
check("editing a signed entry is caught",
      any(p == ("2026-03-02", "entries changed since signing") for p in problems))
check("and the day itself reports it", signoff.status(c, "2026-03-02")["unchanged"] is False)
check("the later day is untouched by it", signoff.status(c, "2026-03-03")["unchanged"] is True)

c.execute("UPDATE lab_notes SET content = 'try the longer soak before the second rinse' WHERE id = 1"); c.commit()
check("putting the text back makes it match again", signoff.verify(c)[1] == [])

c.execute("UPDATE lab_notes SET deleted_at = '2026-03-05' WHERE id = 2"); c.commit()
check("deleting a signed entry is caught", signoff.verify(c)[1] != [])
c.execute("UPDATE lab_notes SET deleted_at = NULL WHERE id = 2"); c.commit()

c.execute("UPDATE lab_notes SET category = 'Data' WHERE id = 3"); c.commit()
check("recategorising a signed entry is caught too",
      any(d == "2026-03-03" for d, _ in signoff.verify(c)[1]))
c.execute("UPDATE lab_notes SET category = 'Observation' WHERE id = 3"); c.commit()

c.execute("UPDATE lab_notes SET raw_transcript = 'a corrected transcript' WHERE id = 3"); c.commit()
check("correcting a transcript does NOT break the signature", signoff.verify(c)[1] == [])

# --- covering your tracks breaks the chain -------------------------------------------------
d2, db2, c2 = fresh()
signoff.sign_day(c2, "2026-03-02"); signoff.sign_day(c2, "2026-03-03"); signoff.sign_day(c2, "2026-03-04")
check("three days verify", c2.execute("SELECT COUNT(*) FROM day_signoff").fetchone()[0] == 3
      and signoff.verify(c2)[1] == [])
# edit an entry, then re-sign that day alone to hide it
c2.execute("UPDATE lab_notes SET content = 'rewritten after the fact' WHERE id = 1"); c2.commit()
signoff.sign_day(c2, "2026-03-02", force=True)
checked, problems = signoff.verify(c2)
check("re-signing a past day to cover an edit breaks every later day",
      {day for day, _ in problems} >= {"2026-03-03"} and len(problems) >= 1)
check("and the break is reported as a chain break, not a content change",
      any("chain broken" in what for _, what in problems))

# --- a late entry on a signed day ----------------------------------------------------------
d3, db3, c3 = fresh()
signoff.sign_day(c3, "2026-03-02")
c3.execute("INSERT INTO lab_notes VALUES (9,'2026-03-02 23:50:00','Idea','one more thought',"
           "'t','2026-03-02T23:50:00-06:00','b.m4a',NULL)"); c3.commit()
st = signoff.status(c3, "2026-03-02")
check("an entry added after signing shows up as a change",
      st["unchanged"] is False and st["entry_count"] == 3 and st["signed_entry_count"] == 2)
st = signoff.sign_day(c3, "2026-03-02", force=True)
check("re-signing takes it in", st["unchanged"] and st["signed_entry_ids"] == [1, 2, 9])

# --- the command line ------------------------------------------------------------------------
env = {**os.environ, "HOME": d3, "NOTEINATOR_ENV_FILE": sealed.ENV_FILE}
def run(*a):
    return subprocess.run([sys.executable, os.path.join(REPO, "signoff.py"), "--db", db3, *a],
                          capture_output=True, text=True, env=env)
r = run("--day", "2026-03-03")
check("the CLI describes an unsigned day", r.returncode == 0 and "not signed" in r.stdout)
r = run("--day", "2026-03-03", "--sign", "--note", "long day")
check("the CLI signs a day", r.returncode == 0 and "signed." in r.stdout)
r = run("--verify")
check("the CLI verifies", r.returncode == 0 and "chain intact" in r.stdout)
r = run("--day", "2026-03-09", "--sign")
check("the CLI refuses an empty day without a traceback",
      r.returncode == 1 and "nothing to sign" in r.stdout and "Traceback" not in r.stderr)
r = run("--list", "400")
check("--list shows days that have something in them", r.returncode == 0 and "2026-03-03" in r.stdout)
check("the CLI never prints note text",
      not any(w in r.stdout for w in ("soak", "gloves", "widget", "bath", "long day")))

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
