import os
import shlex
import subprocess
import sys
import time
import queue
import sqlite3
import logging
import threading
from datetime import datetime
from pathlib import Path

from asr import load_transcriber
from extract import llm_extract_notes
import jobs
from uploader import start_upload_server
from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler

# --- LOGGING SETUP ---
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[logging.StreamHandler()]
)
logger = logging.getLogger("Noteinator")

# --- CONFIG ---
BASE_DIR = Path(os.getenv("NOTEINATOR_BASE_DIR", os.getcwd()))
WATCH_FOLDER = BASE_DIR / "incoming_audio"
ARCHIVE_FOLDER = BASE_DIR / "processed_audio"
FAILED_FOLDER = BASE_DIR / "failed_audio"
DB_FILE = BASE_DIR / "lab_notebook.db"

# ASR backend is chosen in asr.py via NOTEINATOR_ASR (parakeet | canary | faster-whisper)

# Direct upload from phone (leave token unset to disable the upload server)
UPLOAD_TOKEN = os.getenv("NOTEINATOR_UPLOAD_TOKEN", "")
UPLOAD_HOST = os.getenv("NOTEINATOR_UPLOAD_HOST", "0.0.0.0")  # ideally your Tailscale IP
UPLOAD_PORT = int(os.getenv("NOTEINATOR_UPLOAD_PORT", "8765"))
MAX_UPLOAD_MB = int(os.getenv("NOTEINATOR_MAX_UPLOAD_MB", "200"))

OLLAMA_URL = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434/api/generate")
MODEL_NAME = os.getenv("OLLAMA_MODEL", "")  # must match `ollama list` exactly

AUDIO_EXTS = {'.m4a', '.wav', '.mp3'}

STABLE_SECONDS = 2      # file size must be unchanged this long before processing
STABLE_TIMEOUT = 120    # give up waiting on a file that never stops growing


# --- DB INIT (creates or migrates) ---
def init_db():
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS lab_notes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                    category TEXT DEFAULT 'General',
                    content TEXT NOT NULL,
                    raw_transcript TEXT
                 )''')
    # v11 additions: safe to run on an existing v10 database
    existing = {row[1] for row in c.execute("PRAGMA table_info(lab_notes)")}
    if "recorded_at" not in existing:
        c.execute("ALTER TABLE lab_notes ADD COLUMN recorded_at TEXT")
        logger.info("[DB] Added column recorded_at")
    if "audio_file" not in existing:
        c.execute("ALTER TABLE lab_notes ADD COLUMN audio_file TEXT")
        logger.info("[DB] Added column audio_file")
    # v13: the extraction pass also proposes a literature query. Nothing searches
    # yet -- these columns exist so the queries can be reviewed before wiring an
    # agent to them.
    if "needs_lit_search" not in existing:
        c.execute("ALTER TABLE lab_notes ADD COLUMN needs_lit_search INTEGER DEFAULT 0")
        logger.info("[DB] Added column needs_lit_search")
    if "lit_query" not in existing:
        c.execute("ALTER TABLE lab_notes ADD COLUMN lit_query TEXT")
        logger.info("[DB] Added column lit_query")
    conn.commit()
    conn.close()


# --- THE BRAIN (LLM Extraction) ---
# llm_extract_notes lives in extract.py, shared with lit_worker.py's Redo.


def trigger_lit_worker():
    """Kick off the background worker: it embeds new notes for memory.py, and
    runs the literature pass for any that were flagged.

    Fire and forget, deliberately: filing a note is the job that matters and it
    must never fail or stall because a literature search did. The worker takes
    its own lock, so overlapping triggers are harmless.
    """
    if os.getenv("NOTEINATOR_LIT_TRIGGER", "1") == "0":
        return
    here = os.path.dirname(os.path.abspath(__file__))
    script = os.path.join(here, "lit_worker.py")
    if not os.path.exists(script):
        return
    # A login shell, so the worker sees the same environment you get in a
    # terminal. openclaw talks to an already-running Gateway, and with the thin
    # environment systemd hands a service it may not find one and start another.
    log_path = os.path.join(os.getenv("NOTEINATOR_BASE_DIR", here), "lit_worker.log")
    cmd = f"python3 {shlex.quote(script)} --limit 3"
    try:
        logfile = open(log_path, "a")
        subprocess.Popen(
            ["/bin/bash", "-lc", cmd],
            cwd=here, stdout=logfile, stderr=logfile,
            start_new_session=True)      # outlives this handler
        logger.info(f"[Lit] literature pass triggered (log: {log_path})")
    except Exception as e:
        logger.warning(f"[Lit] could not trigger the literature worker: {e}")


# --- THE WRITER ---
def save_notes(entries, raw_text, recorded_at, audio_file, job_id=None) -> bool:
    try:
        conn = sqlite3.connect(DB_FILE)
        with conn:  # single transaction: all entries or none, and the job card goes with them
            for note in entries:
                conn.execute(
                    "INSERT INTO lab_notes (category, content, raw_transcript, recorded_at, "
                    "audio_file, needs_lit_search, lit_query) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (note["category"], note["content"], raw_text, recorded_at, audio_file,
                     1 if note.get("needs_lit_search") else 0, note.get("lit_query")))
                logger.info(f"[Saved] [{note['category']}] {note['content'][:40]}...")
            jobs.finish_in(conn, job_id)
        conn.close()
        trigger_lit_worker()     # memory for every note, literature for flagged ones
        return True
    except Exception as e:
        logger.error(f"[DB Error] {e}")
        return False


# --- FILE HELPERS ---
def is_candidate(path: Path) -> bool:
    name = path.name
    if name.startswith('.') or name.startswith('~syncthing~') or name.endswith('.tmp'):
        return False  # Syncthing / editor temp files
    return path.suffix.lower() in AUDIO_EXTS


def wait_until_stable(path: Path) -> bool:
    """Wait until the file stops growing (sync finished)."""
    deadline = time.time() + STABLE_TIMEOUT
    last_size, stable_since = -1, time.time()
    while time.time() < deadline:
        if not path.exists():
            return False
        size = path.stat().st_size
        if size != last_size:
            last_size, stable_since = size, time.time()
        elif size > 0 and time.time() - stable_since >= STABLE_SECONDS:
            return True
        time.sleep(0.5)
    return False


def unique_dest(folder: Path, name: str) -> Path:
    dest = folder / f"{int(time.time())}_{name}"
    n = 1
    while dest.exists():
        dest = folder / f"{int(time.time())}_{n}_{name}"
        n += 1
    return dest


# --- THE WORKER (one file at a time, off the watchdog thread) ---
class Worker(threading.Thread):
    def __init__(self, transcriber):
        super().__init__(daemon=True)
        self.transcriber = transcriber
        self.q = queue.Queue()
        self.pending = set()
        self.jobs = {}               # path -> job id, for the notebook's processing cards
        self.lock = threading.Lock()

    def enqueue(self, path: Path):
        if not is_candidate(path):
            return
        key = str(path.resolve())
        with self.lock:
            if key in self.pending:
                return
            self.pending.add(key)
            self.jobs[key] = jobs.start(DB_FILE, path.name)
        self.q.put(path)

    def run(self):
        while True:
            path = self.q.get()
            key = str(path.resolve())
            with self.lock:
                job_id = self.jobs.get(key)
            try:
                self.process(path, job_id)
            except Exception as e:
                logger.error(f"[Processing Error] {path.name}: {e}")
                jobs.fail(DB_FILE, job_id, "something went wrong; see the scribe log")
            finally:
                with self.lock:
                    self.pending.discard(key)
                    self.jobs.pop(key, None)

    def process(self, path: Path, job_id=None):
        if not wait_until_stable(path):
            logger.warning(f"[Ear] {path.name} vanished or never finished syncing; skipping")
            jobs.fail(DB_FILE, job_id, "the file vanished or never finished arriving")
            return

        logger.info(f"[Ear] Processing: {path.name}")
        # Phone-side mtime is preserved by Syncthing, so this is ~when you recorded it
        recorded_at = datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat(timespec='seconds')

        jobs.set_stage(DB_FILE, job_id, "transcribing")
        try:
            text = self.transcriber.transcribe(path)
        except Exception as e:
            logger.error(f"[Processing Error] {path.name}: {e}")
            jobs.fail(DB_FILE, job_id, "couldn't transcribe it; the audio is in failed_audio")
            self.move(path, FAILED_FOLDER, "Failed")
            return

        if len(text) <= 5:
            logger.warning(f"[Scribe] Audio too short or silent: {path.name}")
            jobs.fail(DB_FILE, job_id, "too short or silent to transcribe")
            self.move(path, FAILED_FOLDER, "Failed")
            return

        logger.info(f"[Scribe] Heard: {text[:60]}...")
        jobs.set_stage(DB_FILE, job_id, "extracting")
        entries = llm_extract_notes(text)
        archive_path = unique_dest(ARCHIVE_FOLDER, path.name)

        jobs.set_stage(DB_FILE, job_id, "saving")
        if save_notes(entries, text, recorded_at, archive_path.name, job_id):
            self.move(path, archive_path.parent, "Archive", dest=archive_path)
        else:
            jobs.fail(DB_FILE, job_id, "couldn't save the notes; the audio is in failed_audio")
            self.move(path, FAILED_FOLDER, "Failed")

    @staticmethod
    def move(path: Path, folder: Path, label: str, dest: Path = None):
        dest = dest or unique_dest(folder, path.name)
        try:
            path.rename(dest)
            logger.info(f"[{label}] Moved to {dest.relative_to(BASE_DIR)}")
        except Exception as e:
            logger.error(f"[Move Error] {path.name}: {e}")


# --- THE WATCHER ---
class ScribeHandler(FileSystemEventHandler):
    def __init__(self, worker):
        self.worker = worker

    def on_created(self, event):
        if not event.is_directory:
            self.worker.enqueue(Path(event.src_path))

    def on_modified(self, event):
        if not event.is_directory:
            self.worker.enqueue(Path(event.src_path))

    def on_moved(self, event):
        # Syncthing writes a temp file then renames it to the real name
        if not event.is_directory:
            dest = Path(event.dest_path)
            if dest.parent.resolve() == WATCH_FOLDER.resolve():
                self.worker.enqueue(dest)


if __name__ == "__main__":
    for folder in (WATCH_FOLDER, ARCHIVE_FOLDER, FAILED_FOLDER):
        folder.mkdir(parents=True, exist_ok=True)
    init_db()
    jobs.clear_stale(DB_FILE)     # cards left over from a previous run

    logger.info("--- NOTEINATOR V12 ---")
    logger.info(f"Watching: {WATCH_FOLDER}")
    if not MODEL_NAME:
        logger.error("OLLAMA_MODEL is not set. Pick one from `ollama list` "
                     "(the exact name including the tag) and set it in noteinator.env.")
        raise SystemExit(1)
    logger.info(f"LLM: {MODEL_NAME} via {OLLAMA_URL}")

    worker = Worker(load_transcriber())
    worker.start()

    if UPLOAD_TOKEN:
        start_upload_server(UPLOAD_HOST, UPLOAD_PORT, UPLOAD_TOKEN, WATCH_FOLDER,
                            AUDIO_EXTS, MAX_UPLOAD_MB)
    else:
        logger.warning("[Upload] NOTEINATOR_UPLOAD_TOKEN not set; direct upload disabled")

    # Pick up anything that arrived while we were offline
    backlog = sorted(p for p in WATCH_FOLDER.iterdir() if p.is_file() and is_candidate(p))
    if backlog:
        logger.info(f"[Startup] Queuing {len(backlog)} file(s) already in the inbox")
    for p in backlog:
        worker.enqueue(p)

    observer = Observer()
    observer.schedule(ScribeHandler(worker), str(WATCH_FOLDER), recursive=False)
    observer.start()
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        logger.info("Shutting down Noteinator...")
        observer.stop()
        observer.join()
