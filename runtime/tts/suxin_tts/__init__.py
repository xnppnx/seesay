"""Suxin-Light: on-device Mandarin–English mixed TTS (Piper mixed ONNX)."""

from .mixed_frontend import MixedFrontend
from .synthesizer import SuxinTTS, SuxinTTSConfig

__all__ = ["MixedFrontend", "SuxinTTS", "SuxinTTSConfig"]
__version__ = "0.1.0"
