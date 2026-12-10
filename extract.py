"""Turn a transcript into structured notebook entries with a local LLM (Ollama).

Shared by scribe_v12.py (new recordings) and lit_worker.py (the notebook's Redo
button, which rebuilds a recording's entries after its transcript is corrected).
Standard library only, so lit_worker can import it under any python3 without
pulling in NeMo, torch or requests.

Settings are read from the environment on every call, so a caller can load an
env file first:
    OLLAMA_URL      default http://127.0.0.1:11434/api/generate
    OLLAMA_MODEL    required; must match `ollama list` exactly
    OLLAMA_TIMEOUT  seconds, default 180
"""
import json
import logging
import os
import re
import urllib.error
import urllib.request

logger = logging.getLogger("Noteinator")

CATEGORIES = ["Observation", "Data", "Idea", "Protocol", "ToDo", "Maintenance"]
_CATEGORY_LOOKUP = {re.sub(r'[^a-z]', '', c.lower()): c for c in CATEGORIES}


def normalize_category(raw) -> str:
    key = re.sub(r'[^a-z]', '', str(raw or '').lower())
    return _CATEGORY_LOOKUP.get(key, "General")


def extract_json_blob(text: str):
    """Pull a JSON object out of a model response that may be wrapped in
    reasoning text, <think> blocks, or markdown fences."""
    if not text or not text.strip():
        raise ValueError("model returned an empty response")
    cleaned = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL | re.IGNORECASE)
    cleaned = re.sub(r'^```(?:json)?|```$', '', cleaned.strip(), flags=re.MULTILINE).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass
    # Fall back to the outermost {...} or [...] in the text
    for opener, closer in (("{", "}"), ("[", "]")):
        start, end = cleaned.find(opener), cleaned.rfind(closer)
        if start != -1 and end > start:
            try:
                return json.loads(cleaned[start:end + 1])
            except json.JSONDecodeError:
                continue
    raise ValueError(f"no JSON found in model response: {cleaned[:200]!r}")


def _post_json(url, payload, timeout):
    """POST JSON, return (status_code, body_text). Never raises on HTTP errors."""
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def extract_entries(raw_text):
    """Ask the LLM for structured entries. Raises on any failure, so a caller
    that must not overwrite good data (the Redo button) can tell it failed."""
    url = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434/api/generate")
    model = os.getenv("OLLAMA_MODEL", "")
    timeout = int(os.getenv("OLLAMA_TIMEOUT", "180"))
    if not model:
        raise ValueError("OLLAMA_MODEL is not set")

    system_prompt = f"""
    You are a Lab Assistant. Analyze the user's speech and extract distinct entries.
    Only include information the user actually said; do not invent details.
    Respond with JSON only, no explanation or reasoning.
    Output a JSON object with a key "entries" containing a list of items.
    Each item must have:
    - "category": Choose ONE of {CATEGORIES}
    - "content": A clear, professional summary of the point.
    - "needs_lit_search": true ONLY if checking the published literature would
      genuinely help with this entry. Usually true for Idea (is this already
      known?) and Protocol (is there a validated version?), sometimes for
      Observation. ALWAYS false for Data, ToDo and Maintenance.
    - "lit_query": when needs_lit_search is true, a focused search query made of
      domain keywords -- what you would type into PubMed, not a sentence. Use
      null otherwise.
    """
    payload = {
        "model": model,
        "prompt": f"{system_prompt}\n\nUSER INPUT: {raw_text}",
        "stream": False,
        "format": "json",
        "think": False,          # Qwen3 / reasoning models: skip the thinking pass
        "options": {"temperature": 0.2},
    }
    status, body = _post_json(url, payload, timeout)
    if status == 400 and "think" in body.lower():
        payload.pop("think")     # older Ollama, or a model without a thinking mode
        status, body = _post_json(url, payload, timeout)
    if not 200 <= status < 300:
        raise RuntimeError(f"Ollama returned HTTP {status}: {body[:200]}")
    result = extract_json_blob(json.loads(body).get("response", ""))

    if isinstance(result, dict) and "entries" in result:
        items = result["entries"]
    elif isinstance(result, list):
        items = result
    else:
        items = [result] if result else []

    entries = []
    for item in items:
        if isinstance(item, dict) and str(item.get("content", "")).strip():
            wants_search = bool(item.get("needs_lit_search"))
            query = str(item.get("lit_query") or "").strip() or None
            entries.append({
                "category": normalize_category(item.get("category")),
                "content": str(item["content"]).strip(),
                "needs_lit_search": wants_search,
                "lit_query": query if wants_search else None,
            })
    if not entries:
        raise ValueError("LLM returned no usable entries")
    return entries


def llm_extract_notes(raw_text):
    """extract_entries, but never fails: on any error the whole transcript is
    filed as one General entry, so a new recording is never lost."""
    logger.info("[Brain] Extracting structured notes...")
    try:
        return extract_entries(raw_text)
    except Exception as e:
        logger.error(f"[Brain Error] {e} -- saving raw transcript as General")
        return [{"category": "General", "content": raw_text}]
