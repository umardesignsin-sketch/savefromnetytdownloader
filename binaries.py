"""Locate the external programs the extractors run.

On Vercel there is no apt and no PATH entry for pip-installed console
scripts, so the programs come from Python packages:

- yt-dlp and gallery-dl run as `python -m ...` with this process's sys.path;
- ffmpeg comes from the imageio-ffmpeg wheel;
- YouTube's JavaScript challenge runs in Deno from the `deno` wheel
  (Node is used instead when it is on PATH, as on a developer machine).

A function's own files are read-only. A binary that lost its executable bit
while the bundle was built (the deno wheel ships its binary as 0644) is run
through the dynamic loader by a small wrapper script in /tmp; only if that
fails is the binary itself copied to /tmp, where space is better left to
downloads.
"""

import glob
import logging
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading

_lock = threading.Lock()
_cache = {}
_BIN_DIR = os.path.join(tempfile.gettempdir(), "sfn-bin")
_LOADER = "/lib64/ld-linux-x86-64.so.2"


def _runs(command, version_flag):
    try:
        return subprocess.run([command, version_flag], capture_output=True, timeout=30, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _loader_wrapper(path, target, version_flag):
    """Write a script that starts a non-executable ELF binary through ld.so."""
    if not os.path.isfile(_LOADER):
        return None
    partial = target + ".part"
    with open(partial, "w", encoding="utf-8") as script:
        script.write(f'#!/bin/sh\nexec {_LOADER} {shlex.quote(path)} "$@"\n')
    os.chmod(partial, 0o755)
    os.replace(partial, target)
    return target if _runs(target, version_flag) else None


def _executable(path, name, version_flag="--version"):
    """Return a path that runs `path`, or None."""
    if not path or not os.path.isfile(path):
        return None
    if os.access(path, os.X_OK):
        return path
    try:
        os.makedirs(_BIN_DIR, exist_ok=True)
        target = os.path.join(_BIN_DIR, name)
        wrapper = _loader_wrapper(path, target, version_flag)
        if wrapper:
            return wrapper
        logging.warning("Running %s through the loader failed; copying it to %s", name, _BIN_DIR)
        if not os.path.isfile(target) or os.path.getsize(target) != os.path.getsize(path):
            partial = target + ".part"
            shutil.copyfile(path, partial)
            os.chmod(partial, os.stat(partial).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            os.replace(partial, target)
        return target
    except OSError:
        logging.exception("Could not make %s executable", name)
        return None


def _resolve(name, finder):
    with _lock:
        if name not in _cache:
            try:
                _cache[name] = finder()
            except Exception:  # noqa: BLE001 - a missing optional program is reported, not raised
                logging.exception("Could not locate %s", name)
                _cache[name] = None
        return _cache[name]


def _find_ffmpeg():
    configured = os.environ.get("FFMPEG_PATH")
    if configured:
        return _executable(configured, "ffmpeg", "-version")
    on_path = shutil.which("ffmpeg")
    if on_path:
        return on_path
    try:
        import imageio_ffmpeg
    except ImportError:
        return None
    folder = os.path.join(os.path.dirname(imageio_ffmpeg.__file__), "binaries")
    candidates = [p for p in glob.glob(os.path.join(folder, "ffmpeg*")) if not p.endswith(".py")]
    return _executable(candidates[0], "ffmpeg", "-version") if candidates else None


def _find_deno():
    on_path = shutil.which("deno")
    if on_path:
        return on_path
    try:
        from deno import find_deno_bin
        return _executable(find_deno_bin(), "deno")
    except (ImportError, FileNotFoundError):
        return None


def ffmpeg():
    """Absolute path to an ffmpeg binary, or None."""
    return _resolve("ffmpeg", _find_ffmpeg)


def js_runtime():
    """(name, path) of the JavaScript runtime yt-dlp should use, or None."""
    def find():
        node = shutil.which("node")
        if node:
            return ("node", node)
        deno = _find_deno()
        return ("deno", deno) if deno else None
    return _resolve("js_runtime", find)


def python_module(module):
    """Command prefix that runs a module from the installed dependencies."""
    return [sys.executable, "-m", module]


def ytdlp():
    """Command prefix for yt-dlp; YTDLP_BIN overrides it (e.g. a standalone binary)."""
    configured = os.environ.get("YTDLP_BIN")
    return [configured] if configured else python_module("yt_dlp")


def gallery_dl():
    return python_module("gallery_dl")


def ytdlp_tool_args():
    """Arguments that point yt-dlp at ffmpeg and a JavaScript runtime."""
    args = []
    runtime = js_runtime()
    if runtime:
        name, path = runtime
        args += ["--js-runtimes", f"{name}:{path}"]
    location = ffmpeg()
    if location:
        args += ["--ffmpeg-location", location]
    return args


def subprocess_env():
    """Environment for child processes: same packages, programs on PATH."""
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(path for path in sys.path if path)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    folders = []
    for path in (ffmpeg(), (js_runtime() or (None, None))[1]):
        if path:
            folders.append(os.path.dirname(path))
    if folders:
        env["PATH"] = os.pathsep.join([*dict.fromkeys(folders), env.get("PATH", "")])
    return env


def status():
    """What /healthz reports about the programs."""
    runtime = js_runtime()
    return {"ffmpeg": bool(ffmpeg()), "js_runtime": runtime[0] if runtime else None}
