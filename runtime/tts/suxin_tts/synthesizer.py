"""Suxin-Light mixed TTS (Piper mixed ONNX).

Standalone extraction of the ARM Cortex-A55 edge device inference handler:
`src/handlers/tts/suxin_tts_handler.py`. Standard piper-tts cannot load
`phoneme_type: mixed`, so inference goes MixedFrontend + ONNX Runtime.

ONNX inputs: input, input_lengths, scales
Default graph: int8-excldec (decoder and duration path kept in float).
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncGenerator, Callable, Optional

import numpy as np

from .mixed_frontend import MixedFrontend

logger = logging.getLogger(__name__)


@dataclass
class SuxinTTSConfig:
    model_dir: str = "."
    model_file: str = "zh_en-suxin-light.int8-excldec.onnx"
    speed: float = 1.0
    # Device defaults: 0 / 0 match the offline wavs. 0.667 / 0.8 is more
    # natural on fp32 but int8-excldec can get noisy / unstable.
    noise_scale: float = 0.0
    noise_w: float = 0.0
    normalize_audio: bool = False
    pad_mode: str = "group"
    use_lang_tags: bool = False
    aggressive_first_sentence: bool = True
    first_split_threshold: int = 6
    first_search_start: int = 4
    first_merge_len: int = 4
    intra_op_num_threads: int = 4
    inter_op_num_threads: int = 1
    graph_optimization_level: str = "all"
    enable_mem_pattern: bool = True
    enable_cpu_mem_arena: bool = True
    espeak_data_dir: Optional[str] = None


class SuxinTTS:
    """pypinyin + espeak frontend, ONNX Runtime CPU inference."""

    _OPT_LEVEL_MAP = {
        "disabled": 0, "basic": 1, "extended": 2, "all": 99,
    }
    _SENTENCE_DELIMITERS = re.compile(r'([。？！；\n?!;]|(?<!\d)\.(?!\d))')
    _CLAUSE_DELIMITERS = re.compile(r'([，、：]|(?<!\d)[,:](?!\d))')
    _CLAUSE_SPLIT_THRESHOLD = 80
    _CLAUSE_SEARCH_START = 16
    _SHORT_MERGE_LEN = 16
    _FORCE_SPLIT_LIMIT = 120
    _TARGET_RMS = 0.12
    _MAX_GAIN = 10.0
    _INTER_SENTENCE_SILENCE = 0.05
    _CROSSFADE_SAMPLES = 64

    def __init__(self, config: Optional[SuxinTTSConfig] = None):
        self.config = config or SuxinTTSConfig()
        self.sample_rate: int = 22050
        self.frontend: Optional[MixedFrontend] = None
        self.session = None
        self._tts_executor = ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="suxin-tts"
        )

    @classmethod
    def from_pretrained(cls, model_dir: str | Path, **kwargs) -> "SuxinTTS":
        cfg = SuxinTTSConfig(model_dir=str(model_dir), **kwargs)
        tts = cls(cfg)
        tts.load()
        return tts

    def load(self, config: Optional[SuxinTTSConfig] = None):
        if config is not None:
            self.config = config
        config = self.config

        model_dir = Path(config.model_dir)
        if not model_dir.is_absolute():
            model_dir = Path.cwd() / model_dir
        if not model_dir.is_dir():
            raise FileNotFoundError(f"model directory not found: {model_dir}")

        model_path = model_dir / config.model_file
        if not model_path.is_file():
            available = sorted(p.name for p in model_dir.glob("*.onnx"))
            raise FileNotFoundError(
                f"missing {model_path.name}; ONNX in directory: {available or 'none'}"
            )

        model_stem = (
            model_path.name[:-5] if model_path.name.endswith(".onnx") else model_path.stem
        )
        json_path = model_dir / f"{model_stem}.onnx.json"
        if not json_path.is_file():
            raise FileNotFoundError(f"missing model config: {json_path}")

        logger.info("loading Suxin-Light mixed TTS")
        logger.info("  dir=%s file=%s (%.1f MB)", model_dir, model_path.name,
                    model_path.stat().st_size / 1e6)

        start_time = time.time()
        self.frontend = MixedFrontend(
            model_dir,
            model_stem,
            pad_mode=config.pad_mode,
            espeak_data_dir=config.espeak_data_dir,
            use_lang_tags=config.use_lang_tags,
        )
        self.sample_rate = self.frontend.sample_rate

        import onnxruntime as ort
        so = ort.SessionOptions()
        so.intra_op_num_threads = config.intra_op_num_threads
        so.inter_op_num_threads = config.inter_op_num_threads
        so.graph_optimization_level = ort.GraphOptimizationLevel(
            self._OPT_LEVEL_MAP.get(config.graph_optimization_level, 99)
        )
        so.execution_mode = ort.ExecutionMode(0)
        so.enable_mem_pattern = config.enable_mem_pattern
        so.enable_cpu_mem_arena = config.enable_cpu_mem_arena

        self.session = ort.InferenceSession(
            str(model_path),
            sess_options=so,
            providers=["CPUExecutionProvider"],
        )
        logger.info(
            "  sr=%sHz threads=%s/%s opt=%s scales=[%s, %.3f, %s] loaded in %.1fs",
            self.sample_rate,
            config.intra_op_num_threads,
            config.inter_op_num_threads,
            config.graph_optimization_level,
            config.noise_scale,
            1.0 / max(config.speed, 1e-3),
            config.noise_w,
            time.time() - start_time,
        )

    def _normalize(self, audio: np.ndarray) -> np.ndarray:
        audio = audio.astype(np.float32, copy=False)
        dc = float(np.mean(audio))
        if abs(dc) > 1e-6:
            audio = audio - dc
        rms = float(np.sqrt(np.mean(audio ** 2)))
        if rms > 1e-6:
            audio = audio * min(self._TARGET_RMS / rms, self._MAX_GAIN)
        peak = float(np.abs(audio).max())
        if peak > 0.95:
            audio = np.tanh(audio / 0.95) * 0.95
        np.clip(audio, -1.0, 1.0, out=audio)
        return audio

    def _trim_silence(self, audio: np.ndarray) -> np.ndarray:
        if len(audio) < 1024:
            return audio
        peak = float(np.abs(audio).max())
        if peak < 1e-6:
            return audio
        threshold = max(peak * 0.015, 1e-3)
        window = 400
        hop = window // 2
        n_windows = (len(audio) - window) // hop + 1
        if n_windows <= 0:
            return audio
        shape = (n_windows, window)
        strides = (audio.strides[0] * hop, audio.strides[0])
        windows = np.lib.stride_tricks.as_strided(audio, shape=shape, strides=strides)
        energies = np.max(np.abs(windows), axis=1)
        above = np.where(energies > threshold)[0]
        if len(above) == 0:
            return audio[:100]
        start = max(0, int(above[0]) * hop - 200)
        end = min(len(audio), (int(above[-1]) + 1) * hop + window + 300)
        return audio[start:end]

    def _crossfade(
        self, prev: np.ndarray, curr: np.ndarray, silence: np.ndarray
    ) -> np.ndarray:
        n = min(self._CROSSFADE_SAMPLES, len(prev) // 4, len(curr) // 4)
        if n <= 0:
            return np.concatenate([prev, silence, curr])
        fade_out = np.linspace(1.0, 0.0, n, dtype=np.float32)
        fade_in = np.linspace(0.0, 1.0, n, dtype=np.float32)
        return np.concatenate([
            prev[:-n],
            prev[-n:] * fade_out,
            silence,
            curr[:n] * fade_in,
            curr[n:],
        ])

    def _stitch_stream_chunk(
        self, prev_audio: Optional[np.ndarray], audio: np.ndarray, silence: np.ndarray
    ):
        audio = self._trim_silence(audio)
        if prev_audio is not None:
            return self._crossfade(prev_audio, audio, silence), None
        return None, audio

    def _seam_chunk(
        self, audio: np.ndarray, first: bool, silence: np.ndarray
    ) -> np.ndarray:
        n = min(self._CROSSFADE_SAMPLES, len(audio) // 4)
        if n > 0:
            audio = audio.astype(np.float32, copy=True)
            audio[-n:] *= np.linspace(1.0, 0.0, n, dtype=np.float32)
            if not first:
                audio[:n] *= np.linspace(0.0, 1.0, n, dtype=np.float32)
        if first:
            return audio
        return np.concatenate([silence, audio])

    def synthesize(self, text: str) -> Optional[np.ndarray]:
        """Synthesize one utterance (no sentence splitting)."""
        if not text or not text.strip():
            return None
        if self.session is None or self.frontend is None:
            raise RuntimeError("SuxinTTS is not loaded; call load() first")

        start = time.time()
        ids, _ = self.frontend.prepare(text)
        if not ids:
            return None

        length_scale = 1.0 / max(self.config.speed, 1e-3)
        feeds = {
            "input": np.asarray([ids], dtype=np.int64),
            "input_lengths": np.array([len(ids)], dtype=np.int64),
            "scales": np.array(
                [self.config.noise_scale, length_scale, self.config.noise_w],
                dtype=np.float32,
            ),
        }
        audio = self.session.run(None, feeds)[0].reshape(-1).astype(np.float32)
        if self.config.normalize_audio:
            audio = self._normalize(audio)

        dur = len(audio) / self.sample_rate if len(audio) else 0.0
        elapsed = time.time() - start
        rtf = elapsed / dur if dur > 0 else 0.0
        logger.info(
            "synth chars=%s audio=%.2fs wall=%.3fs RTF=%.3f",
            len(text), dur, elapsed, rtf,
        )
        return audio

    def _force_cut_pos(self, buffer: str) -> int:
        limit = self._FORCE_SPLIT_LIMIT
        sp = buffer[:limit].rfind(" ")
        if sp > limit // 2:
            return sp + 1
        return limit

    def split_sentences(self, text: str) -> list[str]:
        parts = self._SENTENCE_DELIMITERS.split(text)
        sentences = []
        buf = ""
        for part in parts:
            buf += part
            if self._SENTENCE_DELIMITERS.fullmatch(part):
                stripped = buf.strip()
                if stripped:
                    sentences.append(stripped)
                buf = ""
        if buf.strip():
            sentences.append(buf.strip())

        result = []
        for sent in sentences:
            if len(sent) <= self._CLAUSE_SPLIT_THRESHOLD:
                result.append(sent)
                continue
            sub_parts = self._CLAUSE_DELIMITERS.split(sent)
            sub_buf = ""
            for sp in sub_parts:
                sub_buf += sp
                if self._CLAUSE_DELIMITERS.fullmatch(sp) and len(sub_buf) >= 6:
                    result.append(sub_buf.strip())
                    sub_buf = ""
                elif len(sub_buf) >= self._FORCE_SPLIT_LIMIT:
                    while len(sub_buf) >= self._FORCE_SPLIT_LIMIT:
                        cut = self._force_cut_pos(sub_buf)
                        result.append(sub_buf[:cut].strip())
                        sub_buf = sub_buf[cut:]
            if sub_buf.strip():
                result.append(sub_buf.strip())
        return result

    def synthesize_long(self, text: str) -> Optional[np.ndarray]:
        """Split a long string into sentences, synthesize, and stitch."""
        chunks = []
        silence = np.zeros(
            int(self.sample_rate * self._INTER_SENTENCE_SILENCE), dtype=np.float32
        )
        prev = None
        for sent in self.split_sentences(text):
            audio = self.synthesize(sent)
            if audio is None or len(audio) == 0:
                continue
            merged, prev = self._stitch_stream_chunk(prev, audio, silence)
            if merged is not None:
                chunks.append(merged)
        if prev is not None:
            chunks.append(prev)
        if not chunks:
            return None
        return np.concatenate(chunks)

    async def synthesize_stream(self, text: str) -> AsyncGenerator[np.ndarray, None]:
        if not text:
            return
        loop = asyncio.get_running_loop()
        silence = np.zeros(
            int(self.sample_rate * self._INTER_SENTENCE_SILENCE), dtype=np.float32
        )
        prev_audio = None
        for sent in self.split_sentences(text):
            audio = await loop.run_in_executor(self._tts_executor, self.synthesize, sent)
            if audio is None or len(audio) == 0:
                continue
            merged, prev_audio = self._stitch_stream_chunk(prev_audio, audio, silence)
            if merged is not None:
                yield merged
        if prev_audio is not None:
            yield prev_audio

    def _stage_params(self, first_emitted: bool):
        if first_emitted or not self.config.aggressive_first_sentence:
            return (self._CLAUSE_SPLIT_THRESHOLD, self._CLAUSE_SEARCH_START,
                    self._SHORT_MERGE_LEN)
        return (self.config.first_split_threshold, self.config.first_search_start,
                self.config.first_merge_len)

    async def synthesize_stream_from_tokens(
        self,
        token_iter: AsyncGenerator[str, None],
        text_filter: Optional[Callable[[str], str]] = None,
    ) -> AsyncGenerator[np.ndarray, None]:
        """Sentence-split in parallel with synthesis (LLM token stream).

        First chunk is emitted as soon as it is ready; aggressive first-sentence
        split cuts at the first comma to lower time-to-first-audio.
        """
        loop = asyncio.get_running_loop()
        sentence_q: asyncio.Queue = asyncio.Queue()
        silence = np.zeros(
            int(self.sample_rate * self._INTER_SENTENCE_SILENCE), dtype=np.float32
        )
        first_chunk = True

        async def _splitter():
            buffer = ""
            merge_buf = ""
            first_emitted = False
            try:
                async for token in token_iter:
                    buffer += token
                    while True:
                        match = self._SENTENCE_DELIMITERS.search(buffer)
                        if not match:
                            threshold, search_start, merge_len = (
                                self._stage_params(first_emitted)
                            )
                            cut_pos = None
                            if len(buffer) > threshold:
                                clause_match = self._CLAUSE_DELIMITERS.search(
                                    buffer, search_start
                                )
                                if clause_match is not None:
                                    cut_pos = clause_match.end()
                                elif len(buffer) >= self._FORCE_SPLIT_LIMIT:
                                    cut_pos = self._force_cut_pos(buffer)
                            if cut_pos is None:
                                break
                            frag = buffer[:cut_pos].strip()
                            buffer = buffer[cut_pos:]
                            if frag:
                                merge_buf += frag
                                if len(merge_buf) >= merge_len:
                                    sentence_q.put_nowait(merge_buf)
                                    merge_buf = ""
                                    first_emitted = True
                            continue

                        cut_pos = match.end()
                        frag = buffer[:cut_pos].strip()
                        buffer = buffer[cut_pos:]
                        if frag:
                            merge_buf += frag
                            sentence_q.put_nowait(merge_buf)
                            merge_buf = ""
                            first_emitted = True

                remaining = (merge_buf + buffer).strip()
                if remaining:
                    sentence_q.put_nowait(remaining)
            finally:
                sentence_q.put_nowait(None)

        splitter_task = asyncio.create_task(_splitter())
        try:
            while True:
                text = await sentence_q.get()
                if text is None:
                    break
                if text_filter is not None:
                    text = text_filter(text)
                    if not text:
                        continue
                audio = await loop.run_in_executor(
                    self._tts_executor, self.synthesize, text
                )
                if audio is None or len(audio) == 0:
                    continue
                audio = self._trim_silence(audio)
                if len(audio) == 0:
                    continue
                yield self._seam_chunk(audio, first_chunk, silence)
                first_chunk = False
            if splitter_task.done() and not splitter_task.cancelled():
                exc = splitter_task.exception()
                if exc is not None:
                    raise exc
        finally:
            if not splitter_task.done():
                splitter_task.cancel()
                try:
                    await splitter_task
                except (asyncio.CancelledError, Exception):
                    pass

    def close(self):
        if self._tts_executor:
            self._tts_executor.shutdown(wait=False)
            self._tts_executor = None
        self.session = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
