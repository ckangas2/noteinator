#!/usr/bin/env python3
"""
memory.py - the notebook's memory: find notes by meaning, and answer questions
from them. Everything runs locally through Ollama.

Every live entry gets an embedding (a vector capturing its meaning) from a local
embedding model, stored in note_embeddings. Entries whose text changed -- after a
Redo, say -- are re-embedded. Search is cosine similarity over those vectors, done
here in plain Python, which is quick at notebook scale (thousands of entries).

lit_worker.py keeps the embeddings current; scribe starts it after every new
note. To fill them in for an existing notebook, or to look around:

    python memory.py --backfill            # embed every entry that needs it
    python memory.py --stats               # counts and similarity spread, no note text
    python ask.py "what have I decided about the wash buffer?"

Settings (environment, or ~/noteinator.env when run from the worker):
    OLLAMA_URL            default http://127.0.0.1:11434/api/generate
    OLLAMA_EMBED_MODEL    default bge-m3
    OLLAMA_MODEL          answers questions (same model that extracts notes)

Standard library only.
"""
import argparse
import array
import hashlib
import json
import logging
import math
import os
import sqlite3
import sys
from urllib.parse import urlsplit, urlunsplit

from extract import _post_json as post_json

logger = logging.getLogger("lit")

BATCH = 32


# --- SETTINGS ----------------------------------------------------------------
def embed_model():
    return os.getenv("OLLAMA_EMBED_MODEL", "bge-m3")


def ollama_endpoint(path):
    """OLLAMA_URL points at /api/generate; derive other endpoints from its host."""
    url = urlsplit(os.getenv("OLLAMA_URL", "http://127.0.0.1:11434/api/generate"))
    return urlunsplit((url.scheme, url.netloc, path, "", ""))


# --- STORAGE -----------------------------------------------------------------
def init_schema(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS note_embeddings (
            note_id     INTEGER PRIMARY KEY,   -- lab_notes.id
            model       TEXT,                  -- which model made it
            text_hash   TEXT,                  -- of the text embedded, to spot edits
            vector      BLOB,                  -- float32, unit length
            embedded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")
    conn.commit()


def entry_text(category, content):
    """What gets embedded for an entry."""
    return f"{category or 'General'}: {(content or '').strip()}"


def text_hash(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def pack(vec):
    """Normalise to unit length (so cosine similarity is a dot product) and pack."""
    n = math.sqrt(sum(x * x for x in vec)) or 1.0
    return array.array("f", (x / n for x in vec)).tobytes()


def unpack(blob):
    return array.array("f", blob)


# --- EMBEDDING ---------------------------------------------------------------
def embed(texts):
    """Embed a list of texts with the local model. Raises on any failure."""
    status, body = post_json(ollama_endpoint("/api/embed"),
                             {"model": embed_model(), "input": texts},
                             int(os.getenv("OLLAMA_TIMEOUT", "180")))
    if not 200 <= status < 300:
        raise RuntimeError(f"Ollama embed returned HTTP {status}: {body[:200]}")
    vectors = json.loads(body).get("embeddings") or []
    if len(vectors) != len(texts):
        raise RuntimeError(f"asked for {len(texts)} embeddings, got {len(vectors)}")
    return vectors


def stale_entries(conn):
    """Live entries with no embedding, or one made from other text or another model."""
    have = {r[0]: (r[1], r[2]) for r in conn.execute(
        "SELECT note_id, model, text_hash FROM note_embeddings")}
    out = []
    for note_id, category, content in conn.execute(
            "SELECT id, category, content FROM lab_notes WHERE deleted_at IS NULL ORDER BY id"):
        text = entry_text(category, content)
        if have.get(note_id) != (embed_model(), text_hash(text)):
            out.append((note_id, text))
    return out


def embed_pending(conn, limit=None):
    """Embed whatever is missing or out of date. Returns how many were embedded."""
    todo = stale_entries(conn)[:limit] if limit else stale_entries(conn)
    for i in range(0, len(todo), BATCH):
        batch = todo[i:i + BATCH]
        vectors = embed([t for _, t in batch])
        with conn:
            conn.executemany("""
                INSERT INTO note_embeddings (note_id, model, text_hash, vector, embedded_at)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(note_id) DO UPDATE SET model = excluded.model,
                    text_hash = excluded.text_hash, vector = excluded.vector,
                    embedded_at = CURRENT_TIMESTAMP""",
                [(nid, embed_model(), text_hash(t), pack(v)) for (nid, t), v in zip(batch, vectors)])
    return len(todo)


# --- SEARCH ------------------------------------------------------------------
def load_vectors(conn):
    """{note_id: vector} for live entries embedded with the current model."""
    return {nid: unpack(blob) for nid, blob in conn.execute("""
        SELECT e.note_id, e.vector FROM note_embeddings e
        JOIN lab_notes l ON l.id = e.note_id
        WHERE l.deleted_at IS NULL AND e.model = ?""", (embed_model(),))}


def nearest(vectors, query, k=8, exclude=()):
    """The k entries most similar to `query` (a unit vector), as (score, note_id)."""
    exclude = set(exclude)
    scored = [(sum(a * b for a, b in zip(query, vec)), nid)
              for nid, vec in vectors.items() if nid not in exclude]
    scored.sort(reverse=True)
    return scored[:k]


def same_recording(conn, note_id):
    """Ids of every entry that came from the same recording as note_id."""
    row = conn.execute("SELECT timestamp, audio_file, raw_transcript FROM lab_notes WHERE id = ?",
                       (note_id,)).fetchone()
    if not row:
        return {note_id}
    return {r[0] for r in conn.execute(
        "SELECT id FROM lab_notes WHERE timestamp IS ? AND audio_file IS ? AND raw_transcript IS ?", row)}


def related(conn, note_id, k=5, vectors=None):
    """Entries most like this one, leaving out its own recording's other entries."""
    vectors = vectors if vectors is not None else load_vectors(conn)
    if note_id not in vectors:
        return []
    return nearest(vectors, vectors[note_id], k, exclude=same_recording(conn, note_id))


# --- ASK ---------------------------------------------------------------------
ASK_PROMPT = """You are helping a researcher think with their own lab notebook. Below are
the entries most relevant to their question, each tagged with its id and date.

Answer the question using ONLY these entries. Cite every claim with the entry id
in square brackets, like [#912]. Notice when ideas recur or develop across dates,
and point that out. If the entries don't answer the question, say so plainly --
don't fill gaps from general knowledge.

ENTRIES:
{entries}

QUESTION: {question}
"""


def ask(conn, question, k=8):
    """Answer a question from the notebook. Returns (answer, sources) where
    sources are (score, id, date, category, content), best first."""
    vectors = load_vectors(conn)
    if not vectors:
        return "The notebook has no embeddings yet -- run: python memory.py --backfill", []
    q = unpack(pack(embed([question])[0]))
    hits = nearest(vectors, q, k)
    rows = {r[0]: r[1:] for r in conn.execute(
        f"SELECT id, COALESCE(recorded_at, timestamp), category, content FROM lab_notes "
        f"WHERE id IN ({','.join('?' * len(hits))})", [nid for _, nid in hits])}
    sources = [(score, nid, *rows[nid]) for score, nid in hits if nid in rows]
    entries = "\n".join(f"[#{nid}] {str(date)[:10]} {cat}: {content}"
                        for _, nid, date, cat, content in sources)
    model = os.getenv("OLLAMA_MODEL", "")
    if not model:
        raise ValueError("OLLAMA_MODEL is not set")
    status, body = post_json(ollama_endpoint("/api/generate"), {
        "model": model, "prompt": ASK_PROMPT.format(entries=entries, question=question),
        "stream": False, "think": False, "options": {"temperature": 0.2}},
        int(os.getenv("OLLAMA_TIMEOUT", "180")))
    if status == 400 and "think" in body.lower():      # model without a thinking mode
        status, body = post_json(ollama_endpoint("/api/generate"), {
            "model": model, "prompt": ASK_PROMPT.format(entries=entries, question=question),
            "stream": False, "options": {"temperature": 0.2}}, int(os.getenv("OLLAMA_TIMEOUT", "180")))
    if not 200 <= status < 300:
        raise RuntimeError(f"Ollama returned HTTP {status}: {body[:200]}")
    return json.loads(body).get("response", "").strip(), sources


# --- CLI ---------------------------------------------------------------------
def stats(conn, sample=200):
    """Counts, and how similar each entry's closest neighbour is -- numbers only,
    for judging what score means 'related' in this notebook. Uses an even sample
    of entries, since comparing every pair in plain Python would take minutes."""
    live = conn.execute("SELECT COUNT(*) FROM lab_notes WHERE deleted_at IS NULL").fetchone()[0]
    vectors = load_vectors(conn)
    print(f"entries: {live}   embedded with {embed_model()}: {len(vectors)}   "
          f"waiting: {len(stale_entries(conn))}")
    if len(vectors) < 2:
        return
    ids = sorted(vectors)
    ids = ids[::max(1, len(ids) // sample)][:sample]
    tops = sorted(hit[0][0] for hit in (related(conn, nid, k=1, vectors=vectors) for nid in ids) if hit)
    if not tops:
        return
    pct = lambda p: tops[min(len(tops) - 1, int(p / 100 * len(tops)))]
    print(f"closest-neighbour similarity, other recordings only ({len(tops)} entries sampled):")
    print("  " + "   ".join(f"p{p}={pct(p):.2f}" for p in (10, 25, 50, 75, 90)))


def main():
    from lit_worker import load_env_file, resolve_db   # settings, as the worker sees them
    load_env_file()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db")
    ap.add_argument("--backfill", action="store_true", help="embed every entry that needs it")
    ap.add_argument("--stats", action="store_true", help="counts and similarity spread, no note text")
    args = ap.parse_args()
    conn = sqlite3.connect(resolve_db(args.db))
    init_schema(conn)
    if args.backfill:
        print(f"embedded {embed_pending(conn)} entr(ies) with {embed_model()}")
    if args.stats or not args.backfill:
        stats(conn)


if __name__ == "__main__":
    main()
