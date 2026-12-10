"""Tests that speech models load from the local cache without contacting Hugging Face.

NeMo and faster-whisper aren't needed: small stand-ins record which loader was
called and with what. The cache is a temporary folder laid out the way Hugging
Face lays it out. Standard library only.

    python3 tests/test_asr_local.py
"""
import sealed   # first: keeps this machine's real settings out (see sealed.py)
import importlib, os, sys, tempfile, types
from pathlib import Path
HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)

results = []
def check(name, ok): results.append(ok); print(("PASS " if ok else "FAIL ") + name)

CALLS = []

def install_fakes():
    """Stand-ins for nemo and faster_whisper that record how they were asked to load."""
    class ASRModel:
        @staticmethod
        def from_pretrained(model_name): CALLS.append(("from_pretrained", model_name)); return Model()
        @staticmethod
        def restore_from(path): CALLS.append(("restore_from", path)); return Model()
    class Model:
        def eval(self): return self
    asr_mod = types.SimpleNamespace(models=types.SimpleNamespace(ASRModel=ASRModel))
    sys.modules["nemo"] = types.ModuleType("nemo")
    sys.modules["nemo.collections"] = types.ModuleType("nemo.collections")
    sys.modules["nemo.collections.asr"] = asr_mod
    sys.modules["nemo.collections"].asr = asr_mod
    sys.modules["nemo"].collections = sys.modules["nemo.collections"]
    nemo_utils = types.ModuleType("nemo.utils")
    nemo_utils.logging = types.SimpleNamespace(setLevel=lambda *a: None)
    sys.modules["nemo.utils"] = nemo_utils
    fw = types.ModuleType("faster_whisper")
    class WhisperModel:
        def __init__(self, source, **kw): CALLS.append(("WhisperModel", source))
    fw.WhisperModel = WhisperModel
    sys.modules["faster_whisper"] = fw
    ct2 = types.ModuleType("ctranslate2"); ct2.get_cuda_device_count = lambda: 0
    sys.modules["ctranslate2"] = ct2

def fresh_asr(cache, **env):
    for k in ("HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE", "HF_HOME", "HF_HUB_DISABLE_TELEMETRY",
              "PARAKEET_MODEL", "WHISPER_MODEL_SIZE", "NOTEINATOR_ASR"):
        os.environ.pop(k, None)
    os.environ["HF_HUB_CACHE"] = str(cache)
    os.environ.update(env)
    sys.modules.pop("asr", None)
    import asr
    asr._cuda_available = lambda: False
    return asr

def put_in_cache(cache, repo_id, files, revision="abc123"):
    """Lay a model out exactly as Hugging Face does: refs/main -> snapshots/<rev>/files."""
    repo = Path(cache) / ("models--" + repo_id.replace("/", "--"))
    (repo / "refs").mkdir(parents=True, exist_ok=True)
    (repo / "refs" / "main").write_text(revision)
    snap = repo / "snapshots" / revision
    snap.mkdir(parents=True, exist_ok=True)
    for f in files:
        (snap / f).write_bytes(b"x")
    return snap

install_fakes()

# --- Parakeet --------------------------------------------------------------------------
cache = tempfile.mkdtemp()
asr = fresh_asr(cache)
check("telemetry is switched off on import", os.environ.get("HF_HUB_DISABLE_TELEMETRY") == "1")
CALLS.clear(); asr.ParakeetTranscriber()
check("a model that isn't downloaded yet is fetched by name, once",
      CALLS == [("from_pretrained", "nvidia/parakeet-tdt-0.6b-v2")])
check("and the check says so", "will download once" in asr.local_model_source("parakeet"))

snap = put_in_cache(cache, "nvidia/parakeet-tdt-0.6b-v2", ["parakeet-tdt-0.6b-v2.nemo"])
asr = fresh_asr(cache)
CALLS.clear(); asr.ParakeetTranscriber()
check("a downloaded model loads from its file, without asking Hugging Face",
      CALLS == [("restore_from", str(snap / "parakeet-tdt-0.6b-v2.nemo"))])
check("and the check says so", "local cache" in asr.local_model_source("parakeet"))

CALLS.clear(); asr.ParakeetTranscriber(); asr.ParakeetTranscriber()
check("every reload after an idle unload stays local",
      [c[0] for c in CALLS] == ["restore_from", "restore_from"])

asr = fresh_asr(cache, PARAKEET_MODEL="nvidia/parakeet-tdt-0.6b-v3")
CALLS.clear(); asr.ParakeetTranscriber()
check("switching to a model that isn't downloaded fetches that one",
      CALLS == [("from_pretrained", "nvidia/parakeet-tdt-0.6b-v3")])

half = Path(cache) / "models--nvidia--parakeet-ctc-1.1b"
(half / "snapshots" / "r1").mkdir(parents=True)
asr = fresh_asr(cache, PARAKEET_MODEL="nvidia/parakeet-ctc-1.1b")
CALLS.clear(); asr.ParakeetTranscriber()
check("an interrupted download (empty folder) is treated as not downloaded",
      CALLS[0][0] == "from_pretrained")

local_file = Path(tempfile.mkdtemp()) / "mine.nemo"; local_file.write_bytes(b"x")
asr = fresh_asr(cache, PARAKEET_MODEL=str(local_file))
CALLS.clear(); asr.ParakeetTranscriber()
check("a .nemo file path loads directly", CALLS == [("restore_from", str(local_file))])

# --- the cache location follows Hugging Face's own settings -----------------------------
home = tempfile.mkdtemp()
os.environ.pop("HF_HUB_CACHE", None)
os.environ["HF_HOME"] = home
sys.modules.pop("asr", None)
import asr as asr2
check("HF_HOME is honoured", asr2.hf_cache_root() == Path(home) / "hub")
os.environ.pop("HF_HOME")

# --- faster-whisper ------------------------------------------------------------------------
cache2 = tempfile.mkdtemp()
asr = fresh_asr(cache2, NOTEINATOR_ASR="faster-whisper", WHISPER_MODEL_SIZE="small.en")
CALLS.clear(); asr.FasterWhisperTranscriber()
check("whisper not downloaded: loaded by name", CALLS == [("WhisperModel", "small.en")])
snap = put_in_cache(cache2, "Systran/faster-whisper-small.en", ["model.bin", "config.json"])
asr = fresh_asr(cache2, NOTEINATOR_ASR="faster-whisper", WHISPER_MODEL_SIZE="small.en")
CALLS.clear(); asr.FasterWhisperTranscriber()
check("whisper downloaded: loaded from its folder", CALLS == [("WhisperModel", str(snap))])

# --- telemetry can still be switched back on, deliberately --------------------------------
asr = fresh_asr(cache, HF_HUB_DISABLE_TELEMETRY="0")
check("an explicit setting wins over the default", os.environ["HF_HUB_DISABLE_TELEMETRY"] == "0")

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
