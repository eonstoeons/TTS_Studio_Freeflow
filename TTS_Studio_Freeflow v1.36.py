#!/usr/bin/env python3
"""
TTS Studio — Free, local, offline, high-quality text-to-speech.

A single-file Python application. Drop any text/PDF/markdown/JSON/HTML file
(or paste/type text) and get a professional MP3 or WAV narration.

Engine: Piper TTS (https://github.com/OHF-voice/piper1-gpl)
Voices: 100+ languages from the official Piper voice catalog.

Run:
    python tts_studio.py

First launch auto-installs dependencies (~30 MB). Voice models (~20-100 MB
each) download on demand and are cached. Everything runs 100% offline after
the first setup.

Cross-platform: Windows, macOS, Linux (any OS with Python 3.9+ and Tk).
"""
from __future__ import annotations

import sys
import os
import re
import json
import wave
import time
import queue
import threading
import concurrent.futures
import subprocess
import traceback
import urllib.request
import urllib.error
from pathlib import Path
from typing import Callable, Optional, List, Dict

APP_NAME = "TTS Studio"
APP_VERSION = "1.36"
VOICES_JSON_URL = "https://huggingface.co/rhasspy/piper-voices/raw/main/voices.json"
VOICE_FILE_URL_BASE = "https://huggingface.co/rhasspy/piper-voices/resolve/main/"

MIN_PY = (3, 9)
if sys.version_info < MIN_PY:
    sys.stderr.write(f"{APP_NAME} needs Python {MIN_PY[0]}.{MIN_PY[1]}+\n")
    sys.exit(1)


# ============================================================
# 1. Paths & Config
# ============================================================
def app_data_dir() -> Path:
    """Cross-platform per-user data directory."""
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home())
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    d = base / "tts-studio"
    d.mkdir(parents=True, exist_ok=True)
    return d


def downloads_dir() -> Path:
    """Best guess at the user's Downloads folder."""
    if sys.platform == "win32":
        # Try Windows shell folders via registry
        try:
            import ctypes.wintypes  # noqa
            import ctypes
            CSIDL_DOWNLOADS = 0x27  # Not official; use known GUID approach instead
            # Fallback: just use home/Downloads, very reliable on Windows
        except Exception:
            pass
    for c in (Path.home() / "Downloads", Path.home() / "downloads", Path.home() / "Desktop"):
        if c.exists():
            return c
    return Path.home()


APP_DIR = app_data_dir()
VOICES_DIR = APP_DIR / "voices"
CACHE_DIR = APP_DIR / "cache"
CONFIG_FILE = APP_DIR / "config.json"
for d in (VOICES_DIR, CACHE_DIR):
    d.mkdir(parents=True, exist_ok=True)


def load_config() -> dict:
    if CONFIG_FILE.exists():
        try:
            return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def save_config(cfg: dict) -> None:
    try:
        CONFIG_FILE.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    except Exception:
        pass


# ============================================================
# 2. Bootstrap: auto-install required packages
# ============================================================
REQUIRED = {"piper-tts": "piper", "lameenc": "lameenc", "pypdf": "pypdf"}
OPTIONAL = {"tkinterdnd2": "tkinterdnd2"}
BOOTSTRAP_DONE_ENV = "TTS_STUDIO_BOOTSTRAPPED"
BOOTSTRAP_LOG = APP_DIR / "bootstrap.log"


def _can_import(mod: str) -> bool:
    try:
        __import__(mod)
        return True
    except ImportError:
        return False


def _log_bootstrap(text: str) -> None:
    try:
        with open(BOOTSTRAP_LOG, "a", encoding="utf-8") as f:
            f.write(text + "\n")
    except Exception:
        pass


def _ensure_pip() -> None:
    """Make sure pip is actually usable in this Python."""
    try:
        r = subprocess.run([sys.executable, "-m", "pip", "--version"],
                           capture_output=True, text=True, timeout=30)
        if r.returncode == 0:
            return
    except Exception:
        pass
    # Try ensurepip
    try:
        subprocess.run([sys.executable, "-m", "ensurepip", "--user"],
                       capture_output=True, text=True, timeout=120)
    except Exception:
        pass


def _pip_install(spec: str) -> tuple[bool, str]:
    """Try installing a single package; return (ok, combined_output)."""
    last_out = ""
    # Try: user install, then user install with --break-system-packages (PEP 668)
    for extra in ([], ["--break-system-packages"]):
        cmd = [sys.executable, "-m", "pip", "install", "--user", "--upgrade",
               "--no-input", spec, *extra]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
            last_out = (r.stdout or "") + "\n" + (r.stderr or "")
            _log_bootstrap(f"$ {' '.join(cmd)}\n{last_out}\n")
            if r.returncode == 0:
                return True, last_out
        except Exception as e:
            last_out = str(e)
            _log_bootstrap(f"Exception running pip: {e}")
    return False, last_out[-2000:]


def _refresh_sys_path_for_user_site() -> None:
    """After --user pip install, new packages live in site.USER_SITE.
    That directory might not have existed when Python started, so it wasn't
    added to sys.path. Force-add it now."""
    import site
    try:
        site.main()  # re-run site initialization
    except Exception:
        pass
    try:
        user_site = site.getusersitepackages()
        if user_site and user_site not in sys.path:
            sys.path.insert(0, user_site)
    except Exception:
        pass


def _bootstrap_deps() -> None:
    """Check deps. If any are missing, install them and re-exec Python."""
    # Re-exec guard: if we already tried bootstrapping in this invocation,
    # don't loop forever.
    already_bootstrapped = os.environ.get(BOOTSTRAP_DONE_ENV) == "1"

    missing_req = [s for s, m in REQUIRED.items() if not _can_import(m)]
    missing_opt = [s for s, m in OPTIONAL.items() if not _can_import(m)]

    # First, try refreshing sys.path in case packages are already installed
    # but just not visible yet (this is the exact bug this function fixes).
    if missing_req:
        _refresh_sys_path_for_user_site()
        missing_req = [s for s, m in REQUIRED.items() if not _can_import(m)]
        missing_opt = [s for s, m in OPTIONAL.items() if not _can_import(m)]

    if not missing_req and not missing_opt:
        return

    if already_bootstrapped and missing_req:
        # We already re-exec'd once and still can't import. Show hard error.
        _show_fatal_install_error(missing_req)
        sys.exit(1)

    # Show GUI progress (tkinter is stdlib; no install needed for it)
    try:
        import tkinter as tk
        from tkinter import ttk as _ttk
        has_tk = True
    except Exception:
        has_tk = False

    result: dict = {"ok": True, "err": None, "installed": []}

    def do_installs(status_setter=None) -> None:
        _ensure_pip()
        _log_bootstrap(f"\n=== bootstrap {time.strftime('%Y-%m-%d %H:%M:%S')} ===")
        _log_bootstrap(f"python: {sys.executable}")
        _log_bootstrap(f"sys.path: {sys.path}")
        try:
            for spec in missing_req:
                if status_setter:
                    status_setter(f"Installing {spec} …")
                ok, out = _pip_install(spec)
                if not ok:
                    raise RuntimeError(f"{spec} failed:\n{out}")
                result["installed"].append(spec)
            for spec in missing_opt:
                if status_setter:
                    status_setter(f"Installing {spec} (optional) …")
                ok, _ = _pip_install(spec)
                if ok:
                    result["installed"].append(spec)
        except Exception as e:
            result["ok"] = False
            result["err"] = str(e)
            _log_bootstrap(f"BOOTSTRAP FAILED: {e}")

    if has_tk:
        root = tk.Tk()
        root.title(f"{APP_NAME} — First-time Setup")
        root.geometry("520x220")
        root.resizable(False, False)
        try:
            root.configure(bg="#f5f5f7")
        except Exception:
            pass
        frm = tk.Frame(root, padx=22, pady=18, bg="#f5f5f7")
        frm.pack(fill="both", expand=True)
        tk.Label(frm, text="Installing required components",
                 font=("Helvetica", 13, "bold"), bg="#f5f5f7").pack(anchor="w")
        tk.Label(frm,
                 text="One-time download (~30 MB). After this the app runs offline.",
                 fg="#666", bg="#f5f5f7").pack(anchor="w", pady=(2, 10))
        status = tk.StringVar(value="Starting…")
        tk.Label(frm, textvariable=status, bg="#f5f5f7", anchor="w",
                 wraplength=470, justify="left").pack(fill="x")
        pb = _ttk.Progressbar(frm, mode="indeterminate", length=460)
        pb.pack(pady=10)
        pb.start(12)
        tk.Label(frm, text=f"Log: {BOOTSTRAP_LOG}",
                 bg="#f5f5f7", fg="#888",
                 font=("Helvetica", 8)).pack(anchor="w")

        def worker() -> None:
            do_installs(status_setter=lambda s: status.set(s))
            root.after(250, root.destroy)

        threading.Thread(target=worker, daemon=True).start()
        root.mainloop()
    else:
        # No Tk — just do it in the terminal
        print(f"[{APP_NAME}] Installing: {missing_req + missing_opt} …",
              file=sys.stderr)
        do_installs(status_setter=lambda s: print(f"  {s}", file=sys.stderr))

    if not result["ok"]:
        _show_fatal_install_error(missing_req, detail=result["err"])
        sys.exit(1)

    # Installs succeeded. New packages are in the user site-packages dir,
    # but that may not be on this process's sys.path. Re-exec Python to
    # guarantee a clean import.
    os.environ[BOOTSTRAP_DONE_ENV] = "1"
    try:
        os.execv(sys.executable, [sys.executable, *sys.argv])
    except Exception as e:
        # If exec fails (rare), fall back to path refresh + in-process import.
        _log_bootstrap(f"execv failed: {e}")
        _refresh_sys_path_for_user_site()
        still_missing = [s for s, m in REQUIRED.items() if not _can_import(m)]
        if still_missing:
            _show_fatal_install_error(still_missing,
                detail=f"Installed but not importable. execv failed: {e}")
            sys.exit(1)


def _show_fatal_install_error(missing: list, detail: str = "") -> None:
    msg = (f"Setup could not finish. Missing: {', '.join(missing)}\n\n"
           f"Run manually in a terminal:\n"
           f"    {sys.executable} -m pip install --user --break-system-packages "
           f"{' '.join(missing)}\n\n"
           f"Log: {BOOTSTRAP_LOG}")
    if detail:
        msg += f"\n\nDetail:\n{detail[:1500]}"
    try:
        import tkinter.messagebox as mb
        import tkinter as tk
        r = tk.Tk(); r.withdraw()
        mb.showerror(APP_NAME, msg)
        r.destroy()
    except Exception:
        sys.stderr.write(msg + "\n")


_bootstrap_deps()

# Post-bootstrap imports
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, scrolledtext, font as tkfont

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    HAS_DND = True
except Exception:
    HAS_DND = False
    TkinterDnD = None  # type: ignore

from piper import PiperVoice, SynthesisConfig  # type: ignore
import lameenc  # type: ignore
import pypdf  # type: ignore


# ============================================================
# 3. Text extraction from various formats
# ============================================================
MAX_INPUT_BYTES = 25 * 1024 * 1024  # 25 MB hard cap on input files


def extract_text_from_file(path: Path) -> str:
    path = Path(path)
    if not path.exists() or not path.is_file():
        raise FileNotFoundError(str(path))
    size = path.stat().st_size
    if size > MAX_INPUT_BYTES:
        raise ValueError(f"File too large: {size/1e6:.1f} MB (limit {MAX_INPUT_BYTES/1e6:.0f} MB)")

    ext = path.suffix.lower()

    if ext == ".pdf":
        return _extract_pdf(path)
    if ext in (".json",):
        return _extract_json(path)
    if ext in (".html", ".htm", ".xhtml"):
        return _extract_html(path)
    # Everything else: treat as text with encoding detection
    return _extract_plain_text(path)


def _extract_plain_text(path: Path) -> str:
    raw = path.read_bytes()
    for enc in ("utf-8", "utf-8-sig", "utf-16", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _extract_pdf(path: Path) -> str:
    reader = pypdf.PdfReader(str(path))
    parts: List[str] = []
    for i, page in enumerate(reader.pages):
        try:
            txt = page.extract_text() or ""
            parts.append(txt)
        except Exception:
            continue
    return "\n\n".join(p for p in parts if p.strip())


def _extract_json(path: Path) -> str:
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return _extract_plain_text(path)
    return _json_to_text(data)


def _json_to_text(obj, depth: int = 0) -> str:
    if isinstance(obj, str):
        return obj
    if isinstance(obj, (int, float, bool)) or obj is None:
        return str(obj)
    if isinstance(obj, list):
        return "\n".join(_json_to_text(x, depth + 1) for x in obj)
    if isinstance(obj, dict):
        return "\n".join(f"{k}: {_json_to_text(v, depth + 1)}" for k, v in obj.items())
    return ""


def _extract_html(path: Path) -> str:
    html = _extract_plain_text(path)
    # Drop script/style blocks wholesale
    html = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
    # Replace block tags with newlines
    html = re.sub(r"</?(p|div|br|li|tr|h[1-6])[^>]*>", "\n", html, flags=re.I)
    # Strip remaining tags
    html = re.sub(r"<[^>]+>", "", html)
    # Decode common entities
    html = (html.replace("&nbsp;", " ").replace("&amp;", "&")
                .replace("&lt;", "<").replace("&gt;", ">")
                .replace("&quot;", '"').replace("&#39;", "'"))
    return html


# ============================================================
# 4. Text normalization & chunking for TTS
# ============================================================
class TextNormalizer:
    """General-purpose text cleanup for any TTS engine."""

    # Applied case-insensitively via (?i) flag when building patterns
    ABBREVS = [
        (r"\bMr\.\s*", "Mister "),
        (r"\bMrs\.\s*", "Missus "),
        (r"\bMs\.\s*", "Miss "),
        (r"\bDr\.\s*", "Doctor "),
        (r"\bProf\.\s*", "Professor "),
        (r"\bSt\.\s*", "Saint "),
        (r"\bCo\.\s*", "Company "),
        (r"\bInc\.\s*", "Incorporated "),
        (r"\bLtd\.\s*", "Limited "),
        (r"\bCorp\.\s*", "Corporation "),
        (r"\bJr\.\s*", "Junior "),
        (r"\bSr\.\s*", "Senior "),
        (r"\betc\.\s*", "et cetera "),
        (r"\bvs\.\s*", " versus "),
        (r"\bi\.e\.\s*", "that is, "),
        (r"\be\.g\.\s*", "for example, "),
        (r"\bapprox\.\s*", "approximately "),
        (r"\bLOL\b", ""),
        (r"\blol\b", ""),
    ]

    @classmethod
    def normalize(cls, text: str) -> str:
        if not text:
            return ""
        # Strip control chars (keep \n, \t)
        text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
        # Unicode quotes/dashes to ASCII
        repl = {
            "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'",
            "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u201f": '"',
            "\u2013": "-", "\u2014": " — ", "\u2212": "-",
            "\u2026": "...",
            "\u00a0": " ", "\u2009": " ", "\u200a": " ", "\u200b": "",
        }
        for k, v in repl.items():
            text = text.replace(k, v)
        # "~" is almost always decorative typography ("~ Title ~") or shorthand
        # for "approximately" ("~30 MB") — never something meant to be read
        # aloud as the literal word "tilde". Left in, espeak speaks it by name.
        text = re.sub(r"~\s*(?=\d)", "approximately ", text)
        text = text.replace("~", "")
        # Expand abbreviations
        for pat, repl_txt in cls.ABBREVS:
            text = re.sub(pat, repl_txt, text)
        # Collapse whitespace but preserve paragraph structure
        text = re.sub(r"[ \t]+", " ", text)
        text = re.sub(r" *\n *", "\n", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()

    _SENT_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
    _HAS_TERMINAL_PUNCT_RE = re.compile(r"[.!?][\"'\u201d\u2019)\]]*\s*$")

    @classmethod
    def _terminate_line(cls, line: str) -> str:
        """Make sure a line ends with sentence-final punctuation.

        Piper's underlying espeak phonemizer only treats '.', '!', and '?'
        as sentence boundaries — newlines are not boundaries to it. Headings,
        name labels, and list rows (e.g. "Otto Carver", "Born: 1883, Zurich,
        Switzerland") commonly have no trailing punctuation. Without this
        fix, once such lines get joined back together they silently fuse
        with whatever follows into one giant run-on "sentence" that gets
        synthesized in a single forward pass. That's what was causing both
        the slow exports (worse for the bigger "high" quality models) and
        the random stuttering/glitching/oddly-stretched words: the model's
        duration predictor degrades on unnaturally long inputs.
        """
        line = line.rstrip()
        if not line:
            return line
        if cls._HAS_TERMINAL_PUNCT_RE.search(line):
            return line
        return line + "."

    @classmethod
    def chunk_for_tts(cls, text: str, max_chars: int = 700) -> List[str]:
        """Split into small, sentence-safe chunks for TTS.

        Every line is first guaranteed to end in terminal punctuation, then
        the whole text is split into individual sentences, and sentences are
        packed into chunks capped at max_chars. This keeps every unit that
        actually gets sent to the model short and well-formed — which is
        what keeps synthesis both fast and free of glitches, regardless of
        how the original document was laid out.
        """
        if not text.strip():
            return []

        lines = [cls._terminate_line(p) for p in text.split("\n")]
        lines = [p for p in lines if p]

        sentences: List[str] = []
        for line in lines:
            for s in cls._SENT_SPLIT_RE.split(line):
                s = s.strip()
                if s:
                    sentences.append(s)

        chunks: List[str] = []
        buf: List[str] = []
        buf_len = 0
        for s in sentences:
            if len(s) > max_chars:
                # Pathologically long single "sentence" (no punctuation at
                # all over a huge stretch) — hard-wrap on whitespace so we
                # never hand the model something this large in one shot.
                if buf:
                    chunks.append(" ".join(buf))
                    buf, buf_len = [], 0
                words = s.split(" ")
                wbuf: List[str] = []
                wlen = 0
                for w in words:
                    if wlen + len(w) + 1 > max_chars and wbuf:
                        chunks.append(" ".join(wbuf))
                        wbuf, wlen = [], 0
                    wbuf.append(w)
                    wlen += len(w) + 1
                if wbuf:
                    chunks.append(" ".join(wbuf))
                continue
            if buf_len + len(s) + 1 <= max_chars:
                buf.append(s)
                buf_len += len(s) + 1
            else:
                if buf:
                    chunks.append(" ".join(buf))
                buf, buf_len = [s], len(s)
        if buf:
            chunks.append(" ".join(buf))
        return [c.strip() for c in chunks if c.strip()]


# ============================================================
# 5. Voice catalog & downloader
# ============================================================
class VoiceManager:
    def __init__(self) -> None:
        self._catalog: Optional[Dict[str, dict]] = None

    def fetch_catalog(self, force: bool = False, timeout: float = 20.0) -> Dict[str, dict]:
        if self._catalog is not None and not force:
            return self._catalog
        cache = CACHE_DIR / "voices.json"
        try:
            req = urllib.request.Request(
                VOICES_JSON_URL,
                headers={"User-Agent": f"{APP_NAME}/{APP_VERSION}"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as r:  # nosec B310 - fixed https URL
                data = json.load(r)
            cache.write_text(json.dumps(data), encoding="utf-8")
        except Exception:
            if cache.exists():
                data = json.loads(cache.read_text(encoding="utf-8"))
            else:
                raise
        self._catalog = data
        return data

    def list_voices(self, language_filter: str = "en") -> List[dict]:
        """Return flattened voice list.

        language_filter: 'en' for English only, '' for all languages.
        """
        cat = self.fetch_catalog()
        rows: List[dict] = []
        for key, info in cat.items():
            lang = info.get("language", {}) or {}
            code = lang.get("code", "") or ""
            if language_filter and not code.startswith(language_filter):
                continue
            name = info.get("name", key)
            quality = info.get("quality", "?")
            country = lang.get("country_english", "") or ""
            lang_name = lang.get("name_english", "") or ""
            display = f"{name}  ·  {lang_name}"
            if country and country != lang_name:
                display += f" ({country})"
            display += f"  ·  {quality}"
            rows.append({
                "key": key,
                "display": display,
                "name": name,
                "lang_code": code,
                "quality": quality,
                "files": info.get("files", {}),
                "num_speakers": info.get("num_speakers", 1),
            })
        quality_order = {"high": 0, "medium": 1, "low": 2, "x_low": 3}
        rows.sort(key=lambda v: (quality_order.get(v["quality"], 9), v["name"]))
        return rows

    def voice_paths(self, voice_key: str) -> tuple[Path, Path]:
        """Expected on-disk paths for .onnx and .onnx.json."""
        onnx = VOICES_DIR / f"{voice_key}.onnx"
        conf = VOICES_DIR / f"{voice_key}.onnx.json"
        return onnx, conf

    def is_downloaded(self, voice_key: str) -> bool:
        onnx, conf = self.voice_paths(voice_key)
        return onnx.exists() and onnx.stat().st_size > 0 and conf.exists()

    def download_voice(
        self,
        voice_key: str,
        progress: Optional[Callable[[str, float], None]] = None,
        cancel: Optional[Callable[[], bool]] = None,
    ) -> None:
        cat = self.fetch_catalog()
        if voice_key not in cat:
            raise ValueError(f"Unknown voice: {voice_key}")
        info = cat[voice_key]
        files = info.get("files", {})
        targets: List[tuple[str, Path]] = []
        for rel_path in files:
            if rel_path.endswith(".onnx") or rel_path.endswith(".onnx.json"):
                dest = VOICES_DIR / Path(rel_path).name
                if dest.exists() and dest.stat().st_size > 0:
                    continue
                targets.append((rel_path, dest))
        if not targets:
            return
        for idx, (rel_path, dest) in enumerate(targets):
            if cancel and cancel():
                raise InterruptedError("Download canceled")
            url = VOICE_FILE_URL_BASE + rel_path
            label = f"Downloading {dest.name}  ({idx + 1}/{len(targets)})"
            self._download_file(url, dest, label, progress, cancel)

    def _download_file(
        self,
        url: str,
        dest: Path,
        label: str,
        progress: Optional[Callable[[str, float], None]],
        cancel: Optional[Callable[[], bool]],
    ) -> None:
        tmp = dest.with_suffix(dest.suffix + ".part")
        req = urllib.request.Request(url, headers={"User-Agent": f"{APP_NAME}/{APP_VERSION}"})
        with urllib.request.urlopen(req, timeout=60) as r:  # nosec B310 - fixed https base
            total = int(r.headers.get("Content-Length", 0))
            got = 0
            with open(tmp, "wb") as f:
                while True:
                    if cancel and cancel():
                        try:
                            tmp.unlink(missing_ok=True)  # type: ignore
                        except Exception:
                            pass
                        raise InterruptedError("Canceled")
                    chunk = r.read(65536)
                    if not chunk:
                        break
                    f.write(chunk)
                    got += len(chunk)
                    if progress and total:
                        progress(f"{label} — {got // 1024} / {total // 1024} KB", got / total)
                    elif progress:
                        progress(f"{label} — {got // 1024} KB", 0.0)
        tmp.replace(dest)

    def load(self, voice_key: str) -> PiperVoice:
        """Load a voice with ONNX Runtime tuned for *concurrent* small calls.

        synthesize_to_wav() fans a document out across many short chunks
        run in parallel across a thread pool (one per CPU core). Each
        individual chunk is a small forward pass, so leaving onnxruntime's
        default of "grab every core for this one call" means N concurrent
        calls all fight over the same cores instead of dividing them up —
        that contention, not raw compute, is what was making exports feel
        like they take forever. Pinning each call to a single thread and
        letting the outer pool provide the actual parallelism uses every
        core exactly once instead of N times over.
        """
        import onnxruntime
        from piper.config import PiperConfig

        onnx, conf = self.voice_paths(voice_key)
        with open(conf, "r", encoding="utf-8") as f:
            config_dict = json.load(f)

        sess_opts = onnxruntime.SessionOptions()
        sess_opts.intra_op_num_threads = 1
        sess_opts.inter_op_num_threads = 1
        sess_opts.execution_mode = onnxruntime.ExecutionMode.ORT_SEQUENTIAL
        sess_opts.graph_optimization_level = onnxruntime.GraphOptimizationLevel.ORT_ENABLE_ALL

        session = onnxruntime.InferenceSession(
            str(onnx), sess_options=sess_opts, providers=["CPUExecutionProvider"],
        )
        return PiperVoice(config=PiperConfig.from_dict(config_dict), session=session)


# ============================================================
# 6. TTS engine — streaming synthesis to WAV, then optional MP3
# ============================================================
class TTSEngine:
    def __init__(self, vm: VoiceManager) -> None:
        self.vm = vm
        self._voice: Optional[PiperVoice] = None
        self._voice_key: Optional[str] = None

    def ensure_voice(self, voice_key: str) -> None:
        if self._voice_key != voice_key or self._voice is None:
            self._voice = self.vm.load(voice_key)
            self._voice_key = voice_key
            self._fix_espeak_locale()

    def _fix_espeak_locale(self) -> None:
        """Avoid espeak's RP-style "intrusive R" artifact.

        The generic "en" and British "en-gb*" phonemizer rulesets insert a
        linking /r/ between a word ending in an unstressed vowel and a
        following word that starts with a vowel sound — e.g. "tilde" before
        "A" becomes "tilder", "comma" before "and" becomes "commer". That's
        correct for an actual RP speaker, but on a synthetic voice it just
        sounds like a random glitched/stretched word. Switching the
        *phonemizer's* ruleset to "en-us" removes it; this only changes how
        text is mapped to phonemes, not the model's trained acoustic accent
        (that's baked into the .onnx weights), so the voice still sounds
        like itself — it just stops randomly inserting Rs.
        """
        cfg = self._voice.config
        ev = (cfg.espeak_voice or "").lower()
        if ev.startswith("en") and ev != "en-us":
            cfg.espeak_voice = "en-us"

    @property
    def sample_rate(self) -> int:
        if self._voice is None:
            raise RuntimeError("no voice loaded")
        return self._voice.config.sample_rate

    def synthesize_to_wav(
        self,
        text: str,
        out_wav: Path,
        length_scale: float = 1.0,
        noise_scale: float = 0.667,
        noise_w_scale: float = 0.8,
        sentence_silence: float = 0.4,
        progress: Optional[Callable[[str, float], None]] = None,
        cancel: Optional[Callable[[], bool]] = None,
    ) -> None:
        if self._voice is None:
            raise RuntimeError("ensure_voice() first")
        chunks = TextNormalizer.chunk_for_tts(text)
        if not chunks:
            raise ValueError("No text to synthesize.")
        sr = self.sample_rate
        silence_bytes = b"\x00\x00" * int(sr * max(0.0, sentence_silence))
        sc = SynthesisConfig(
            length_scale=float(length_scale),
            noise_scale=float(noise_scale),
            noise_w_scale=float(noise_w_scale),
        )
        out_wav.parent.mkdir(parents=True, exist_ok=True)
        tmp = out_wav.with_suffix(".wav.part")
        total = len(chunks)
        voice = self._voice

        def render(chunk: str) -> bytes:
            parts = [ac.audio_int16_bytes for ac in voice.synthesize(chunk, syn_config=sc)]
            return b"".join(parts)

        # Each chunk is now short and independent (see chunk_for_tts), so
        # rendering them in parallel across a thread pool gives a real
        # wall-clock speedup — onnxruntime's InferenceSession.run() is
        # thread-safe and releases the GIL while it runs. Each call is now
        # pinned to a single internal thread (see VoiceManager.load), so
        # it's safe to use every core here instead of a small fixed cap.
        max_workers = max(1, min(16, os.cpu_count() or 1))
        done = 0
        with wave.open(str(tmp), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
                futures = [pool.submit(render, c) for c in chunks]
                try:
                    for i, fut in enumerate(futures):
                        if cancel and cancel():
                            raise InterruptedError("Canceled")
                        if progress:
                            progress(f"Synthesizing segment {i + 1}/{total} …", i / total)
                        wf.writeframes(fut.result())
                        if silence_bytes:
                            wf.writeframes(silence_bytes)
                        done += 1
                except InterruptedError:
                    for fut in futures:
                        fut.cancel()
                    raise
        tmp.replace(out_wav)
        if progress:
            progress("Synthesis complete.", 1.0)


def wav_to_mp3(
    wav_path: Path,
    mp3_path: Path,
    bitrate: int = 192,
    progress: Optional[Callable[[str, float], None]] = None,
    cancel: Optional[Callable[[], bool]] = None,
) -> None:
    with wave.open(str(wav_path), "rb") as wf:
        channels = wf.getnchannels()
        sr = wf.getframerate()
        sw = wf.getsampwidth()
        nframes = wf.getnframes()
        if sw != 2:
            raise RuntimeError("Expected 16-bit PCM WAV")
        # Read in chunks
        encoder = lameenc.Encoder()
        encoder.set_bit_rate(int(bitrate))
        encoder.set_in_sample_rate(int(sr))
        encoder.set_channels(int(channels))
        encoder.set_quality(3)  # 3 = very high quality, faster than 2 with no audible loss on speech
        frames_per_block = sr  # ~1s per block
        read_bytes_per_block = frames_per_block * channels * sw
        total_bytes = nframes * channels * sw
        done_bytes = 0
        tmp = mp3_path.with_suffix(".mp3.part")
        mp3_path.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "wb") as out:
            while True:
                if cancel and cancel():
                    raise InterruptedError("Canceled")
                data = wf.readframes(frames_per_block)
                if not data:
                    break
                out.write(encoder.encode(data))
                done_bytes += len(data)
                if progress and total_bytes:
                    progress("Encoding MP3 …", min(1.0, done_bytes / total_bytes))
            out.write(encoder.flush())
    tmp.replace(mp3_path)
    if progress:
        progress("MP3 encoding complete.", 1.0)


# ============================================================
# 6b. Editing UX helpers: clipboard shortcuts, right-click menu, chime
# ============================================================
def _safe_event(widget, virtual: str) -> None:
    try:
        widget.event_generate(virtual)
    except tk.TclError:
        pass


def enable_clipboard_editing(widget) -> None:
    """Give a Text/Entry widget reliable Cut/Copy/Paste/Select-All keyboard
    shortcuts (Ctrl on Windows/Linux, Cmd on macOS) plus a right-click
    context menu. Tk doesn't provide a context menu out of the box, and its
    default Ctrl+A binding means "go to start of line", not "select all" —
    so both are worth fixing explicitly rather than relying on platform
    defaults.
    """
    is_text = isinstance(widget, tk.Text)

    def select_all(_e=None):
        if is_text:
            widget.tag_add("sel", "1.0", "end-1c")
        else:
            widget.selection_range(0, "end")
            widget.icursor("end")
        return "break"

    def make_handler(virtual: str):
        def handler(_e=None):
            _safe_event(widget, virtual)
            return "break"
        return handler

    for seq in ("<Control-c>", "<Command-c>"):
        widget.bind(seq, make_handler("<<Copy>>"))
    for seq in ("<Control-x>", "<Command-x>"):
        widget.bind(seq, make_handler("<<Cut>>"))
    for seq in ("<Control-v>", "<Command-v>"):
        widget.bind(seq, make_handler("<<Paste>>"))
    for seq in ("<Control-a>", "<Command-a>"):
        widget.bind(seq, select_all)

    menu = tk.Menu(widget, tearoff=False)
    menu.add_command(label="Cut", command=lambda: _safe_event(widget, "<<Cut>>"))
    menu.add_command(label="Copy", command=lambda: _safe_event(widget, "<<Copy>>"))
    menu.add_command(label="Paste", command=lambda: _safe_event(widget, "<<Paste>>"))
    menu.add_separator()
    menu.add_command(label="Select All", command=select_all)

    def show_menu(event):
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()
        return "break"

    widget.bind("<Button-3>", show_menu)
    if sys.platform == "darwin":
        # Trackpad/mouse right-click usually arrives as Button-2 on macOS
        # Tk, and Control-click as a one-button-mouse fallback.
        widget.bind("<Button-2>", show_menu)
        widget.bind("<Control-Button-1>", show_menu)


CHIME_FILE = CACHE_DIR / "done_chime.wav"


def _ensure_chime_wav() -> Path:
    """Generate (once, then cache) a short, soft two-note completion chime.

    Pure stdlib: a couple of sine tones with a smooth attack/decay envelope
    so it doesn't click or sound harsh — just a gentle "ping" to let you
    know an export finished without needing to watch the window.
    """
    if CHIME_FILE.exists() and CHIME_FILE.stat().st_size > 0:
        return CHIME_FILE
    import math
    import struct

    sr = 22050
    notes = [(880.0, 0.0), (1318.51, 0.10)]  # A5, then E6 ~100ms later
    note_dur = 0.42
    total_dur = max(t + note_dur for _, t in notes) + 0.05
    n_samples = int(sr * total_dur)
    samples = [0.0] * n_samples
    peak = 0.22  # soft — comfortably below clipping

    for freq, start in notes:
        start_i = int(sr * start)
        dur_i = int(sr * note_dur)
        attack_i = max(1, int(sr * 0.008))
        for i in range(dur_i):
            idx = start_i + i
            if idx >= n_samples:
                break
            t = i / sr
            if i < attack_i:
                env = i / attack_i
            else:
                env = math.exp(-3.2 * (t - attack_i / sr))
            samples[idx] += peak * env * math.sin(2 * math.pi * freq * t)

    max_abs = max(1e-9, max(abs(s) for s in samples))
    scale = min(1.0, peak / max_abs) if max_abs > peak else 1.0
    frames = struct.pack(
        "<%dh" % n_samples,
        *(int(max(-32767, min(32767, s * scale * 32767))) for s in samples),
    )
    CHIME_FILE.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(CHIME_FILE), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(frames)
    return CHIME_FILE


def play_done_chime() -> None:
    """Best-effort playback; never raises, never blocks the UI."""
    def worker() -> None:
        try:
            path = _ensure_chime_wav()
        except Exception:
            return
        try:
            if sys.platform == "win32":
                import winsound
                winsound.PlaySound(str(path), winsound.SND_FILENAME | winsound.SND_ASYNC)
            elif sys.platform == "darwin":
                subprocess.Popen(["afplay", str(path)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                import shutil as _shutil
                for player in ("paplay", "aplay", "play"):
                    if _shutil.which(player):
                        subprocess.Popen([player, str(path)],
                                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        break
        except Exception:
            pass

    threading.Thread(target=worker, daemon=True).start()


# ============================================================
# 7. GUI
# ============================================================
class App:
    def __init__(self) -> None:
        self.cfg = load_config()
        self.vm = VoiceManager()
        self.engine = TTSEngine(self.vm)
        self._voices: List[dict] = []
        self._cancel = False
        self._busy = False

        root_cls = TkinterDnD.Tk if HAS_DND else tk.Tk
        self.root = root_cls()
        self.root.title(f"{APP_NAME} {APP_VERSION}")
        w = int(self.cfg.get("win_w", 860))
        h = int(self.cfg.get("win_h", 680))
        self.root.geometry(f"{w}x{h}")
        self.root.minsize(720, 540)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        # ttk theme: use "clam" where available for consistent look
        try:
            style = ttk.Style(self.root)
            if "clam" in style.theme_names():
                style.theme_use("clam")
        except Exception:
            pass

        self._build_ui()
        self._refresh_voices_async()

    # ---- UI construction ----
    def _build_ui(self) -> None:
        # Top: voice selector
        top = ttk.Frame(self.root, padding=(10, 10, 10, 4))
        top.pack(fill="x")
        ttk.Label(top, text="Voice", font=("Helvetica", 10, "bold")).pack(side="left")

        self.lang_var = tk.StringVar(value=self.cfg.get("lang_filter", "English only"))
        ttk.Combobox(top, textvariable=self.lang_var,
                     values=["English only", "All languages"],
                     width=14, state="readonly").pack(side="left", padx=(8, 4))
        self.lang_var.trace_add("write", lambda *_: self._refresh_voices_async())

        self.voice_var = tk.StringVar()
        self.voice_combo = ttk.Combobox(top, textvariable=self.voice_var, state="readonly", width=48)
        self.voice_combo.pack(side="left", fill="x", expand=True, padx=4)
        self.voice_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_voice_change())

        self.voice_btn = ttk.Button(top, text="Download", command=self._download_voice_clicked)
        self.voice_btn.pack(side="left", padx=4)

        ttk.Button(top, text="↻", width=3, command=lambda: self._refresh_voices_async(force=True)).pack(side="left")

        # Notebook
        nb = ttk.Notebook(self.root)
        nb.pack(fill="both", expand=True, padx=10, pady=6)

        # --- Input tab ---
        in_frame = ttk.Frame(nb, padding=10)
        nb.add(in_frame, text="  Input  ")

        bar = ttk.Frame(in_frame)
        bar.pack(fill="x")
        ttk.Button(bar, text="📁 Open file…", command=self._open_file_dialog).pack(side="left")
        ttk.Button(bar, text="Clear", command=self._clear_text).pack(side="left", padx=4)
        self.counter_var = tk.StringVar(value="0 characters  ·  0 words  ·  ~0s audio")
        ttk.Label(bar, textvariable=self.counter_var, foreground="#666").pack(side="right")

        hint = "Drag and drop a file here, or paste / type text below" if HAS_DND \
            else "Paste or type text below  (install tkinterdnd2 for drag-and-drop)"
        ttk.Label(in_frame, text=hint, foreground="#888",
                  font=("Helvetica", 9, "italic")).pack(anchor="w", pady=(6, 2))

        self.text = scrolledtext.ScrolledText(in_frame, wrap="word", undo=True,
                                              font=("Helvetica", 10), height=14)
        self.text.pack(fill="both", expand=True)
        self.text.bind("<<Modified>>", self._on_text_modified)
        enable_clipboard_editing(self.text)

        if HAS_DND:
            for widget in (self.text, self.root):
                try:
                    widget.drop_target_register(DND_FILES)
                    widget.dnd_bind("<<Drop>>", self._on_drop)
                except Exception:
                    pass

        # --- Settings tab ---
        s_frame = ttk.Frame(nb, padding=14)
        nb.add(s_frame, text="  Settings  ")
        self._build_settings(s_frame)

        # --- About tab ---
        a_frame = ttk.Frame(nb, padding=16)
        nb.add(a_frame, text="  About  ")
        lines = [
            f"{APP_NAME} {APP_VERSION}",
            "",
            "Free, local, offline text-to-speech.",
            "Built on Piper TTS — no data leaves your computer.",
            "",
            f"Voices live at: {VOICES_DIR}",
            f"Config file: {CONFIG_FILE}",
            "",
            f"Drag-and-drop:  {'enabled ✓' if HAS_DND else 'install tkinterdnd2 to enable'}",
            f"PDF input:      enabled ✓",
            f"MP3 output:     enabled ✓",
            "",
            "Tip: *-high voices sound best. *-medium are faster and smaller.",
        ]
        ttk.Label(a_frame, text="\n".join(lines), justify="left",
                  font=("Helvetica", 10)).pack(anchor="nw")

        # Bottom: output + action
        bot = ttk.Frame(self.root, padding=(10, 4, 10, 10))
        bot.pack(fill="x")

        r1 = ttk.Frame(bot)
        r1.pack(fill="x")
        ttk.Label(r1, text="Save to").pack(side="left")
        self.out_dir_var = tk.StringVar(value=self.cfg.get("out_dir", str(downloads_dir())))
        out_dir_entry = ttk.Entry(r1, textvariable=self.out_dir_var)
        out_dir_entry.pack(side="left", fill="x", expand=True, padx=4)
        enable_clipboard_editing(out_dir_entry)
        ttk.Button(r1, text="Browse…", command=self._pick_out_dir).pack(side="left")

        r2 = ttk.Frame(bot)
        r2.pack(fill="x", pady=4)
        ttk.Label(r2, text="Filename").pack(side="left")
        self.fname_var = tk.StringVar(value=self.cfg.get("fname", "narration"))
        fname_entry = ttk.Entry(r2, textvariable=self.fname_var)
        fname_entry.pack(side="left", fill="x", expand=True, padx=4)
        enable_clipboard_editing(fname_entry)
        ttk.Label(r2, text="Format").pack(side="left", padx=(6, 2))
        self.fmt_var = tk.StringVar(value=self.cfg.get("fmt", "mp3"))
        ttk.Combobox(r2, textvariable=self.fmt_var, values=["mp3", "wav"],
                     width=6, state="readonly").pack(side="left")

        self.status_var = tk.StringVar(value="Ready.")
        ttk.Label(bot, textvariable=self.status_var, foreground="#333").pack(anchor="w", pady=(8, 2))
        self.progress = ttk.Progressbar(bot, mode="determinate", maximum=100)
        self.progress.pack(fill="x")

        r3 = ttk.Frame(bot)
        r3.pack(fill="x", pady=(8, 0))
        self.gen_btn = ttk.Button(r3, text="🎙  Generate audio", command=self._generate_clicked)
        self.gen_btn.pack(side="right")
        self.cancel_btn = ttk.Button(r3, text="Cancel", command=self._cancel_clicked, state="disabled")
        self.cancel_btn.pack(side="right", padx=6)
        self.open_btn = ttk.Button(r3, text="Open output folder", command=self._open_output_folder)
        self.open_btn.pack(side="left")

    def _build_settings(self, parent: ttk.Frame) -> None:
        parent.columnconfigure(1, weight=1)

        def slider_row(row: int, label: str, var: tk.Variable, lo: float, hi: float,
                       fmt: str, hint: str, step: Optional[float] = None) -> ttk.Label:
            ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", pady=5)
            val_label = ttk.Label(parent, text=fmt.format(var.get()), width=8)

            def on_change(v):
                if step:
                    snapped = round(round(float(v) / step) * step, 4)
                    snapped = max(lo, min(hi, snapped))
                    var.set(snapped)
                val_label.config(text=fmt.format(var.get()))

            scale = ttk.Scale(parent, from_=lo, to=hi, variable=var, length=320,
                              command=on_change)
            scale.grid(row=row, column=1, sticky="we", padx=6)
            val_label.grid(row=row, column=2, sticky="w")
            ttk.Label(parent, text=hint, foreground="#888",
                      font=("Helvetica", 8)).grid(row=row, column=3, sticky="w", padx=8)
            return val_label

        self.speed_var = tk.DoubleVar(
            value=max(0.10, min(1.00, float(self.cfg.get("speed", 0.25)))))
        slider_row(0, "Speed", self.speed_var, 0.10, 1.00,
                   "{:.0%}", "% of normal speaking rate — lower = slower",
                   step=0.05)

        self.expr_var = tk.DoubleVar(value=float(self.cfg.get("expression", 0.667)))
        slider_row(1, "Expression", self.expr_var, 0.0, 1.0,
                   "{:.2f}", "Higher = more expressive variation")

        self.cadence_var = tk.DoubleVar(value=min(1.2, float(self.cfg.get("cadence", 0.8))))
        slider_row(2, "Cadence", self.cadence_var, 0.0, 1.2,
                   "{:.2f}", "Higher = riskier (can stretch/glitch words)")

        self.silence_var = tk.DoubleVar(value=float(self.cfg.get("silence", 0.4)))
        slider_row(3, "Pause between chunks (s)", self.silence_var, 0.0, 2.0,
                   "{:.2f}s", "Silence between paragraphs/sentences")

        ttk.Label(parent, text="MP3 bitrate (kbps)").grid(row=4, column=0, sticky="w", pady=5)
        self.bitrate_var = tk.IntVar(value=int(self.cfg.get("bitrate", 192)))
        ttk.Combobox(parent, textvariable=self.bitrate_var,
                     values=[96, 128, 160, 192, 256, 320],
                     width=8, state="readonly").grid(row=4, column=1, sticky="w", padx=6)

        self.normalize_var = tk.BooleanVar(value=bool(self.cfg.get("normalize", True)))
        ttk.Checkbutton(parent, text="Auto-normalize text (expand abbreviations, smart quotes → plain)",
                        variable=self.normalize_var).grid(row=5, column=0, columnspan=4, sticky="w", pady=8)

        self.open_done_var = tk.BooleanVar(value=bool(self.cfg.get("open_done", True)))
        ttk.Checkbutton(parent, text="Open output folder when done",
                        variable=self.open_done_var).grid(row=6, column=0, columnspan=4, sticky="w")

        self.sound_var = tk.BooleanVar(value=bool(self.cfg.get("play_sound", True)))
        ttk.Checkbutton(parent, text="Play a soft chime when done",
                        variable=self.sound_var).grid(row=7, column=0, columnspan=4, sticky="w")

        ttk.Button(parent, text="Reset to defaults",
                   command=self._reset_settings).grid(row=8, column=0, pady=(18, 0), sticky="w")

    # ---- Voice loading ----
    def _refresh_voices_async(self, force: bool = False) -> None:
        self.voice_combo.configure(values=["Loading voices…"])
        self.voice_var.set("Loading voices…")
        self.voice_btn.configure(state="disabled")
        threading.Thread(target=self._refresh_voices, args=(force,), daemon=True).start()

    def _refresh_voices(self, force: bool) -> None:
        try:
            if force:
                self.vm._catalog = None
            lang = "en" if self.lang_var.get() == "English only" else ""
            voices = self.vm.list_voices(language_filter=lang)
            self._voices = voices
            displays: List[str] = []
            for v in voices:
                mark = "✓  " if self.vm.is_downloaded(v["key"]) else "⬇  "
                displays.append(mark + v["display"])
            self.root.after(0, self._set_voice_list, displays)
        except Exception as e:
            self.root.after(0, self._voice_load_error, str(e))

    def _set_voice_list(self, displays: List[str]) -> None:
        self.voice_combo.configure(values=displays or ["(no voices)"])
        if not displays:
            self.voice_var.set("(no voices)")
            return
        saved = self.cfg.get("voice_key")
        target = 0
        for i, v in enumerate(self._voices):
            if v["key"] == saved:
                target = i
                break
        else:
            for i, v in enumerate(self._voices):
                if self.vm.is_downloaded(v["key"]):
                    target = i
                    break
        self.voice_combo.current(target)
        self._on_voice_change()

    def _voice_load_error(self, msg: str) -> None:
        self.voice_combo.configure(values=["(could not fetch voice list — offline?)"])
        self.voice_var.set("(could not fetch voice list)")
        self.voice_btn.configure(state="disabled")
        self._set_status(f"Voice list error: {msg}")
        messagebox.showwarning(
            APP_NAME,
            f"Could not fetch the voice catalog:\n\n{msg}\n\n"
            "If you've already downloaded voices, they still work — "
            "reconnect and hit the refresh button to update the list.")

    def _current_voice(self) -> Optional[dict]:
        idx = self.voice_combo.current()
        if idx < 0 or idx >= len(self._voices):
            return None
        return self._voices[idx]

    def _on_voice_change(self) -> None:
        v = self._current_voice()
        if not v:
            return
        if self.vm.is_downloaded(v["key"]):
            self.voice_btn.configure(text="✓ Downloaded", state="disabled")
        else:
            self.voice_btn.configure(text="⬇ Download", state="normal")

    def _download_voice_clicked(self) -> None:
        v = self._current_voice()
        if not v or self._busy:
            return
        self._set_busy(True)
        self._cancel = False

        def worker() -> None:
            try:
                self.vm.download_voice(v["key"], progress=self._progress,
                                       cancel=lambda: self._cancel)
                self.root.after(0, self._set_status, f"Downloaded {v['name']}.")
                self.root.after(0, self._refresh_voices_async)
            except InterruptedError:
                self.root.after(0, self._set_status, "Download canceled.")
            except Exception as e:
                self.root.after(0, lambda: messagebox.showerror(APP_NAME, f"Download failed:\n{e}"))
                self.root.after(0, self._set_status, "Download failed.")
            finally:
                self.root.after(0, self._set_busy, False)

        threading.Thread(target=worker, daemon=True).start()

    # ---- File handling ----
    def _open_file_dialog(self) -> None:
        path = filedialog.askopenfilename(
            title="Choose a text file",
            filetypes=[
                ("All supported", "*.txt *.md *.markdown *.pdf *.json *.html *.htm *.rtf *.tex"),
                ("Text", "*.txt *.md *.markdown *.tex"),
                ("PDF", "*.pdf"),
                ("HTML", "*.html *.htm"),
                ("JSON", "*.json"),
                ("All files", "*.*"),
            ],
        )
        if path:
            self._load_file(Path(path))

    def _on_drop(self, event) -> None:
        # tkinterdnd2 delivers a space-separated list with braces around paths
        raw = event.data.strip()
        if raw.startswith("{") and raw.endswith("}"):
            paths = [raw[1:-1]]
        else:
            # Parse possibly-brace-quoted list
            paths = self._parse_dnd_paths(raw)
        for p in paths:
            try:
                self._load_file(Path(p))
                break  # only first file
            except Exception as e:
                messagebox.showerror(APP_NAME, f"Could not load {p}:\n{e}")

    @staticmethod
    def _parse_dnd_paths(s: str) -> List[str]:
        paths: List[str] = []
        buf = ""
        in_brace = False
        for ch in s:
            if ch == "{":
                in_brace = True
                continue
            if ch == "}":
                in_brace = False
                paths.append(buf)
                buf = ""
                continue
            if ch == " " and not in_brace:
                if buf:
                    paths.append(buf)
                    buf = ""
                continue
            buf += ch
        if buf:
            paths.append(buf)
        return paths

    def _load_file(self, path: Path) -> None:
        try:
            txt = extract_text_from_file(path)
        except Exception as e:
            messagebox.showerror(APP_NAME, f"Couldn't read {path.name}:\n{e}")
            return
        self.text.delete("1.0", "end")
        self.text.insert("1.0", txt)
        self._update_counter()
        # Suggest filename from input stem
        self.fname_var.set(path.stem)
        self._set_status(f"Loaded: {path.name}  ({len(txt):,} characters)")

    def _clear_text(self) -> None:
        self.text.delete("1.0", "end")
        self._update_counter()

    def _on_text_modified(self, _e) -> None:
        self.text.edit_modified(False)
        self._update_counter()

    def _update_counter(self) -> None:
        txt = self.text.get("1.0", "end-1c")
        chars = len(txt)
        words = len(re.findall(r"\b\w+\b", txt))
        # Rough estimate: ~155 words per minute at 100% speed
        speed = float(self.speed_var.get()) if hasattr(self, "speed_var") else 1.0
        minutes = words / 155.0 / max(0.01, speed)
        secs = int(minutes * 60)
        if secs < 60:
            dur = f"~{secs}s"
        elif secs < 3600:
            dur = f"~{secs // 60}m {secs % 60}s"
        else:
            dur = f"~{secs // 3600}h {(secs % 3600) // 60}m"
        self.counter_var.set(f"{chars:,} characters  ·  {words:,} words  ·  {dur} audio")

    # ---- Output folder ----
    def _pick_out_dir(self) -> None:
        d = filedialog.askdirectory(initialdir=self.out_dir_var.get() or str(downloads_dir()))
        if d:
            self.out_dir_var.set(d)

    def _open_output_folder(self) -> None:
        p = Path(self.out_dir_var.get() or downloads_dir())
        if not p.exists():
            messagebox.showinfo(APP_NAME, f"Folder does not exist:\n{p}")
            return
        self._open_path(p)

    @staticmethod
    def _open_path(path: Path) -> None:
        try:
            if sys.platform == "win32":
                os.startfile(str(path))  # type: ignore
            elif sys.platform == "darwin":
                subprocess.run(["open", str(path)])
            else:
                subprocess.run(["xdg-open", str(path)])
        except Exception:
            pass

    # ---- Generate ----
    def _generate_clicked(self) -> None:
        if self._busy:
            return
        voice = self._current_voice()
        if not voice:
            messagebox.showwarning(APP_NAME, "Pick a voice first.")
            return
        text = self.text.get("1.0", "end-1c")
        if not text.strip():
            messagebox.showwarning(APP_NAME, "No text to narrate.")
            return
        out_dir = Path(self.out_dir_var.get() or downloads_dir())
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            messagebox.showerror(APP_NAME, f"Can't use output folder:\n{e}")
            return
        fname = self._safe_filename(self.fname_var.get() or "narration")
        fmt = self.fmt_var.get().lower()
        if fmt not in ("mp3", "wav"):
            fmt = "mp3"
        out_path = out_dir / f"{fname}.{fmt}"

        if out_path.exists():
            if not messagebox.askyesno(APP_NAME, f"{out_path.name} exists.  Overwrite?"):
                return

        if not self.vm.is_downloaded(voice["key"]):
            if not messagebox.askyesno(APP_NAME,
                f"Voice '{voice['name']}' isn't downloaded yet.  Download it now?"):
                return

        self._set_busy(True)
        self._cancel = False
        threading.Thread(target=self._generate_worker,
                         args=(voice, text, out_path, fmt), daemon=True).start()

    def _generate_worker(self, voice: dict, text: str, out_path: Path, fmt: str) -> None:
        try:
            if not self.vm.is_downloaded(voice["key"]):
                self._progress("Fetching voice …", 0.0)
                self.vm.download_voice(voice["key"], progress=self._progress,
                                       cancel=lambda: self._cancel)

            self._progress("Loading voice …", 0.0)
            self.engine.ensure_voice(voice["key"])

            if self.normalize_var.get():
                text = TextNormalizer.normalize(text)

            wav_path = out_path if fmt == "wav" else out_path.with_suffix(".wav")

            # Piper's length_scale is a duration multiplier, not a speed
            # multiplier -- it's the inverse of "speed" (higher = slower).
            # The UI speaks in conventional speed terms (lower = slower),
            # so invert here at the boundary.
            speed_mult = max(0.01, float(self.speed_var.get()))
            self.engine.synthesize_to_wav(
                text, wav_path,
                length_scale=1.0 / speed_mult,
                noise_scale=float(self.expr_var.get()),
                noise_w_scale=float(self.cadence_var.get()),
                sentence_silence=float(self.silence_var.get()),
                progress=self._progress,
                cancel=lambda: self._cancel,
            )
            if fmt == "mp3":
                wav_to_mp3(wav_path, out_path,
                           bitrate=int(self.bitrate_var.get()),
                           progress=self._progress,
                           cancel=lambda: self._cancel)
                try:
                    wav_path.unlink()
                except Exception:
                    pass
            self.root.after(0, self._on_done, out_path)
        except InterruptedError:
            self.root.after(0, self._set_status, "Canceled.")
        except Exception as e:
            err = f"{e}\n\n{traceback.format_exc()}"
            self.root.after(0, lambda: messagebox.showerror(APP_NAME, err))
            self.root.after(0, self._set_status, "Error.")
        finally:
            self.root.after(0, self._set_busy, False)

    def _on_done(self, out_path: Path) -> None:
        mb_size = out_path.stat().st_size / 1e6 if out_path.exists() else 0
        self._set_status(f"✓  Saved {out_path.name}  ({mb_size:.1f} MB)")
        self.progress["value"] = 100
        if self.sound_var.get():
            play_done_chime()
        if self.open_done_var.get():
            self._open_path(out_path.parent)

    def _cancel_clicked(self) -> None:
        self._cancel = True
        self._set_status("Canceling…")

    @staticmethod
    def _safe_filename(name: str) -> str:
        name = name.strip() or "narration"
        name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
        return name[:120]

    # ---- Progress / status ----
    def _progress(self, label: str, frac: float) -> None:
        self.root.after(0, self._set_progress, label, frac)

    def _set_progress(self, label: str, frac: float) -> None:
        self.status_var.set(label)
        self.progress["value"] = max(0, min(100, float(frac) * 100))

    def _set_status(self, msg: str) -> None:
        self.status_var.set(msg)

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.gen_btn.configure(state="disabled" if busy else "normal")
        self.cancel_btn.configure(state="normal" if busy else "disabled")
        self.voice_btn.configure(state="disabled" if busy else "normal")
        if not busy:
            self._on_voice_change()
            self.progress["value"] = 0

    # ---- Misc ----
    def _reset_settings(self) -> None:
        self.speed_var.set(0.25)
        self.expr_var.set(0.667)
        self.cadence_var.set(0.8)
        self.silence_var.set(0.4)
        self.bitrate_var.set(192)
        self.normalize_var.set(True)
        self.open_done_var.set(True)
        self.sound_var.set(True)

    def _on_close(self) -> None:
        try:
            self.cfg.update({
                "voice_key": (self._current_voice() or {}).get("key"),
                "lang_filter": self.lang_var.get(),
                "out_dir": self.out_dir_var.get(),
                "fname": self.fname_var.get(),
                "fmt": self.fmt_var.get(),
                "speed": float(self.speed_var.get()),
                "expression": float(self.expr_var.get()),
                "cadence": float(self.cadence_var.get()),
                "silence": float(self.silence_var.get()),
                "bitrate": int(self.bitrate_var.get()),
                "normalize": bool(self.normalize_var.get()),
                "open_done": bool(self.open_done_var.get()),
                "play_sound": bool(self.sound_var.get()),
                "win_w": self.root.winfo_width(),
                "win_h": self.root.winfo_height(),
            })
            save_config(self.cfg)
        finally:
            self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


# ============================================================
# 8. Main
# ============================================================
def main() -> None:
    try:
        App().run()
    except Exception:
        tb = traceback.format_exc()
        try:
            import tkinter.messagebox as mb
            mb.showerror(APP_NAME, f"Fatal error:\n\n{tb}")
        except Exception:
            sys.stderr.write(tb)
        sys.exit(1)


if __name__ == "__main__":
    main()
