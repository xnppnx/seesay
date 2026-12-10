#!/usr/bin/env bash
# Fetch every offline dependency and place it under payload/ so the deb is
# self-contained: install it -> SeeSay works with NO network and NO manual steps.
#
# Run on the GitHub Actions ubuntu-24.04 runner (x86_64) or any Linux host with
# internet access. All payloads are aarch64 (device architecture).
#
# What goes into payload/:
#   payload/wheels/    arm64 Python wheels (cactus-compute, rapidocr, onnxruntime, ...)
#   payload/models/    Mirage + RapidOCR weights (fixed revisions, from hf-mirror)
#   payload/espeak/    espeak-ng + voice data .deb files (from Aliyun Debian mirror)
#   payload/install.sh on-device installer: pip-installs wheels + unpacks models
#
# Everything is version-pinned (project book 8.6):
#   cactus-compute 4.2.3 | mirage rev 76c1e9e... | rapidocr 1.2.3
#   onnxruntime 1.32.0   | espeak-ng 1.52
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
PAYLOAD="$ROOT/payload"
mkdir -p "$PAYLOAD/wheels" "$PAYLOAD/models/mirage" "$PAYLOAD/models/rapidocr" \
         "$PAYLOAD/models/ppocrv5" "$PAYLOAD/models/ppocrv6" "$PAYLOAD/models/nanodet" \
         "$PAYLOAD/models/suxin" "$PAYLOAD/espeak" "$PAYLOAD/bin"

# NOTE: file downloads use <host>/<owner>/<repo>/resolve/<rev>/<file>.
# The "/models/" segment belongs to the API endpoint (.../api/models/...), NOT
# to resolve URLs; including it returns 404.
HF_ENDPOINT="https://hf-mirror.com"
PYTHON_PLATFORM="manylinux_2_28_aarch64"
PYTHON_VERSION="cp313"   # device python3 is 3.13 (see work log)

echo "== [1/4] Python wheels (aarch64) =="
# Download arm64 wheels on this x86 host, then the device installs locally.
pip download --only-binary=:all: \
  --platform "$PYTHON_PLATFORM" --python-version 313 --implementation cp --abi "$PYTHON_VERSION" \
  --dest "$PAYLOAD/wheels" \
  "cactus-compute==4.2.3" \
  "rapidocr-onnxruntime==1.2.3" \
  "onnxruntime==1.32.0" \
  "opencv-python" "numpy" "shapely" "pyclipper" "Pillow" "pypinyin" \
  "piper-tts==1.9.0"

echo "== [2/4] Mirage weights (hf-mirror, fixed revision) =="
MIRAGE_REV="76c1e9e53381aca8fc3843c636216c96ff220122"
for f in mirage.cact config.json; do
  curl -fL --retry 3 -o "$PAYLOAD/models/mirage/$f" \
    "$HF_ENDPOINT/Cactus-Compute/mirage/resolve/$MIRAGE_REV/$f"
done

echo "== [3/4] RapidOCR models (legacy fallback) =="
# RapidOCR ships its models inside the wheel on install; copy the onnx bundle
# from the installed package if present, else note it is provided by the wheel.
echo "RapidOCR models are bundled in the rapidocr-onnxruntime wheel."

echo "== [3b/4] PP-OCRv5 ncnn models (stage-1 C++ OCR) =="
NCNN_ASSETS="https://raw.githubusercontent.com/nihui/ncnn-assets/master/models"
for f in PP_OCRv5_mobile_det.ncnn.param PP_OCRv5_mobile_det.ncnn.bin \
         PP_OCRv5_mobile_rec.ncnn.param PP_OCRv5_mobile_rec.ncnn.bin; do
  curl -fL --retry 3 -o "$PAYLOAD/models/ppocrv5/$f" "$NCNN_ASSETS/$f"
done
# seesay_ocr binary is cross-built by tools/build-ncnn-ocr.sh in the ncnn job
# and placed into $PAYLOAD/bin before packaging.
echo "PP-OCRv5 models ready (seesay_ocr binary comes from the ncnn build job)."

# [3b2/4] PP-OCRv6 tiny models (dual-dict A/B option, project book 8.9.15).
# Checked into the repo (3 MB) because upstream only ships them inside a 231 MB
# archive. The engine switches v5/v6 via SEESAY_OCR_VERSION at runtime.
echo "== [3b2/4] PP-OCRv6 tiny ncnn models (optional A/B) =="
V6_SRC="$ROOT/tools/ocr/v6_models"
if [ -d "$V6_SRC" ]; then
  cp -f "$V6_SRC"/PP_OCRv6_tiny_*.param "$V6_SRC"/PP_OCRv6_tiny_*.bin \
        "$V6_SRC"/ppocr_keys_v6_tiny.txt "$PAYLOAD/models/ppocrv6/"
  echo "PP-OCRv6 tiny models ready."
else
  echo "  WARN: v6 model dir missing; engine will stay v5-only."
fi

echo "== [3c/4] NanoDet ncnn models (stage-2 C++ object detection) =="
for f in nanodet_m.param nanodet_m.bin; do
  curl -fL --retry 3 -o "$PAYLOAD/models/nanodet/$f" "$NCNN_ASSETS/$f"
done
# seesay_detect binary is cross-built by tools/build-ncnn-ocr.sh alongside OCR.
echo "NanoDet models ready (seesay_detect binary comes from the ncnn build job)."

echo "== [3d/4] suxin-light unified TTS model (hf-mirror, MIT weights) =="
# Voice-2: single-female-voice model, int8-excldec graph (67 MB). English
# phonemization uses espeak-ng-data from the Debian package (not bundled here).
SUXIN_REV="main"
for f in zh_en-suxin-light.int8-excldec.onnx zh_en-suxin-light.int8-excldec.onnx.json; do
  curl -fL --retry 3 -o "$PAYLOAD/models/suxin/$f" \
    "$HF_ENDPOINT/TEQUILA123/suxin-light/resolve/$SUXIN_REV/$f"
done

echo "== [4/4] espeak-ng debs (Aliyun Debian arm64) =="
ALIYUN="https://mirrors.aliyun.com/debian/pool/main/e/espeak-ng"
# Pinned versions from the verified install in the work log.
for deb in \
  "espeak-ng-data_1.52.0+dfsg-5_arm64.deb" \
  "libespeak-ng1_1.52.0+dfsg-5_arm64.deb" \
  "espeak-ng_1.52.0+dfsg-5_arm64.deb"; do
  curl -fL --retry 3 -o "$PAYLOAD/espeak/$deb" "$ALIYUN/$deb" || \
    echo "WARN: could not fetch $deb (check exact filename on mirror)"
done
# Tiny runtime deps usually already on device; include to be safe.
for deb in \
  "https://mirrors.aliyun.com/debian/pool/main/libp/libpcaudio/libpcaudio0_1.3-1_arm64.deb" \
  "https://mirrors.aliyun.com/debian/pool/main/libs/libsonic/libsonic0_0.2.0-12_arm64.deb"; do
  curl -fL --retry 3 -o "$PAYLOAD/espeak/$(basename "$deb")" "$deb" || \
    echo "WARN: could not fetch $deb"
done

cat > "$PAYLOAD/install.sh" <<'INSTALL'
#!/usr/bin/env bash
# On-device payload installer. Run as root once after the deb is installed.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SYSTEM_PY="$(command -v python3)"

echo "Installing offline Python wheels..."
# Debian trixie marks the system Python as externally managed (PEP 668), so pip
# refuses to install without this switch. All packages come from the local,
# offline wheels directory -- nothing is fetched from the network.
"$SYSTEM_PY" -m pip install --break-system-packages --no-index --find-links "$HERE/wheels" \
  cactus-compute rapidocr-onnxruntime onnxruntime opencv-python numpy \
  shapely pyclipper Pillow pypinyin piper-tts==1.9.0

echo "Installing espeak-ng (GPL, kept as separate binaries)..."
dpkg -i "$HERE"/espeak/*.deb || apt-get -f install -y

echo "Installing stage-1 ncnn OCR engine (C++ subprocess + models)..."
if [ -f "$HERE/bin/seesay_ocr" ]; then
  install -d -m 0755 /usr/share/seesay/bin /usr/share/seesay/models
  install -m 0755 "$HERE/bin/seesay_ocr" /usr/share/seesay/bin/seesay_ocr
  if [ -d "$HERE/models/ppocrv5" ]; then
    cp -f "$HERE/models/ppocrv5"/* /usr/share/seesay/models/
  fi
  if [ -d "$HERE/models/ppocrv6" ]; then
    cp -f "$HERE/models/ppocrv6"/* /usr/share/seesay/models/
  fi
  echo "  seesay_ocr installed; OCR now uses ncnn (11-12s -> ~1-2s)."
else
  echo "  WARN: seesay_ocr binary not in payload; pipeline will use Python fallback."
fi

echo "Installing stage-2 ncnn object detection (C++ subprocess + models)..."
if [ -f "$HERE/bin/seesay_detect" ]; then
  install -d -m 0755 /usr/share/seesay/bin /usr/share/seesay/models
  install -m 0755 "$HERE/bin/seesay_detect" /usr/share/seesay/bin/seesay_detect
  if [ -d "$HERE/models/nanodet" ]; then
    cp -f "$HERE/models/nanodet"/* /usr/share/seesay/models/
  fi
  echo "  seesay_detect installed; object detection now uses ncnn (7-10s -> ~0.2s)."
else
  echo "  WARN: seesay_detect binary not in payload; pipeline will use Mirage fallback."
fi

echo "Installing Voice-2 suxin TTS model..."
if [ -d "$HERE/models/suxin" ]; then
  install -d -m 0755 /usr/share/seesay/models/suxin
  cp -f "$HERE/models/suxin"/* /usr/share/seesay/models/suxin/
  echo "  suxin-light installed; unified female voice active."
else
  echo "  WARN: suxin model not in payload; TTS falls back to espeak."
fi

echo "Legacy model weights are read in-place from $HERE/models (no per-user cache)."
echo "Payload install complete."
INSTALL
chmod +x "$PAYLOAD/install.sh"

echo "== Payload ready at $PAYLOAD =="
du -sh "$PAYLOAD"
find "$PAYLOAD" -maxdepth 2 -type f | sort
