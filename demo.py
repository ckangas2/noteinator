#!/usr/bin/env python3
"""
demo.py -- a notebook full of invented entries, for showing the thing to someone.

Normally you don't run this yourself: the notebook has a **Demo** button in its
header that builds this and switches that browser tab over to it. Your own notebook
is untouched and still open in any other tab.

    python demo.py --build          # make (or refresh) the demo notebook
    python demo.py --simulate       # push one "recording" through, live
    python demo.py --where          # print the demo folder
    python demo.py --run            # serve the demo on its own port instead (optional)

In the demo the header carries a DEMO badge, a "Simulate a recording" button and a
way back to your own notebook. Simulating walks a recording through receiving,
transcribing, extracting and saving, so the processing card appears, moves and turns
into real entries. The notes are extracted by your local model from a written-out
transcript, so what the model does is real -- only the audio is pretend, which is
why demo entries have no Play button.

The entries are a protein expression and purification project: expressing a tagged
protein in E. coli, nickel columns, a Bradford assay, a plate reader, GFP as a
folding reporter. It reads like a real notebook without being anyone's.
"""
import argparse
import os
import random
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_DIR = Path(os.getenv("NOTEINATOR_DEMO_DIR", HERE / "demo-data"))
DEFAULT_PORT = os.getenv("NOTEINATOR_DEMO_PORT", "3849")

# (days ago, hour, minute, transcript, [(category, note, lit_query or None)], tags)
SCRIPT = [
 (0, 9, 12, "Okay so the overnight culture came up cloudy again even though I knocked the temperature down to eighteen, so the lower temperature on its own isn't fixing it. Next time I want to try inducing later, maybe at an OD of point eight instead of point six, and see whether that pulls more of it into the soluble fraction.",
  [("Observation", "Overnight culture still cloudy at 18 degrees, so lower temperature alone isn't solving it.", None),
   ("Idea", "Induce later, around OD 0.8 instead of 0.6, and check whether more protein stays soluble.", "induction OD soluble protein yield")], "expression;troubleshooting"),
 (0, 8, 2, "Reminder to order more nickel resin, we are down to about one column's worth, and the imidazole stock is getting low too.",
  [("ToDo", "Order nickel resin, down to roughly one column's worth.", None),
   ("ToDo", "Order imidazole, stock running low.", None)], ""),
 (1, 16, 41, "The elution came off much cleaner when I washed with twenty millimolar imidazole first instead of going straight to the high concentration. There is still a faint band higher up but the main one is sharp.",
  [("Protocol", "Wash with 20 mM imidazole before the high-imidazole elution; the elution comes off cleaner.", None),
   ("Observation", "A faint higher band remains after the improved wash, but the main band is sharp.", "his tag purification wash imidazole contaminant")], "purification"),
 (1, 11, 23, "What if the thing that is actually limiting us is not expression at all but how fast it folds, in which case a folding reporter fused on the end would tell us far more than another gel would.",
  [("Idea", "The limit may be folding rate, not expression; a fused folding reporter would say more than another gel.", "folding reporter fusion protein solubility")], "big idea"),
 (2, 14, 8, "Bradford on this morning's samples read high across the board, which I don't trust because there was still detergent in the buffer from the wash step. I'll redo it with the detergent-compatible kit.",
  [("Data", "Bradford readings high across all of this morning's samples.", None),
   ("Observation", "Detergent carried over from the wash step, which interferes with Bradford.", "bradford assay detergent interference"),
   ("ToDo", "Redo the protein quantification with the detergent-compatible kit.", None)], "assays"),
 (3, 10, 55, "Plate reader was giving nonsense on the edge wells again. I think it is evaporation overnight, so from now on I'm filling the outer ring with buffer and only using the inner wells for anything I care about.",
  [("Observation", "Edge wells on the plate reader give unreliable readings, likely evaporation overnight.", None),
   ("Protocol", "Fill the outer ring with buffer and use only inner wells for real samples.", None)], "plate reader"),
 (4, 9, 30, "Thawed a new vial from the working stock and it grew noticeably slower than the last one. Worth checking whether that vial has been through more freeze-thaws than I think.",
  [("Observation", "New vial from the working stock grew more slowly than the previous one.", None),
   ("ToDo", "Check the freeze-thaw history of the current working stock vials.", None)], "stocks"),
 (6, 15, 12, "Long shot but if the tagged version keeps aggregating we could move the tag to the other end, there is a decent chance the current position is sitting right on top of the bit that needs to fold first.",
  [("Idea", "Move the tag to the opposite terminus; its current position may block the region that folds first.", "affinity tag position protein folding aggregation")], "big idea;expression"),
 (7, 13, 47, "Ran the gel from yesterday's prep. Two clean bands in the elution lanes, nothing in the flow-through, so basically all of it bound this time.",
  [("Data", "Elution lanes show two clean bands; nothing in the flow-through.", None),
   ("Observation", "Essentially all of the protein bound to the column this run.", None)], "gels"),
 (9, 8, 21, "Note for the protocol, the resin needs a full twenty minutes to equilibrate before you load, I rushed it last week and the binding was visibly worse.",
  [("Protocol", "Equilibrate the resin a full 20 minutes before loading; rushing it worsens binding.", None)], "purification"),
 (11, 17, 3, "The centrifuge in the shared room is making a noise on spin-down that it was not making last month. I have put a note on it but somebody should look properly.",
  [("Maintenance", "Shared centrifuge makes an unusual noise on spin-down, new since last month.", None),
   ("ToDo", "Get the shared centrifuge looked at properly.", None)], "equipment"),
 (13, 10, 38, "Talked it through with the group and the consensus was that the aggregation is probably happening during concentration rather than during expression, which is a completely different problem.",
  [("Discussion", "Group consensus: aggregation likely happens during concentration, not expression.", None),
   ("Idea", "Treat concentration, not expression, as the place to intervene.", "protein aggregation during concentration")], "discussion"),
 (16, 9, 5, "Forgot to write this down at the time, the buffer we switched to three weeks ago is a different pH than the old one, half a unit lower, which might explain a few things.",
  [("Observation", "The buffer switched three weeks ago is half a pH unit lower than the previous one.", None),
   ("Idea", "Re-examine recent results in light of the buffer pH change.", None)], "buffers;follow up"),
 (20, 14, 29, "First go at the new construct. Expression is there on the gel but it is all in the pellet, none in the supernatant, so it is going into inclusion bodies.",
  [("Data", "New construct expresses, but the product is entirely in the pellet.", None),
   ("Observation", "Protein is going into inclusion bodies rather than staying soluble.", "inclusion bodies soluble expression E coli")], "expression"),
]

LIT_RESPONSE = """**Known already?** Partly. Lower induction temperature and later induction are both
well described for improving soluble yield, though the optimum is strain and construct
specific and usually found empirically.

**Nearest prior art**
- Reviews of soluble expression in *E. coli* cover temperature, induction point and inducer
  concentration as the usual first three variables to try.
- Several groups report that induction at higher cell density helps when the protein is
  toxic, and hurts when the limit is folding capacity, so the direction of the effect is
  itself informative.

**What would be new here** is the pairing with a folding reporter: using the reporter to
tell those two cases apart, rather than inferring from yield alone.

*Demo briefing -- written for this sample notebook, not a real literature search.*

Searched: soluble expression temperature induction; folding reporter (grants)"""

# What the pretend literature search "finds" for the simulated recording.
SIM_BRIEFING = """**Known already?** Mostly. Running conditions side by side on one plate is the
standard way to keep day-to-day variation out of a comparison.

**Worth checking** is position on the plate: edge wells evaporate faster, so alternating
the two buffers across the plate, rather than giving each its own half, keeps that out too.

*Demo briefing -- written for this sample notebook, not a real literature search.*

Searched: plate layout edge effects; buffer comparison assay design"""

SIM_TRANSCRIPT = ("Quick thought before I forget, if we run the two buffers side by side on the same "
                  "plate rather than on separate days, that takes the day to day drift out of the "
                  "comparison entirely. Also I should order more wide-bore tips, we are nearly out.")
SIM_FALLBACK = [{"category": "Idea",
                 "content": "Run both buffers side by side on one plate to remove day-to-day drift from the comparison.",
                 "needs_lit_search": True, "lit_query": "plate layout effects in buffer comparison assays"},
                {"category": "ToDo", "content": "Order more wide-bore tips.",
                 "needs_lit_search": False, "lit_query": None}]


MARKER = ".demo-notebook"      # written by --build; proves a folder is ours to write to


def real_data_dir() -> Path:
    """Where the real notebook lives. NOTES_DIR is deliberately ignored when it points
    at a demo folder: --run sets NOTES_DIR to the demo folder so the notebook reads it,
    and the simulate button inherits that, so trusting it here would have the demo
    mistake its own folder for the real one."""
    for var in ("NOTES_DIR", "NOTEINATOR_BASE_DIR"):
        value = os.getenv(var)
        if value and not (Path(value).expanduser() / MARKER).exists():
            return Path(value).expanduser().resolve()
    return Path(os.path.expanduser("~")).resolve() / "noteinator-data"


def is_demo_folder(folder: Path) -> bool:
    return (folder / MARKER).exists()


def guard(folder: Path, must_exist=False):
    """Never, ever write demo data into a notebook that isn't the demo's own.

    A folder is ours if --build marked it. Anything else is refused if it is the
    real notebook, or if it already holds a database we didn't make.
    """
    folder = folder.expanduser()
    resolved = folder.resolve() if folder.exists() else folder.absolute()
    if is_demo_folder(folder):
        return
    if must_exist:
        sys.exit(f"{folder} isn't a demo notebook (no {MARKER} in it). "
                 f"Build one first: python demo.py --build --dir {folder}")
    if resolved == real_data_dir():
        sys.exit(f"refusing to use {folder}: that's your real notebook. "
                 f"Set NOTEINATOR_DEMO_DIR to an empty folder.")
    if (folder / "lab_notebook.db").exists():
        sys.exit(f"refusing to use {folder}: it holds a notebook with no {MARKER} in it, "
                 f"so this isn't a demo folder demo.py made. Point --dir at an empty "
                 f"folder, or delete {folder} if it really was just the demo.")


def build(folder: Path, seed=7):
    guard(folder)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / MARKER).write_text(
        "This folder holds Noteinator's demo notebook: invented entries, built by "
        "demo.py.\nDeleting this file makes demo.py refuse to touch the folder.\n")
    (folder / "processed_audio").mkdir(exist_ok=True)
    db = folder / "lab_notebook.db"
    if db.exists():
        db.unlink()
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE lab_notes (id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
          category TEXT DEFAULT 'General', content TEXT NOT NULL, raw_transcript TEXT, recorded_at TEXT,
          audio_file TEXT, needs_lit_search INTEGER DEFAULT 0, lit_query TEXT, manual_note TEXT,
          deleted_at TIMESTAMP, redo_request TEXT, redo_requested_at TEXT);
        CREATE TABLE entry_history (history_id INTEGER PRIMARY KEY AUTOINCREMENT, parent_id INTEGER,
          old_transcript TEXT, archived_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE entry_attachments (attach_id INTEGER PRIMARY KEY AUTOINCREMENT, parent_id INTEGER,
          filename TEXT, uploaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE note_literature (lit_id INTEGER PRIMARY KEY AUTOINCREMENT, parent_id INTEGER NOT NULL UNIQUE,
          category TEXT, query TEXT, response TEXT, agent TEXT, status TEXT, attempts INTEGER DEFAULT 0,
          ran_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE extraction_history (archive_id INTEGER PRIMARY KEY AUTOINCREMENT, anchor_id INTEGER,
          redo_request TEXT, note_id INTEGER, category TEXT, content TEXT, lit_query TEXT, lit_response TEXT,
          lit_agent TEXT, lit_ran_at TEXT, raw_transcript TEXT, archived_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE processing_jobs (job_id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, stage TEXT,
          received_at TEXT, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, detail TEXT);
    """)
    rnd = random.Random(seed)
    now = datetime.now().astimezone()
    first_ids = []
    with conn:
        for days, hh, mm, transcript, notes, tags in SCRIPT:
            when = (now - timedelta(days=days)).replace(hour=hh, minute=mm, second=rnd.randrange(60), microsecond=0)
            audio = None            # no audio: a Play button with nothing behind it
                                        # is worse in a demo than no button
            ids = []
            for k, (cat, content, query) in enumerate(notes):
                cur = conn.execute(
                    "INSERT INTO lab_notes (timestamp, category, content, raw_transcript, recorded_at, "
                    "audio_file, needs_lit_search, lit_query, manual_note) VALUES (?,?,?,?,?,?,?,?,?)",
                    (when.astimezone().strftime("%Y-%m-%d %H:%M:%S"), cat, content, transcript,
                     when.isoformat(timespec="seconds"), audio, 1 if query else 0, query,
                     tags if k == 0 else None))
                ids.append(cur.lastrowid)
            first_ids.append(ids[0])
            # a couple of recordings carry a literature briefing, as the real one does
            if any(q for _, _, q in notes) and days in (0, 20):
                conn.execute("INSERT INTO note_literature (parent_id, category, query, response, agent, status, attempts) "
                             "VALUES (?,?,?,?,?,?,1)",
                             (ids[0], notes[0][0], next(q for _, _, q in notes if q), LIT_RESPONSE,
                              "demo-agent", "ok"))
        # one recording has been edited and redone, so Versions has something in it
        anchor = first_ids[2]
        conn.execute("INSERT INTO entry_history (parent_id, old_transcript) VALUES (?, ?)",
                     (anchor, "The elution came off much cleaner when I washed with twenty mill of "
                              "imidazole first instead of going straight to the high concentration."))
        conn.execute("INSERT INTO extraction_history (anchor_id, redo_request, note_id, category, content, "
                     "lit_query, raw_transcript) VALUES (?,?,?,?,?,?,?)",
                     (anchor, "demo-redo", anchor, "Protocol",
                      "Wash with 20 mill of imidazole before eluting.", "imidazole wash",
                      "The elution came off much cleaner when I washed with twenty mill of imidazole first."))
    entries = conn.execute("SELECT COUNT(*) FROM lab_notes").fetchone()[0]
    conn.close()
    embed_quietly(db)
    return db, entries, len(SCRIPT)


def embed_quietly(db) -> int:
    """Embed the demo entries with the local model, so Ask and Related work here
    the same way they do in the real notebook. Returns how many were embedded.

    Never fatal: with no model running there is nothing to embed, and the demo
    still reads as a notebook -- Ask is the only part that goes quiet."""
    try:
        from lit_worker import load_env_file       # OLLAMA_EMBED_MODEL etc.
        load_env_file()
        import memory
        conn = sqlite3.connect(db)
        try:
            memory.init_schema(conn)
            return memory.embed_pending(conn)
        finally:
            conn.close()
    except Exception:
        return 0


def simulate(folder: Path, pace=1.0):
    """Walk one invented recording through the stages, then save real extracted notes."""
    guard(folder, must_exist=True)
    db = folder / "lab_notebook.db"
    if not db.exists():
        sys.exit("no demo notebook yet -- run: python demo.py --build")
    sys.path.insert(0, str(HERE))
    import jobs
    job = jobs.start(db, f"{int(time.time())}_recording.m4a")
    try:
        time.sleep(1.2 * pace)
        jobs.set_stage(db, job, "transcribing")
        time.sleep(2.6 * pace)                       # about what Parakeet takes on a short clip
        jobs.set_stage(db, job, "extracting")
        entries = SIM_FALLBACK
        try:                                          # the real local model, if it's up
            from lit_worker import load_env_file       # OLLAMA_MODEL etc., as Ask reads them
            load_env_file()
            from extract import llm_extract_notes
            got = llm_extract_notes(SIM_TRANSCRIPT)
            # When Ollama isn't reachable, extraction hands back one General entry
            # holding the whole transcript. That's the right thing for a real note and
            # the wrong thing to show someone, so the written-out version stands in.
            fell_back = (len(got) == 1 and got[0].get("category") == "General"
                         and got[0].get("content", "").strip() == SIM_TRANSCRIPT.strip())
            if got and not fell_back:
                entries = got
            elif fell_back:
                time.sleep(1.5 * pace)                # keep the card on screen a beat
        except Exception:
            time.sleep(2.0 * pace)
        jobs.set_stage(db, job, "saving")
        time.sleep(0.8 * pace)
        now = datetime.now().astimezone()
        conn = sqlite3.connect(db)
        lit_id = None
        with conn:
            for note in entries:
                cur = conn.execute("INSERT INTO lab_notes (timestamp, category, content, raw_transcript, "
                             "recorded_at, audio_file, needs_lit_search, lit_query) VALUES (?,?,?,?,?,?,?,?)",
                             (now.strftime("%Y-%m-%d %H:%M:%S"), note.get("category", "General"),
                              note["content"], SIM_TRANSCRIPT, now.isoformat(timespec="seconds"),
                              None,
                              1 if note.get("needs_lit_search") else 0, note.get("lit_query")))
                if lit_id is None and note.get("needs_lit_search") and note.get("lit_query"):
                    lit_id = (cur.lastrowid, note.get("category", "General"), note["lit_query"])
            if lit_id:                                # the notebook shows "Searching..." on it
                conn.execute("INSERT INTO note_literature (parent_id, category, query, agent, status, "
                             "attempts, ran_at) VALUES (?, ?, ?, 'demo', 'searching', 0, CURRENT_TIMESTAMP)",
                             lit_id)
            jobs.finish_in(conn, job)
        embed_quietly(db)                             # so Ask and Related see it too
        if lit_id:                                    # a pretend search, then its briefing
            time.sleep(8.0 * pace)
            with conn:
                conn.execute("UPDATE note_literature SET status = 'ok', response = ?, attempts = 1, "
                             "ran_at = CURRENT_TIMESTAMP WHERE parent_id = ?", (SIM_BRIEFING, lit_id[0]))
        conn.close()
        return len(entries)
    except Exception:
        jobs.fail(db, job, "the demo recording didn't make it through")
        raise


def main():
    ap = argparse.ArgumentParser(description="A notebook of invented entries, for demos.")
    ap.add_argument("--build", action="store_true", help="make or refresh the demo notebook")
    ap.add_argument("--run", action="store_true", help="build if needed, then open it")
    ap.add_argument("--simulate", action="store_true", help="push one recording through, live")
    ap.add_argument("--where", action="store_true", help="print the demo folder and port")
    ap.add_argument("--check", action="store_true",
                    help="say whether a demo recording could run here, and exit")
    ap.add_argument("--dir", default=str(DEFAULT_DIR))
    ap.add_argument("--port", default=DEFAULT_PORT)
    ap.add_argument("--host", default=os.getenv("NOTEINATOR_DEMO_HOST", "127.0.0.1"))
    ap.add_argument("--pace", type=float, default=1.0, help="speed of the simulated stages")
    args = ap.parse_args()
    folder = Path(args.dir).expanduser()

    if args.where:
        print(f"demo folder: {folder}" + ("" if is_demo_folder(folder) else "  (not built yet)"))
        print(f"port: {args.port}\nyour real notebook: {real_data_dir()}")
        return 0
    if args.check:
        guard(folder, must_exist=True)                 # exits with the reason if not
        if not (folder / "lab_notebook.db").exists():
            sys.exit("no demo notebook yet -- run: python demo.py --build")
        print("ready")
        return 0
    if args.simulate:
        print(f"saved {simulate(folder, args.pace)} entr(ies) to the demo notebook")
        return 0
    if args.build or (args.run and not (folder / "lab_notebook.db").exists()):
        db, entries, recordings = build(folder)
        print(f"demo notebook built: {entries} entries from {recordings} recordings -> {db}")
        if not args.run:
            return 0
    if args.run:
        env = {**os.environ, "NOTES_DIR": str(folder.resolve()), "NOTEINATOR_DEMO": "1",
               "NOTEINATOR_UI_HOST": args.host, "NOTEINATOR_UI_PORT": str(args.port)}
        print(f"demo notebook on http://{args.host}:{args.port}   (Ctrl+C to stop)")
        print("Your own notebook is untouched.")
        return subprocess.call(["Rscript", "app.R"], cwd=str(HERE), env=env)
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
