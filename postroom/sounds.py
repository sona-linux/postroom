"""Postroom's sounds. The new-mail chime is generated here, so it is Postroom's own: three
soft bell notes rising (E, G, C). Played with PipeWire, PulseAudio or ALSA, whichever is
available, without blocking the app.
"""
from __future__ import annotations

import math
import shutil
import struct
import subprocess
import wave
from pathlib import Path

from .config import cache_dir

RATE = 44100
VERSION = 1  # bump to regenerate the file after changing the sound
PLAYERS = (["pw-play"], ["paplay"], ["aplay", "-q"])


def _bell(freq: float, length: float, volume: float) -> list[float]:
    """A bell-like note: a sine with an inharmonic partial, struck and decaying."""
    n = int(RATE * length)
    out = []
    for i in range(n):
        t = i / RATE
        attack = min(1.0, t / 0.004)
        env = attack * math.exp(-t * 6.5)
        s = (math.sin(2 * math.pi * freq * t)
             + 0.35 * math.sin(2 * math.pi * freq * 2.76 * t) * math.exp(-t * 9)
             + 0.15 * math.sin(2 * math.pi * freq * 5.4 * t) * math.exp(-t * 14))
        out.append(volume * env * s / 1.5)
    return out


def new_mail_samples() -> list[float]:
    notes = [(1318.5, 0.0), (1568.0, 0.11), (2093.0, 0.22)]  # E6, G6, C7
    total = int(RATE * 0.9)
    buf = [0.0] * total
    for freq, start in notes:
        off = int(RATE * start)
        for i, v in enumerate(_bell(freq, 0.65, 0.32)):
            if off + i < total:
                buf[off + i] += v
    fade = int(RATE * 0.05)
    for i in range(fade):  # no click at the end
        buf[total - fade + i] *= 1 - i / fade
    return buf


def write_wav(path: Path, samples: list[float]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with wave.open(str(tmp), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(b"".join(struct.pack("<h", int(max(-1.0, min(1.0, s)) * 32767))
                               for s in samples))
    tmp.replace(path)


def new_mail_path() -> Path:
    path = cache_dir() / f"new-mail-v{VERSION}.wav"
    if not path.exists():
        write_wav(path, new_mail_samples())
    return path


def player() -> list[str] | None:
    return next((p for p in PLAYERS if shutil.which(p[0])), None)


def play_new_mail() -> bool:
    """Start the chime and return at once. False if there is no way to play it."""
    return play_sound_file(new_mail_path()) is not None


_preview_proc: subprocess.Popen | None = None


def validate_sound_file(path: str | Path) -> str | None:
    """Return an accessible error message if `path` is missing or not a valid WAV/audio file."""
    p = Path(path).expanduser()
    if not p.is_file():
        return f"Sound file not found: {p}"
    if p.suffix.lower() == ".wav":
        try:
            with wave.open(str(p), "rb") as w:
                if w.getnframes() < 0 or w.getframerate() <= 0:
                    return f"Invalid WAV audio file: {p}"
        except (wave.Error, EOFError, OSError) as e:
            return f"Could not read WAV sound file ({e}): {p}"
    return None


def play_sound_file(path: str | Path | None = None) -> subprocess.Popen | None:
    """Play a chosen sound file (or built-in chime when empty/None) asynchronously."""
    target = new_mail_path() if not path else Path(path).expanduser()
    if not target.is_file():
        return None
    cmd = player()
    if cmd is None:
        return None
    try:
        return subprocess.Popen(cmd + [str(target)], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)
    except OSError:
        return None


def start_preview(path: str | Path | None = None) -> tuple[bool, str]:
    """Start previewing a sound, stopping any previous preview."""
    global _preview_proc
    stop_preview()
    if path:
        err = validate_sound_file(path)
        if err:
            return False, err
    proc = play_sound_file(path)
    if proc is None:
        return False, "No audio player (pw-play, paplay, or aplay) is available on this system."
    _preview_proc = proc
    return True, "Playing sound preview."


def stop_preview() -> bool:
    """Stop any currently playing sound preview."""
    global _preview_proc
    proc, _preview_proc = _preview_proc, None
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
            return True
        except OSError:
            pass
    return False
