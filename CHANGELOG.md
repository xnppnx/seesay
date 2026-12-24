# Changelog

All notable changes to SeeSay are documented here.

## 1.1.0 (2026-12-24)

### Added / Changed
- **Voice-2 unified female speech**: all announcements — fixed prompts and dynamic
  recognition results — now use Paradee-zh v2.0.0 (Apache-2.0) as the shipped
  default, with especially natural Chinese pronunciation and consistent female
  voices for both Chinese (`zf_023`) and English (`af_heart`).
- Resident independent TTS server (`runtime/seesay_tts_speak.py` + official
  `runtime/paradee_native.py` ctypes wrapper) loads `libparadee_ffi.so` once;
  loopback-only IPC with a 0600 port file and random token.
- Six bundled fixed-prompt WAVs re-recorded offline with Paradee `af_heart` and
  resampled to 22,050 Hz; they keep the asynchronous zero-delay playback path.
- aarch64 cross-build of `paradee-ffi` wired into CI with Cortex-A53 ISA and
  glibc checks (`libparadee_ffi.so`, no asimdhp/dotprod/fp16/sve, GLIBC_2.34).
- NOTICE and README updated for Paradee-zh v2.0.0 / Kokoro attribution.

### Compatibility / Fallback
- `SEESAY_TTS=espeak` or `tts_engine=espeak` in `$HOME/.config/seesay/seesay.conf`
  switches back to the legacy espeak-ng independent process; any Voice-2 failure
  also falls back to espeak-ng so the user is never left silent.
- Fully offline: no network permission, no microphone, no account, no recording.

### Verified on device (CardputerZero, Cortex-A53, 352 MB RAM)
- 8 real announcement sentences all spoken; 0 unexpected `DroppedItem` after
  Chinese key-name normalization (`Ctrl+Y` -> `Ctrl 加 Y`).
- Resident server RSS 35.7 -> 38.8 MB, peak VmHWM 52.2 MB, 123–136 MB system
  memory available throughout; no OOM or leak.
- Trade-off: on-device synthesis takes 1.1–4.2 s per dynamic sentence.
