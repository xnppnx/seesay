#!/usr/bin/env python3
"""SeeSay unified TTS entry: resident suxin-light server + client (GPL isolation).

The suxin model costs ~15s to load on the Cortex-A53, so it MUST stay resident:
one server process loads it once, then serves synthesis requests over a local
Unix socket. Every announcement calls this script in CLIENT mode (short-lived),
which forwards the text to the server and plays the returned wav.

Why a separate process (not imported into the pipeline):
  - suxin weights + inference code are MIT; espeak-ng (GPL) is used ONLY for
    English phonemization inside the espeak-ng-data files installed by apt.
    Keeping TTS in its own process preserves the existing GPL isolation
    precedent (project book 8.7 / 8.9.4): the app never links GPL code.
  - Memory: the resident process is isolated and can be stopped independently.

Usage:
  seesay_tts_speak.py --server          # run the resident server (long-lived)
  seesay_tts_speak.py TEXT [en|cmn]     # client: synthesize + play, blocking
  seesay_tts_speak.py --stop            # ask the resident server to exit

Exit codes (client): 0 OK, 2 usage, 3 TTS disabled by config, 1 failure
(pipeline falls back to the legacy espeak-ng path on any non-zero exit).

Environment:
  SEESAY_TTS            suxin|espeak  (default suxin; espeak -> exit 3 so the
                        pipeline uses its legacy path without trying a server)
  SEESAY_TTS_MODEL_DIR  model dir (default /usr/share/seesay/models/suxin)
  SEESAY_TTS_SOCKET     unix socket path (default <data dir>/tts.sock)
  SEESAY_TTS_RUNTIME    suxin python package dir (default <share>/seesay/runtime/tts)
  SEESAY_TTS_ESPEAK_DATA  explicit espeak-ng-data dir (default: auto-detect)
  SEESAY_SPEECH_WAV     output wav path (default <data dir>/speech.wav)
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

RUNTIME_DIR = Path(__file__).resolve().parent


def _data_dir() -> Path:
    if os.environ.get("SEESAY_DATA_DIR"):
        return Path(os.environ["SEESAY_DATA_DIR"])
    xdg = os.environ.get("XDG_DATA_HOME")
    home = os.environ.get("HOME") or str(Path.home())
    base = Path(xdg) if xdg else Path(home) / ".local" / "share"
    return base / "seesay"


DATA_DIR = _data_dir()
DATA_DIR.mkdir(parents=True, exist_ok=True)


def _conf_value(key: str) -> str | None:
    """Read a KEY=value line from /etc/seesay.conf (read-only factory default)."""
    try:
        for line in Path("/etc/seesay.conf").read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith(("#", "[", ";")) and "=" in line:
                k, v = line.split("=", 1)
                if k.strip() == key:
                    return v.strip()
    except OSError:
        pass
    return None


def tts_enabled() -> bool:
    """env wins over /etc conf; default suxin."""
    sel = os.environ.get("SEESAY_TTS") or _conf_value("tts_engine") or "suxin"
    return sel.strip().lower() != "espeak"


def socket_path() -> Path:
    return Path(os.environ.get("SEESAY_TTS_SOCKET", str(DATA_DIR / "tts.sock")))


def model_dir() -> Path:
    return Path(os.environ.get("SEESAY_TTS_MODEL_DIR", "/usr/share/seesay/models/suxin"))


def runtime_pkg_dir() -> Path:
    return Path(os.environ.get("SEESAY_TTS_RUNTIME", str(RUNTIME_DIR / "tts")))


def wav_path() -> Path:
    return Path(os.environ.get("SEESAY_SPEECH_WAV", str(DATA_DIR / "speech.wav")))


# ---------------------------------------------------------------------------
# Client side
# ---------------------------------------------------------------------------
def play_wav(path: Path) -> bool:
    for player in (["aplay", "-q", str(path)], ["paplay", str(path)],
                   ["aplay", "-q", "-D", "plughw:1,0", str(path)]):
        try:
            subprocess.run(player, check=True, timeout=30,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        except FileNotFoundError:
            continue
        except Exception:  # noqa: BLE001
            continue
    return False


def client(text: str) -> int:
    sp = socket_path()
    if not sp.exists():
        print("[tts-client] server socket absent", file=sys.stderr)
        return 1
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(70)
            s.connect(str(sp))
            s.sendall(json.dumps({"text": text}, ensure_ascii=False).encode("utf-8") + b"\n")
            buf = b""
            while b"\n" not in buf:
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
    except Exception as exc:  # noqa: BLE001
        print(f"[tts-client] server error: {exc}", file=sys.stderr)
        return 1

    line = buf.split(b"\n", 1)[0]
    try:
        reply = json.loads(line.decode("utf-8"))
    except Exception:  # noqa: BLE001
        print("[tts-client] bad server reply", file=sys.stderr)
        return 1
    if not reply.get("ok"):
        print(f"[tts-client] synth failed: {reply.get('error')}", file=sys.stderr)
        return 1

    out = Path(reply.get("wav", str(wav_path())))
    if not out.is_file() or out.stat().st_size < 44:
        print("[tts-client] wav not produced", file=sys.stderr)
        return 1
    # Wav exists even if no player works: still success so replay can retry.
    play_wav(out)
    return 0


# ---------------------------------------------------------------------------
# Server side (resident)
# ---------------------------------------------------------------------------
def server() -> int:
    pkg = runtime_pkg_dir()
    if str(pkg) not in sys.path:
        sys.path.insert(0, str(pkg))
    try:
        from suxin_tts.synthesizer import SuxinTTS, SuxinTTSConfig
    except Exception as exc:  # noqa: BLE001
        print(f"[tts-server] import suxin failed: {exc}", file=sys.stderr)
        return 1

    espeak_dir = os.environ.get("SEESAY_TTS_ESPEAK_DATA")
    cfg = SuxinTTSConfig(
        model_dir=str(model_dir()),
        model_file="zh_en-suxin-light.int8-excldec.onnx",
        noise_scale=0.0,
        noise_w=0.0,
        pad_mode="group",
        use_lang_tags=False,
        intra_op_num_threads=4,
        inter_op_num_threads=1,
        espeak_data_dir=espeak_dir or None,
    )
    t = time.time()
    try:
        tts = SuxinTTS(cfg)
        tts.load()
    except Exception as exc:  # noqa: BLE001
        print(f"[tts-server] load failed: {exc}", file=sys.stderr)
        return 1
    print(f"[tts-server] loaded in {time.time() - t:.1f}s", file=sys.stderr)

    sp = socket_path()
    try:
        sp.unlink(missing_ok=True)
    except OSError:
        pass
    sp.parent.mkdir(parents=True, exist_ok=True)

    out = wav_path()
    import numpy as np

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as srv:
        srv.bind(str(sp))
        srv.listen(4)
        print(f"[tts-server] listening on {sp}", file=sys.stderr)
        while True:
            try:
                conn, _ = srv.accept()
            except KeyboardInterrupt:
                break
            with conn:
                conn.settimeout(70)
                buf = b""
                try:
                    while b"\n" not in buf:
                        chunk = conn.recv(65536)
                        if not chunk:
                            break
                        buf += chunk
                    req = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
                except Exception as exc:  # noqa: BLE001
                    conn.sendall(json.dumps({"ok": False, "error": str(exc)}).encode() + b"\n")
                    continue

                text = req.get("text", "")
                if text == "__STOP__":
                    conn.sendall(json.dumps({"ok": True, "wav": ""}).encode() + b"\n")
                    try:
                        sp.unlink(missing_ok=True)
                    except OSError:
                        pass
                    return 0

                try:
                    audio = tts.synthesize(text)
                    pcm = (np.clip(audio, -1, 1) * 32767).astype(np.int16)
                    import wave
                    with wave.open(str(out), "wb") as w:
                        w.setnchannels(1)
                        w.setsampwidth(2)
                        w.setframerate(tts.sample_rate)
                        w.writeframes(pcm.tobytes())
                    conn.sendall(json.dumps({"ok": True, "wav": str(out)}).encode() + b"\n")
                except Exception as exc:  # noqa: BLE001
                    conn.sendall(json.dumps({"ok": False, "error": str(exc)}).encode() + b"\n")

    try:
        sp.unlink(missing_ok=True)
    except OSError:
        pass
    return 0


def stop_server() -> int:
    sp = socket_path()
    if not sp.exists():
        return 0
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(5)
            s.connect(str(sp))
            s.sendall(json.dumps({"text": "__STOP__"}).encode() + b"\n")
            s.recv(4096)
    except Exception:  # noqa: BLE001
        pass
    return 0


def main() -> int:
    args = sys.argv[1:]
    if args and args[0] == "--server":
        return server()
    if args and args[0] == "--stop":
        return stop_server()
    if not args or not args[0].strip():
        print("usage: seesay_tts_speak.py [--server|--stop|TEXT [en|cmn]]", file=sys.stderr)
        return 2
    if not tts_enabled():
        return 3  # config says espeak -> pipeline's legacy path takes over
    return client(args[0])


if __name__ == "__main__":
    raise SystemExit(main())
