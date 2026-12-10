"""
jobs.py -- recordings in progress, so the notebook can show them as they happen.

Scribe adds a row the moment a recording lands in the inbox and moves it through
its stages:

    receiving -> transcribing -> extracting -> saving

When the notes are saved, the row is deleted in the same transaction that inserts
them, so the notebook never shows the card and the finished entry at once, or
neither. A recording that fails keeps its row, marked failed with a short reason,
until it ages out, so you see it didn't make it rather than watching it vanish.

Every function here is best effort: if the table can't be written, it logs and
carries on. Showing progress must never cost a recording.
"""
import logging
import sqlite3
from datetime import datetime

logger = logging.getLogger("Noteinator")

STAGES = ("receiving", "transcribing", "extracting", "saving")
FAILED_KEEP_MINUTES = 15          # how long a failed card stays visible


def _connect(db):
    return sqlite3.connect(str(db), timeout=10)


def init_schema(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS processing_jobs (
            job_id      INTEGER PRIMARY KEY AUTOINCREMENT,
            source      TEXT,                          -- the file name as it arrived
            stage       TEXT,                          -- receiving|transcribing|extracting|saving|failed
            received_at TEXT,                          -- local time with offset, like recorded_at
            updated_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            detail      TEXT                           -- why it failed, in a few words
        )""")
    conn.commit()


def now_local():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def start(db, source):
    """A recording has arrived. Returns its job id, or None if it couldn't be noted."""
    try:
        conn = _connect(db)
        with conn:
            init_schema(conn)
            cur = conn.execute(
                "INSERT INTO processing_jobs (source, stage, received_at) VALUES (?, 'receiving', ?)",
                (source, now_local()))
        conn.close()
        return cur.lastrowid
    except Exception as e:
        logger.warning(f"[Jobs] couldn't note {source} as arriving: {e}")
        return None


def set_stage(db, job_id, stage):
    if job_id is None:
        return
    try:
        conn = _connect(db)
        with conn:
            conn.execute("UPDATE processing_jobs SET stage = ?, updated_at = CURRENT_TIMESTAMP "
                         "WHERE job_id = ?", (stage, job_id))
        conn.close()
    except Exception as e:
        logger.warning(f"[Jobs] couldn't update job {job_id}: {e}")


def fail(db, job_id, detail):
    if job_id is None:
        return
    try:
        conn = _connect(db)
        with conn:
            conn.execute("UPDATE processing_jobs SET stage = 'failed', detail = ?, "
                         "updated_at = CURRENT_TIMESTAMP WHERE job_id = ?", (detail[:120], job_id))
        conn.close()
    except Exception as e:
        logger.warning(f"[Jobs] couldn't mark job {job_id} failed: {e}")


def finish_in(conn, job_id):
    """Remove a finished job using the caller's connection, inside its transaction.
    A failure here is caught: in SQLite a failed statement doesn't abort the
    transaction around it, so the notes being saved alongside still commit."""
    if job_id is None:
        return
    try:
        conn.execute("DELETE FROM processing_jobs WHERE job_id = ?", (job_id,))
    except sqlite3.Error as e:
        logger.warning(f"[Jobs] couldn't clear job {job_id}: {e}")


def clear_stale(db):
    """At startup: anything mid-flight belongs to a run that's over (its files are
    re-queued and get fresh jobs), and old failures have been seen."""
    try:
        conn = _connect(db)
        with conn:
            init_schema(conn)
            conn.execute("DELETE FROM processing_jobs WHERE stage != 'failed'")
            conn.execute("DELETE FROM processing_jobs WHERE stage = 'failed' AND "
                         f"updated_at < datetime('now', '-{FAILED_KEEP_MINUTES} minutes')")
        conn.close()
    except Exception as e:
        logger.warning(f"[Jobs] couldn't tidy the job list: {e}")
