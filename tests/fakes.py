"""Fake Ollama (/api/generate) and a fake OpenClaw gateway (/v1/chat/completions),
so the tests run without either. Standard library only."""
import hashlib, json, math, re, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STATE = {"entries": [], "ollama_status": 200, "ollama_mode": "", "gateway_delay": 0, "gateway_fail_for": ""}
OLLAMA_CALLS, GATEWAY_CALLS, EMBED_CALLS = [], [], []
GENERATE_ANSWER = {"text": ""}   # if set, /api/generate returns this instead of entries


def fake_embedding(text, dims=64):
    """Deterministic bag-of-words vector: texts sharing words point the same way,
    which is all the tests need from a real embedding model."""
    v = [0.0] * dims
    for w in re.findall(r"[a-z0-9]+", text.lower()):
        v[int(hashlib.md5(w.encode()).hexdigest(), 16) % dims] += 1.0
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n * 3.0 for x in v]          # deliberately not unit length

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, code, obj):
        b = json.dumps(obj).encode(); self.send_response(code)
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path.endswith("/api/embed"):
            EMBED_CALLS.append(body)
            if STATE["ollama_status"] != 200:
                return self._send(STATE["ollama_status"], {"error": "boom"})
            texts = body["input"] if isinstance(body["input"], list) else [body["input"]]
            return self._send(200, {"model": body["model"], "embeddings": [fake_embedding(t) for t in texts]})
        if self.path.endswith("/api/generate") and GENERATE_ANSWER["text"]:
            OLLAMA_CALLS.append(body)
            return self._send(200, {"response": GENERATE_ANSWER["text"]})
        if self.path.endswith("/api/generate"):
            OLLAMA_CALLS.append(body)
            if STATE["ollama_status"] != 200:
                return self._send(STATE["ollama_status"], {"error": "boom"})
            if STATE["ollama_mode"] == "no_think" and "think" in body:
                return self._send(400, {"error": "model does not support think"})
            text = json.dumps({"entries": STATE["entries"]})
            if STATE["ollama_mode"] == "fenced":
                text = "<think>hmm</think>\n```json\n" + text + "\n```"
            return self._send(200, {"response": text})
        GATEWAY_CALLS.append({"auth": self.headers.get("Authorization"), **body})
        time.sleep(STATE["gateway_delay"])
        prompt = body["messages"][0]["content"]
        if STATE["gateway_fail_for"] and STATE["gateway_fail_for"] in prompt:
            return self._send(500, {"error": "agent fell over"})
        return self._send(200, {"choices": [{"message": {"content": "**Known already?** [paper](https://x.org)"},
                                             "finish_reason": "stop"}], "usage": {"total_tokens": 9}})

def start():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv
