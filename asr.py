"""Speech-to-text backends for Noteinator.

Pick one with NOTEINATOR_ASR = faster-whisper | parakeet | canary
Each backend exposes .transcribe(path) -> str
"""
import os
import sys
import gc
import time
import logging
import subprocess
import tempfile
import threading
from pathlib import Path

logger = logging.getLogger("Noteinator")

WHISPER_MODEL_SIZE = os.getenv("WHISPER_MODEL_SIZE", "small.en")
WHISPER_VOCAB_PROMPT = os.getenv("WHISPER_VOCAB_PROMPT", "") or None
PARAKEET_MODEL = os.getenv("PARAKEET_MODEL", "nvidia/parakeet-tdt-0.6b-v2")  # v3 = multilingual

# Lab vocabulary. Whisper and Canary accept a text prompt to bias decoding toward
# these terms; Parakeet (RNN-T) has no prompt input and ignores this.
LAB_VOCAB = os.getenv("NOTEINATOR_VOCAB", "")
CANARY_MODEL = os.getenv("CANARY_MODEL", "nvidia/canary-qwen-2.5b")
CANARY_CHUNK_SECONDS = 40  # longest audio Canary-Qwen saw in training


# --- KEEP THE SPEECH MODEL LOCAL ---
# Loading a model by name can ask Hugging Face whether a newer copy exists. Older
# NeMo releases did that on every load, and the model reloads after every idle
# unload, so bigtop would check in with Hugging Face after most quiet spells.
# Once a model is on disk there is nothing to ask: the loaders below find it in the
# local cache and load it from the file. Only a model that isn't downloaded yet
# goes to Hugging Face, once. Hugging Face's usage telemetry is off either way.
# This runs before anything imports huggingface_hub, which reads it at import.
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")


def hf_cache_root() -> Path:
    """Where Hugging Face keeps downloads, following its own settings."""
    for var in ("HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE"):
        if os.getenv(var):
            return Path(os.getenv(var)).expanduser()
    home = os.getenv("HF_HOME") or os.path.join(
        os.getenv("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache"), "huggingface")
    return Path(home).expanduser() / "hub"


def cached_snapshot(repo_id: str):
    """The local folder holding a downloaded model, or None if it isn't here."""
    if not repo_id or "/" not in repo_id:
        return None
    repo = hf_cache_root() / ("models--" + repo_id.replace("/", "--"))
    ref = repo / "refs" / "main"
    candidates = []
    if ref.is_file():
        candidates.append(repo / "snapshots" / ref.read_text().strip())
    snaps = repo / "snapshots"
    if snaps.is_dir():
        candidates += sorted(snaps.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)
    for snap in candidates:
        if snap.is_dir() and any(snap.iterdir()):
            return snap
    return None


def whisper_repo(size: str) -> str:
    """faster-whisper's own name for a model size, e.g. small.en -> Systran/faster-whisper-small.en."""
    return size if "/" in size else f"Systran/faster-whisper-{size}"


def local_model_source(backend: str = None) -> str:
    """Where the configured model would load from, in a sentence. For checks."""
    backend = (backend or os.getenv("NOTEINATOR_ASR", "parakeet")).lower()
    if backend == "parakeet":
        if PARAKEET_MODEL.endswith(".nemo") and Path(PARAKEET_MODEL).is_file():
            return f"parakeet: local file {PARAKEET_MODEL}"
        snap = cached_snapshot(PARAKEET_MODEL)
        nemo = snap / (PARAKEET_MODEL.split("/")[-1] + ".nemo") if snap else None
        return (f"parakeet: local cache ({nemo.name}), no network" if nemo and nemo.is_file()
                else f"parakeet: {PARAKEET_MODEL} not in the local cache -- will download once")
    if backend in ("faster-whisper", "whisper"):
        if Path(WHISPER_MODEL_SIZE).is_dir():
            return f"faster-whisper: local folder {WHISPER_MODEL_SIZE}"
        snap = cached_snapshot(whisper_repo(WHISPER_MODEL_SIZE))
        return (f"faster-whisper: local cache ({snap.parent.parent.name}), no network"
                if snap and (snap / "model.bin").is_file()
                else f"faster-whisper: {WHISPER_MODEL_SIZE} not in the local cache -- will download once")
    if backend == "canary":
        snap = cached_snapshot(CANARY_MODEL)
        return (f"canary: local cache, no network" if snap
                else f"canary: {CANARY_MODEL} not in the local cache -- will download once")
    return f"{backend}: unknown backend"

# NeMo and its deps are extremely chatty at INFO/WARNING. Keep our own logs readable.
# Set NOTEINATOR_VERBOSE=1 to see all of it again when debugging.
if os.getenv("NOTEINATOR_VERBOSE", "") != "1":
    os.environ.setdefault("NEMO_TESTING", "0")
    for noisy in ("nemo_logger", "nemo", "lhotse", "huggingface_hub", "httpx",
                  "filelock", "torch", "pytorch_lightning", "numba"):
        logging.getLogger(noisy).setLevel(logging.ERROR)
    try:  # NeMo keeps its own logger outside the stdlib hierarchy
        from nemo.utils import logging as nemo_logging
        nemo_logging.setLevel(logging.ERROR)
    except Exception:
        pass



def to_wav16k(src: Path, workdir: Path, chunk_seconds: int = None) -> list:
    """Convert any audio to 16 kHz mono wav (what NeMo models expect).
    If chunk_seconds is set, split into consecutive chunks. Returns list of wav paths."""
    if chunk_seconds:
        pattern = workdir / "chunk_%04d.wav"
        cmd = ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", str(src),
               "-ar", "16000", "-ac", "1", "-f", "segment",
               "-segment_time", str(chunk_seconds), str(pattern)]
    else:
        out = workdir / "audio.wav"
        cmd = ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", str(src),
               "-ar", "16000", "-ac", "1", str(out)]
    subprocess.run(cmd, check=True)
    return sorted(str(p) for p in workdir.glob("*.wav"))


def load_wav_float32(path: str):
    """Read a 16-bit PCM wav into a float32 numpy array in [-1, 1]."""
    import wave
    import numpy as np
    with wave.open(str(path), "rb") as w:
        if w.getsampwidth() != 2:
            raise ValueError(f"expected 16-bit PCM, got {w.getsampwidth()*8}-bit")
        frames = w.readframes(w.getnframes())
    return np.frombuffer(frames, dtype=np.int16).astype("float32") / 32768.0


def _cuda_available() -> bool:
    try:
        import torch
        return torch.cuda.is_available()
    except ImportError:
        return False


class FasterWhisperTranscriber:
    name = "faster-whisper"

    def __init__(self):
        from faster_whisper import WhisperModel
        import ctranslate2
        device = "cuda" if ctranslate2.get_cuda_device_count() > 0 else "cpu"
        compute_type = "float16" if device == "cuda" else "int8"
        logger.info(f"[Ear] faster-whisper {WHISPER_MODEL_SIZE} on {device} ({compute_type})")
        source = WHISPER_MODEL_SIZE
        snap = None if Path(source).is_dir() else cached_snapshot(whisper_repo(source))
        if snap and (snap / "model.bin").is_file():
            source = str(snap)                       # straight from disk, no network
            logger.info("[Ear] using the downloaded copy; Hugging Face is not contacted")
        self.model = WhisperModel(source, device=device, compute_type=compute_type)

    def transcribe(self, path: Path) -> str:
        prompt = WHISPER_VOCAB_PROMPT or (LAB_VOCAB or None)
        # Decode with ffmpeg rather than letting faster-whisper use PyAV, whose
        # newer releases break faster-whisper's decoder (metadata_errors kwarg).
        with tempfile.TemporaryDirectory() as tmp:
            wav = to_wav16k(Path(path), Path(tmp))[0]
            audio = load_wav_float32(wav)
        segments, _ = self.model.transcribe(
            audio, beam_size=5, vad_filter=True, initial_prompt=prompt)
        return " ".join(s.text for s in segments).strip()


class ParakeetTranscriber:
    name = "parakeet"

    def __init__(self):
        import nemo.collections.asr as nemo_asr
        logger.info(f"[Ear] Loading {PARAKEET_MODEL} (cuda={_cuda_available()})")
        local = None
        if PARAKEET_MODEL.endswith(".nemo") and Path(PARAKEET_MODEL).is_file():
            local = Path(PARAKEET_MODEL)
        else:
            snap = cached_snapshot(PARAKEET_MODEL)
            nemo_file = snap / (PARAKEET_MODEL.split("/")[-1] + ".nemo") if snap else None
            if nemo_file and nemo_file.is_file():
                local = nemo_file
        if local:
            # restore_from reads the file and nothing else; from_pretrained may
            # first ask Hugging Face about the model, depending on NeMo's version.
            logger.info("[Ear] using the downloaded copy; Hugging Face is not contacted")
            self.model = nemo_asr.models.ASRModel.restore_from(str(local))
        else:
            logger.info(f"[Ear] {PARAKEET_MODEL} isn't downloaded yet; fetching it from Hugging Face once")
            self.model = nemo_asr.models.ASRModel.from_pretrained(model_name=PARAKEET_MODEL)
        self.model.eval()

    def transcribe(self, path: Path) -> str:
        with tempfile.TemporaryDirectory() as tmp:
            wavs = to_wav16k(Path(path), Path(tmp))
            out = self.model.transcribe(wavs, verbose=False)
        first = out[0]
        return (first.text if hasattr(first, "text") else str(first)).strip()


class CanaryQwenTranscriber:
    name = "canary"

    def __init__(self):
        import torch
        from nemo.collections.speechlm2.models import SALM
        device = "cuda" if torch.cuda.is_available() else "cpu"
        logger.info(f"[Ear] Loading {CANARY_MODEL} on {device}")
        snap = cached_snapshot(CANARY_MODEL)
        if snap:
            logger.info("[Ear] using the downloaded copy; Hugging Face is not contacted")
        self.model = SALM.from_pretrained(str(snap) if snap else CANARY_MODEL).bfloat16().eval().to(device)

    def transcribe(self, path: Path) -> str:
        import torch
        with tempfile.TemporaryDirectory() as tmp:
            chunks = to_wav16k(Path(path), Path(tmp), chunk_seconds=CANARY_CHUNK_SECONDS)
            instruction = "Transcribe the following"
            if LAB_VOCAB:
                instruction += f" (domain terms that may appear: {LAB_VOCAB})"
            prompts = [[{
                "role": "user",
                "content": f"{instruction}: {self.model.audio_locator_tag}",
                "audio": [c],
            }] for c in chunks]
            with torch.inference_mode():
                answer_ids = self.model.generate(prompts=prompts, max_new_tokens=256)
        texts = [self.model.tokenizer.ids_to_text(ids.cpu()).strip() for ids in answer_ids]
        return " ".join(t for t in texts if t).strip()


class IdleUnloader:
    """Wraps a backend so the model is loaded on first use and freed after an idle
    period. Transcription is already queued one-at-a-time by the worker, so the only
    cost of unloading is the reload delay on the next recording after a quiet spell.
    """

    def __init__(self, factory, name, idle_seconds):
        self._factory = factory
        self.name = name
        self.idle_seconds = idle_seconds
        self._model = None
        self._last_used = 0.0
        self._lock = threading.RLock()
        threading.Thread(target=self._watch, daemon=True).start()
        logger.info(f"[Ear] {name} will load on first use and unload after "
                    f"{idle_seconds // 60} min idle")

    def transcribe(self, path: Path) -> str:
        with self._lock:
            if self._model is None:
                t0 = time.time()
                self._model = self._factory()
                logger.info(f"[Ear] Loaded in {time.time() - t0:.1f}s")
            self._last_used = time.time()
            try:
                return self._model.transcribe(path)
            finally:
                self._last_used = time.time()  # don't unload mid-batch on a long file

    def _watch(self):
        while True:
            time.sleep(30)
            with self._lock:
                if self._model is None:
                    continue
                idle = time.time() - self._last_used
                if idle < self.idle_seconds:
                    continue
                logger.info(f"[Ear] Idle {idle / 60:.0f} min, unloading {self.name}")
                self._model = None
                gc.collect()
                try:
                    import torch
                    torch.cuda.empty_cache()
                except ImportError:
                    pass
                # empty_cache() can't free the CUDA context (~1 GB); only a process
                # exit can. Opt-in: relaunch in place (same PID/terminal) so idle
                # VRAM drops to 0. The model loads lazily, so the new process
                # doesn't touch the GPU until the next recording.
                if os.getenv("NOTEINATOR_RESTART_ON_IDLE", "") == "1":
                    logger.info("[Ear] Restarting process to release the CUDA context")
                    sys.stdout.flush()
                    sys.stderr.flush()
                    os.execv(sys.executable, [sys.executable] + sys.argv)


BACKENDS = {
    "faster-whisper": FasterWhisperTranscriber,
    "whisper": FasterWhisperTranscriber,
    "parakeet": ParakeetTranscriber,
    "canary": CanaryQwenTranscriber,
}


def load_transcriber(name: str = None, idle_unload_minutes: float = None):
    """idle_unload_minutes: 0 keeps the model resident; None reads
    NOTEINATOR_IDLE_UNLOAD_MINUTES (default 5)."""
    name = (name or os.getenv("NOTEINATOR_ASR", "parakeet")).lower()
    if name not in BACKENDS:
        raise ValueError(f"Unknown ASR backend '{name}'. Options: {sorted(set(BACKENDS))}")
    if idle_unload_minutes is None:
        idle_unload_minutes = float(os.getenv("NOTEINATOR_IDLE_UNLOAD_MINUTES", "5"))
    if idle_unload_minutes > 0:
        return IdleUnloader(BACKENDS[name], name, int(idle_unload_minutes * 60))
    return BACKENDS[name]()
