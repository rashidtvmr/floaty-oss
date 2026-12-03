#!/bin/sh
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
OUT="$ROOT/target/native-helpers"
SRC="$ROOT/target/transcribe.cpp-5700f127e38dd53c4735ea23ef743b4b538eacd4"
MODEL="$OUT/transcribe-model.gguf"
MODEL_LICENSE="$OUT/transcribe-model-license.html"
mkdir -p "$OUT"
if [ "$(uname -s)" != Darwin ] || [ "$(uname -m)" != arm64 ]; then
  echo 'Build requires arm64 macOS.' >&2; exit 1
fi
if ! command -v cmake >/dev/null || ! command -v git >/dev/null || ! command -v curl >/dev/null || ! command -v shasum >/dev/null; then
  echo 'Required tools: cmake, git, curl, shasum.' >&2; exit 1
fi
if [ ! -d "$SRC/.git" ]; then git clone https://github.com/anomalyco/transcribe.cpp.git "$SRC"; fi
git -C "$SRC" fetch --depth 1 origin 5700f127e38dd53c4735ea23ef743b4b538eacd4
git -C "$SRC" checkout --detach 5700f127e38dd53c4735ea23ef743b4b538eacd4
mkdir -p "$OUT"
if [ ! -f "$MODEL" ] || [ "$(shasum -a 256 "$MODEL" | awk '{print $1}')" != 4b50b6dd862bf6e346929aaf4f5eaacec003bfa3f56462d6c874b41ef2f38795 ]; then
  curl -fL --retry 3 'https://huggingface.co/handy-computer/parakeet-unified-en-0.6b-gguf/resolve/main/parakeet-unified-en-0.6b-Q8_0.gguf' -o "$MODEL.part"
  echo '4b50b6dd862bf6e346929aaf4f5eaacec003bfa3f56462d6c874b41ef2f38795  '"$MODEL.part" | shasum -a 256 -c -
  mv "$MODEL.part" "$MODEL"
fi
license_sha=eb8d6dedc7f80dd431b693096ae90c64a4833ddd96f73889bfe82f49aef4a974
if [ ! -f "$MODEL_LICENSE" ] || [ "$(shasum -a 256 "$MODEL_LICENSE" | awk '{print $1}')" != "$license_sha" ]; then
  curl -fsSL --max-time 30 'https://www.nvidia.com/en-us/agreements/enterprise-software/nvidia-open-model-license/' -o "$MODEL_LICENSE.page"
  awk '/<p>This NVIDIA Open Model License Agreement/{p=1} p{sub(/^[[:blank:]]+/, "");print} p && /<p>Version Release Date:/{exit}' \
    "$MODEL_LICENSE.page" > "$MODEL_LICENSE.part"
  printf '%s  %s\n' "$license_sha" "$MODEL_LICENSE.part" | shasum -a 256 -c -
  mv "$MODEL_LICENSE.part" "$MODEL_LICENSE"
  rm -f "$MODEL_LICENSE.page"
fi
cmake -S "$ROOT/scripts" -B "$ROOT/target/transcribe-worker-build" -DTRANSCRIBE_SOURCE="$SRC" -DCMAKE_BUILD_TYPE=Release -DCMAKE_OSX_ARCHITECTURES=arm64 -DCMAKE_OSX_DEPLOYMENT_TARGET=15.0
cmake --build "$ROOT/target/transcribe-worker-build" --config Release --target socket_stream_transcribe -j "$(sysctl -n hw.ncpu)"
cp "$ROOT/target/transcribe-worker-build/socket_stream_transcribe" "$OUT/socket_stream_transcribe"
"$OUT/socket_stream_transcribe" --check --model "$MODEL"
cat > "$OUT/transcribe-notices.txt" <<'EOF'
Transcription worker: Anomaly transcribe.cpp (MIT), pinned commit 5700f127e38dd53c4735ea23ef743b4b538eacd4.
Model: Parakeet Unified English 0.6B Q8_0, licensed under NVIDIA Open Model License; model card and terms: https://huggingface.co/nvidia/parakeet-unified-en-0.6b
Licensed by NVIDIA Corporation under the NVIDIA Open Model License. A copy of the agreement is in transcribe-model-license.html.
GGUF source: handy-computer/parakeet-unified-en-0.6b-gguf; SHA-256: 4b50b6dd862bf6e346929aaf4f5eaacec003bfa3f56462d6c874b41ef2f38795.
EOF
printf '\nUpstream license:\n\n' >> "$OUT/transcribe-notices.txt"
cat "$SRC/LICENSE" >> "$OUT/transcribe-notices.txt"
