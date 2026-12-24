"""paradee_native.py -- Zero-dependency Python wrapper for Paradee-8M v2.0 native C ABI.

Uses Python standard library (`ctypes`, `array`, `json`, `os`, `sys`) ONLY:
  - 0 onnxruntime, 0 numpy (optional), 0 torch, 0 misaki, 0 spacy, 0 espeak-ng, 0 GPL.
  - Same user-facing ergonomics as `scripts/paradee_zh.py::ParadeeZhEn`:
      tts = ParadeeNative(model_path, g2p_path)
      pcm = tts("帮我 check 一下 latency。", voice="zh")
      tts.to_wav("帮我 check 一下 latency。", "out.wav", voice="zh")
      pcm, words = tts.with_timestamps("今天天气真好。", voice="zh")
"""
from __future__ import annotations

import array
import ctypes
import json
import os
import sys

__version__ = "2.0.0"

FLAG_NO_PRENORM = 1 << 0
FLAG_READING_REV = 1 << 1
FLAG_B1 = 1 << 2
FLAG_TOLERANT = 1 << 3


def _default_lib_path() -> str:
    env = os.environ.get("PARADEE_NATIVE_LIB")
    if env and os.path.exists(env):
        return env
    here = os.path.dirname(os.path.abspath(__file__))
    root = os.path.dirname(here)
    if sys.platform == "darwin":
        fname = "libparadee_ffi.dylib"
    elif sys.platform == "win32":
        fname = "paradee_ffi.dll"
    else:
        fname = "libparadee_ffi.so"
    cand = os.path.join(root, "native", "target", "release", fname)
    if os.path.exists(cand):
        return cand
    raise FileNotFoundError(
        f"Native library {fname} not found at {cand}; build with `cd native && cargo build --release` "
        "or set PARADEE_NATIVE_LIB."
    )


def _load_lib(lib_path: str | None = None) -> ctypes.CDLL:
    lib = ctypes.CDLL(lib_path or _default_lib_path())
    c_void_p = ctypes.c_void_p
    c_char_p = ctypes.c_char_p
    c_float = ctypes.c_float
    c_int32 = ctypes.c_int32
    c_uint32 = ctypes.c_uint32
    c_size_t = ctypes.c_size_t
    c_float_p = ctypes.POINTER(c_float)
    c_uint8_p = ctypes.POINTER(ctypes.c_uint8)

    lib.paradee_sample_rate.argtypes = []
    lib.paradee_sample_rate.restype = c_int32

    lib.paradee_open.argtypes = [c_char_p, c_char_p]
    lib.paradee_open.restype = c_void_p

    lib.paradee_close.argtypes = [c_void_p]
    lib.paradee_close.restype = None

    lib.paradee_voices_json.argtypes = [c_void_p]
    lib.paradee_voices_json.restype = c_void_p

    lib.paradee_phonemize.argtypes = [c_void_p, c_char_p, c_char_p, c_uint32, ctypes.POINTER(c_void_p)]
    lib.paradee_phonemize.restype = c_void_p

    lib.paradee_synth_pcm.argtypes = [
        c_void_p, c_char_p, c_char_p, c_float, c_uint32,
        ctypes.POINTER(c_float_p), ctypes.POINTER(c_size_t),
        ctypes.POINTER(c_void_p), ctypes.POINTER(c_void_p),
    ]
    lib.paradee_synth_pcm.restype = c_int32

    lib.paradee_synth_wav.argtypes = [
        c_void_p, c_char_p, c_char_p, c_float, c_uint32,
        ctypes.POINTER(c_uint8_p), ctypes.POINTER(c_size_t),
        ctypes.POINTER(c_void_p),
    ]
    lib.paradee_synth_wav.restype = c_int32

    lib.paradee_synth_phonemes.argtypes = [
        c_void_p, c_char_p, c_char_p, c_float,
        ctypes.POINTER(c_float_p), ctypes.POINTER(c_size_t),
    ]
    lib.paradee_synth_phonemes.restype = c_int32

    lib.paradee_free_f32.argtypes = [c_float_p, c_size_t]
    lib.paradee_free_f32.restype = None

    lib.paradee_free_u8.argtypes = [c_uint8_p, c_size_t]
    lib.paradee_free_u8.restype = None

    lib.paradee_free_str.argtypes = [c_void_p]
    lib.paradee_free_str.restype = None

    lib.paradee_last_error.argtypes = []
    lib.paradee_last_error.restype = c_char_p
    return lib


class ParadeeNative:
    """Zero-dependency bilingual Mandarin + English TTS backed by `libparadee_ffi`."""

    def __init__(
        self,
        model_path: str,
        g2p_path: str,
        *,
        lib_path: str | None = None,
        prenorm: bool = True,
        reading_rev: bool | None = None,
        b1: bool | None = None,
        tolerant: bool | None = None,
    ):
        self._lib = _load_lib(lib_path)
        self._handle = self._lib.paradee_open(
            os.fsencode(model_path), os.fsencode(g2p_path)
        )
        if not self._handle:
            raise RuntimeError(f"paradee_open failed: {self._last_error()}")
        self.sample_rate: int = int(self._lib.paradee_sample_rate())
        self.prenorm = prenorm
        self.reading_rev = (
            os.environ.get("PARADEE_ZH_READING_REV") == "1"
            if reading_rev is None
            else bool(reading_rev)
        )
        self.b1 = (
            os.environ.get("PARADEE_B1") == "1" if b1 is None else bool(b1)
        )
        self.tolerant = (
            os.environ.get("PARADEE_ZH_TOLERANT") == "1"
            if tolerant is None
            else bool(tolerant)
        )
        self.last_dropped: list[dict] = []
        vptr = self._lib.paradee_voices_json(self._handle)
        if not vptr:
            raise RuntimeError(f"paradee_voices_json failed: {self._last_error()}")
        try:
            self.voices: list[str] = json.loads(ctypes.string_at(vptr).decode("utf-8"))
        finally:
            self._lib.paradee_free_str(vptr)

    def _last_error(self) -> str:
        raw = self._lib.paradee_last_error()
        return raw.decode("utf-8", errors="replace") if raw else "unknown error"

    def _flags(self, *, prenorm=None, reading_rev=None, b1=None, tolerant=None) -> int:
        f = 0
        if not (self.prenorm if prenorm is None else prenorm):
            f |= FLAG_NO_PRENORM
        if self.reading_rev if reading_rev is None else reading_rev:
            f |= FLAG_READING_REV
        if self.b1 if b1 is None else b1:
            f |= FLAG_B1
        if self.tolerant if tolerant is None else tolerant:
            f |= FLAG_TOLERANT
        return f

    def close(self) -> None:
        if getattr(self, "_handle", None):
            self._lib.paradee_close(self._handle)
            self._handle = None

    def __del__(self):
        self.close()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def phonemize(
        self,
        text: str,
        voice: str = "zh",
        *,
        prenorm: bool | None = None,
        reading_rev: bool | None = None,
        b1: bool | None = None,
        tolerant: bool | None = None,
    ) -> str:
        flags = self._flags(prenorm=prenorm, reading_rev=reading_rev, b1=b1, tolerant=tolerant)
        drop_ptr = ctypes.c_void_p()
        ptr = self._lib.paradee_phonemize(
            self._handle,
            text.encode("utf-8"),
            voice.encode("utf-8"),
            flags,
            ctypes.byref(drop_ptr),
        )
        if not ptr:
            raise RuntimeError(f"paradee_phonemize failed: {self._last_error()}")
        try:
            ps = ctypes.string_at(ptr).decode("utf-8")
        finally:
            self._lib.paradee_free_str(ptr)
        if drop_ptr.value:
            try:
                self.last_dropped = json.loads(ctypes.string_at(drop_ptr.value).decode("utf-8"))
            finally:
                self._lib.paradee_free_str(drop_ptr.value)
        else:
            self.last_dropped = []
        return ps

    def __call__(
        self,
        text: str,
        voice: str = "zh",
        speed: float = 1.0,
        *,
        as_numpy: bool = False,
        prenorm: bool | None = None,
        reading_rev: bool | None = None,
        b1: bool | None = None,
        tolerant: bool | None = None,
    ):
        pcm, _ = self._synth_pcm(
            text, voice, speed, want_ts=False, as_numpy=as_numpy,
            prenorm=prenorm, reading_rev=reading_rev, b1=b1, tolerant=tolerant,
        )
        return pcm

    def with_timestamps(
        self,
        text: str,
        voice: str = "zh",
        speed: float = 1.0,
        *,
        as_numpy: bool = False,
    ):
        return self._synth_pcm(text, voice, speed, want_ts=True, as_numpy=as_numpy)

    def _synth_pcm(
        self,
        text: str,
        voice: str,
        speed: float,
        *,
        want_ts: bool,
        as_numpy: bool,
        prenorm: bool | None = None,
        reading_rev: bool | None = None,
        b1: bool | None = None,
        tolerant: bool | None = None,
    ):
        flags = self._flags(prenorm=prenorm, reading_rev=reading_rev, b1=b1, tolerant=tolerant)
        pcm_ptr = ctypes.POINTER(ctypes.c_float)()
        pcm_len = ctypes.c_size_t()
        ts_ptr = ctypes.c_void_p()
        drop_ptr = ctypes.c_void_p()
        rc = self._lib.paradee_synth_pcm(
            self._handle,
            text.encode("utf-8"),
            voice.encode("utf-8"),
            float(speed),
            flags,
            ctypes.byref(pcm_ptr),
            ctypes.byref(pcm_len),
            ctypes.byref(ts_ptr) if want_ts else None,
            ctypes.byref(drop_ptr),
        )
        if rc != 0:
            raise RuntimeError(f"paradee_synth_pcm failed: {self._last_error()}")
        n = int(pcm_len.value)
        try:
            raw = ctypes.string_at(pcm_ptr, n * 4) if n else b""
        finally:
            self._lib.paradee_free_f32(pcm_ptr, n)

        ts_list = []
        if want_ts and ts_ptr.value:
            try:
                ts_list = json.loads(ctypes.string_at(ts_ptr.value).decode("utf-8"))
            finally:
                self._lib.paradee_free_str(ts_ptr.value)
        if drop_ptr.value:
            try:
                self.last_dropped = json.loads(ctypes.string_at(drop_ptr.value).decode("utf-8"))
            finally:
                self._lib.paradee_free_str(drop_ptr.value)
        else:
            self.last_dropped = []

        if as_numpy:
            import numpy as np
            audio = np.frombuffer(raw, dtype="<f4").copy()
        else:
            audio = array.array("f")
            audio.frombytes(raw)
        return audio, ts_list

    def synth_wav_bytes(
        self,
        text: str,
        voice: str = "zh",
        speed: float = 1.0,
        *,
        prenorm: bool | None = None,
        reading_rev: bool | None = None,
        b1: bool | None = None,
        tolerant: bool | None = None,
    ) -> bytes:
        flags = self._flags(prenorm=prenorm, reading_rev=reading_rev, b1=b1, tolerant=tolerant)
        wav_ptr = ctypes.POINTER(ctypes.c_uint8)()
        wav_len = ctypes.c_size_t()
        drop_ptr = ctypes.c_void_p()
        rc = self._lib.paradee_synth_wav(
            self._handle,
            text.encode("utf-8"),
            voice.encode("utf-8"),
            float(speed),
            flags,
            ctypes.byref(wav_ptr),
            ctypes.byref(wav_len),
            ctypes.byref(drop_ptr),
        )
        if rc != 0:
            raise RuntimeError(f"paradee_synth_wav failed: {self._last_error()}")
        n = int(wav_len.value)
        try:
            data = ctypes.string_at(wav_ptr, n) if n else b""
        finally:
            self._lib.paradee_free_u8(wav_ptr, n)
        if drop_ptr.value:
            try:
                self.last_dropped = json.loads(ctypes.string_at(drop_ptr.value).decode("utf-8"))
            finally:
                self._lib.paradee_free_str(drop_ptr.value)
        else:
            self.last_dropped = []
        return data

    def to_wav(self, text: str, path: str, voice: str = "zh", speed: float = 1.0, **kw) -> int:
        data = self.synth_wav_bytes(text, voice=voice, speed=speed, **kw)
        with open(path, "wb") as f:
            f.write(data)
        return len(data)

    def synth_phonemes(
        self,
        phonemes: str,
        voice: str = "zh",
        speed: float = 1.0,
        *,
        as_numpy: bool = False,
    ):
        pcm_ptr = ctypes.POINTER(ctypes.c_float)()
        pcm_len = ctypes.c_size_t()
        rc = self._lib.paradee_synth_phonemes(
            self._handle,
            phonemes.encode("utf-8"),
            voice.encode("utf-8"),
            float(speed),
            ctypes.byref(pcm_ptr),
            ctypes.byref(pcm_len),
        )
        if rc != 0:
            raise RuntimeError(f"paradee_synth_phonemes failed: {self._last_error()}")
        n = int(pcm_len.value)
        try:
            raw = ctypes.string_at(pcm_ptr, n * 4) if n else b""
        finally:
            self._lib.paradee_free_f32(pcm_ptr, n)
        if as_numpy:
            import numpy as np
            return np.frombuffer(raw, dtype="<f4").copy()
        audio = array.array("f")
        audio.frombytes(raw)
        return audio
