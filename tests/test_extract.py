"""Tests for extract.py against a fake Ollama. Standard library only.

    python3 tests/test_extract.py
"""
import sealed   # first: keeps this machine's real settings out (see sealed.py)
import os, sys
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE); sys.path.insert(0, os.path.dirname(HERE))
import fakes
srv = fakes.start()
os.environ.update(OLLAMA_URL=f"http://127.0.0.1:{srv.server_port}/api/generate",
                  OLLAMA_MODEL="test-model", OLLAMA_TIMEOUT="5")
import logging; logging.disable(logging.CRITICAL)
from extract import extract_entries, llm_extract_notes, normalize_category

results = []
def check(name, ok): results.append(ok); print(("PASS " if ok else "FAIL ") + name)
def setup(mode="", status=200, entries=None):
    fakes.STATE.update(ollama_mode=mode, ollama_status=status, entries=entries if entries is not None else [
        {"category": "Idea", "content": "wash buffer evaporates overnight", "needs_lit_search": True, "lit_query": "buffer evaporation"},
        {"category": "To-Do", "content": "Order pipette tips", "needs_lit_search": False, "lit_query": "dropped"},
        {"category": "banana", "content": "Odd one", "needs_lit_search": True, "lit_query": "  "},
        {"category": "Observation", "content": "   "}])
    fakes.OLLAMA_CALLS.clear()

setup(); e = extract_entries("text")
check("entries parsed; blank content dropped", [x["content"] for x in e] == ["wash buffer evaporates overnight", "Order pipette tips", "Odd one"])
check("categories normalised, unknown -> General", [x["category"] for x in e] == ["Idea", "ToDo", "General"])
check("query kept only when a search is wanted and non-blank",
      [x["lit_query"] for x in e] == ["buffer evaporation", None, None])
check("prompt carries the transcript and asks for JSON without thinking",
      "USER INPUT: text" in fakes.OLLAMA_CALLS[0]["prompt"] and fakes.OLLAMA_CALLS[0]["think"] is False)
setup("no_think"); e = extract_entries("text")
check("model without thinking mode: retried without it", len(fakes.OLLAMA_CALLS) == 2 and "think" not in fakes.OLLAMA_CALLS[1] and len(e) == 3)
setup("fenced"); check("think block and code fence stripped", len(extract_entries("text")) == 3)
setup(status=500)
try: extract_entries("text"); check("HTTP error raises", False)
except RuntimeError: check("HTTP error raises", True)
check("...and llm_extract_notes falls back to one General entry",
      llm_extract_notes("the transcript") == [{"category": "General", "content": "the transcript"}])
setup(entries=[])
try: extract_entries("text"); check("no usable entries raises", False)
except ValueError: check("no usable entries raises", True)
check("category spellings", [normalize_category(c) for c in ("todo", "TO DO", "protocol", None)] == ["ToDo", "ToDo", "Protocol", "General"])

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
