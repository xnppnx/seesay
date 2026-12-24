#!/usr/bin/env python3
"""SeeSay Voice-2 speech: resident Paradee-zh v2.0.0 server + drop-in client.

Architecture (project book 8.9.2c, decision A):
  A detached, long-lived server loads `libparadee_ffi.so` once (~6 ms open) via
  `paradee_native.py` (stdlib ctypes only, Apache-2.0, 0 Python deps / 0 ORT /
  0 GPL) and serves short-lived pipeline clients over 127.0.0.1 loopback with a
  per-launch random token (port file 0600 in $SEESAY_DATA_DIR). This keeps the
  UI main process clean and the engine in its own process (8.9.2b), while
  avoiding repeated model load on every photo.

Client CLI matches `seesay_speak.py`: `seesay_tts_speak.py TEXT [zh|en]` -> writes
`$SEESAY_SPEECH_WAV` (or $XDG_DATA_HOME/seesay/speech.wav) and plays it with the
same aplay/paplay fallback list. Any failure returns non-zero so
`seesay_pipeline.py` falls back to the espeak-ng path (never silent).

Environment:
  SEESAY_PARADEE_LIB      explicit path to libparadee_ffi.so
  SEESAY_PARADEE_DIR      asset dir (default /usr/share/seesay/paradee)
  SEESAY_PARADEE_MODEL    override paradee_v12.p8m path
  SEESAY_PARADEE_G2P      override paradee_g2p.bin path
  SEESAY_TTS_PORT_FILE    override port/token file path
  SEESAY_TTS_TIMEOUT      server request timeout seconds (default 20)
  SEESAY_SPEECH_WAV       output WAV path
"""
from __future__ import annotations

import base64
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path

RUNTIME_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(RUNTIME_DIR))
import paradee_native  # noqa: E402

PARADEE_DIR = Path(os.environ.get("SEESAY_PARADEE_DIR", "/usr/share/seesay/paradee"))
MODEL_PATH = Path(os.environ.get("SEESAY_PARADEE_MODEL", str(PARADEE_DIR / "paradee_v12.p8m")))
G2P_PATH = Path(os.environ.get("SEESAY_PARADEE_G2P", str(PARADEE_DIR / "paradee_g2p.bin")))
PORT_FILE = Path(os.environ.get("SEESAY_TTS_PORT_FILE", ""))
TIMEOUT = float(os.environ.get("SEESAY_TTS_TIMEOUT", "20"))
START_TIMEOUT = 3.0

# Chinese Paradee G2P maps '+' inside key combos (Ctrl+Y, Alt+Enter) to an
# out-of-vocab token. Normalize to the spoken word "加" before synthesis;
# verified locally (0 DroppedItem). English voice reads '+' natively.
_KEY_COMBO_RE = re.compile(
    r"(?i)\b(?:Ctrl|Alt|Shift|Win|Windows|Cmd|Command|Meta)"
    r"(?:\s*\+\s*[A-Za-z0-9]+)+"
)


def _data_dir() -> Path:
    if os.environ.get("SEESAY_DATA_DIR"):
        return Path(os.environ["SEESAY_DATA_DIR"])
    xdg = os.environ.get("XDG_DATA_HOME")
    home = os.environ.get("HOME") or str(Path.home())
    return (Path(xdg) if xdg else Path(home) / ".local" / "share") / "seesay"


DATA_DIR = _data_dir()
if not PORT_FILE:
    PORT_FILE = DATA_DIR / "tts_port.txt"
WAV_PATH = os.environ.get("SEESAY_SPEECH_WAV", str(DATA_DIR / "speech.wav"))
LOG_PATH = DATA_DIR / "tts_server.log"


def normalize_text(text: str, voice: str) -> str:
    """Make key combos readable by the Chinese G2P; leave English untouched."""
    if voice.startswith("zh") and "+" in text:
        return _KEY_COMBO_RE.sub(lambda m: m.group(0).replace("+", " 加 "), text)
    return text


def resolve_lib() -> str | None:
    candidates = []
    if os.environ.get("SEESAY_PARADEE_LIB"):
        candidates.append(os.environ["SEESAY_PARADEE_LIB"])
    candidates += [
        str(PARADEE_DIR / "libparadee_ffi.so"),
        "/usr/share/seesay/payload/bin/libparadee_ffi.so",
        str(RUNTIME_DIR / "paradee" / "libparadee_ffi.so"),
    ]
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    return None


def has_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


def _log(msg: str) -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except OSError:
        pass


def _read_port_file() -> tuple[int, str] | None:
    try:
        port_s, token = PORT_FILE.read_text(encoding="utf-8").strip().split("\n", 1)
        return int(port_s), token
    except (OSError, ValueError):
        return None


def _write_port_file(port: int, token: str) -> None:
    tmp = f"{PORT_FILE}.tmp.{os.getpid()}"
    Path(tmp).write_text(f"{port}\n{token}\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, PORT_FILE)


def run_server() -> int:
    lib_path = resolve_lib()
    if not lib_path:
        _log("server: libparadee_ffi.so not found; not starting")
        return 1
    if not MODEL_PATH.is_file() or not G2P_PATH.is_file():
        _log(f"server: missing model/g2p: {MODEL_PATH} / {G2P_PATH}")
        return 1

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tts = paradee_native.ParadeeNative(
        str(MODEL_PATH), str(G2P_PATH), lib_path=lib_path, b1=True, tolerant=True
    )
    token = secrets.token_hex(16)
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    port = srv.getsockname()[1]
    _write_port_file(port, token)
    _log(f"server: ready port={port} lib={lib_path} voices={tts.voices}")

    try:
        while True:
            conn, addr = srv.accept()
            with conn:
                conn.settimeout(TIMEOUT)
                buf = bytearray()
                try:
                    while len(buf) < 65536:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        buf.extend(chunk)
                        if b"\n" in chunk:
                            break
                except socket.timeout:
                    continue
                if not buf:
                    continue  # health-check connection closed without a request
                try:
                    req = json.loads(bytes(buf).decode("utf-8"))
                    if req.get("token") != token:
                        raise PermissionError("bad token")
                    if req.get("cmd") == "shutdown":
                        resp = {"ok": True}
                        try:
                            conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
                        except OSError:
                            pass
                        break
                    text = str(req.get("text", "")).strip()
                    voice = str(req.get("voice", "zh"))
                    speed = float(req.get("speed", 1.0))
                    out = req.get("out")
                    if not text:
                        raise ValueError("empty text")
                    wav = tts.synth_wav_bytes(
                        normalize_text(text, voice), voice=voice, speed=speed,
                        b1=True, tolerant=True,
                    )
                    if len(wav) < 44:
                        raise RuntimeError("empty WAV from paradee")
                    if out:
                        tmp = f"{out}.tmp.{os.getpid()}"
                        Path(tmp).write_bytes(wav)
                        os.replace(tmp, out)
                        resp = {"ok": True, "dropped": tts.last_dropped}
                    else:
                        resp = {"ok": True, "wav_b64": base64.b64encode(wav).decode("ascii"),
                                "dropped": tts.last_dropped}
                except Exception as exc:  # noqa: BLE001 - keep server alive
                    _log(f"server: synth error: {exc}")
                    resp = {"ok": False, "error": str(exc)}
                try:
                    conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
                except OSError:
                    pass
    finally:
        tts.close()
        srv.close()
        PORT_FILE.unlink(missing_ok=True)
        _log("server: stopped")
    return 0


def _connect() -> socket.socket | None:
    info = _read_port_file()
    if info is None:
        return None
    port, _ = info
    try:
        s = socket.create_connection(("127.0.0.1", port), timeout=TIMEOUT)
        return s
    except OSError:
        return None


def _start_server() -> bool:
    if not resolve_lib():
        return False
    s = _connect()
    if s is not None:
        s.close()
        return True
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        log_f = LOG_PATH.open("a", encoding="utf-8")
        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--server"],
            stdin=subprocess.DEVNULL, stdout=log_f, stderr=subprocess.STDOUT,
            start_new_session=True, close_fds=True,
        )
        log_f.close()
    except Exception as exc:  # noqa: BLE001
        _log(f"client: failed to spawn server: {exc}")
        return False
    deadline = time.monotonic() + START_TIMEOUT
    while time.monotonic() < deadline:
        s = _connect()
        if s is not None:
            s.close()
            return True
        time.sleep(0.05)
    _log("client: server did not become ready")
    return False


def _request(req: dict) -> dict | None:
    info = _read_port_file()
    if info is None:
        return None
    _, token = info
    s = _connect()
    if s is None:
        return None
    try:
        req = dict(req)
        req["token"] = token
        s.sendall((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
        buf = bytearray()
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf.extend(chunk)
            if b"\n" in chunk:
                break
        return json.loads(bytes(buf).decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        _log(f"client: request failed: {exc}")
        return None
    finally:
        s.close()


def synth_to_wav(text: str, voice: str, out_path: str) -> bool:
    """Ask resident server to synthesize text into out_path. Restart once on error."""
    if not _start_server():
        return False
    req = {"text": text, "voice": voice, "out": out_path}
    resp = _request(req)
    if resp and resp.get("ok"):
        return os.path.isfile(out_path) and os.path.getsize(out_path) >= 44
    # Stale/unhealthy server: clear port file, restart once, retry.
    PORT_FILE.unlink(missing_ok=True)
    if not _start_server():
        return False
    resp = _request(req)
    return bool(resp and resp.get("ok")
                and os.path.isfile(out_path) and os.path.getsize(out_path) >= 44)


def play_wav(wav_path: str) -> bool:
    players = [
        ["aplay", "-q", wav_path],
        ["paplay", wav_path],
        ["aplay", "-q", "-D", "plughw:1,0", wav_path],
    ]
    for player in players:
        try:
            subprocess.run(player, check=True, timeout=30,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            print(f"[tts] played via {player[0]}", file=sys.stderr)
            return True
        except FileNotFoundError:
            continue
        except Exception:
            continue
    print("[tts] no audio player worked", file=sys.stderr)
    return False


def main() -> int:
    if "--server" in sys.argv[1:]:
        return run_server()
    if len(sys.argv) < 2:
        print("usage: seesay_tts_speak.py TEXT [zh|en]", file=sys.stderr)
        return 2
    text = (sys.argv[1] or "").strip()
    if not text:
        return 0
    voice = sys.argv[2] if len(sys.argv) > 2 else ("zh" if has_cjk(text) else "en")
    Path(WAV_PATH).parent.mkdir(parents=True, exist_ok=True)
    if not synth_to_wav(text, voice, WAV_PATH):
        print("[tts] paradee synthesis failed", file=sys.stderr)
        return 1
    play_wav(WAV_PATH)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
