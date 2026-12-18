#!/usr/bin/env bash
set -euo pipefail

# T-03 HLS spike media generator.
# Generates a ~60s synthetic test video (or uses $1 if provided) and transcodes
# it into 720p + 540p AES-128 encrypted HLS using the exact T-10 FFmpeg command.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
PYTHON_BIN="${PYTHON_BIN:-$REPO_ROOT/api/.venv/bin/python}"
if [[ ! -x "$PYTHON_BIN" ]]; then
  PYTHON_BIN="$(command -v python3 || command -v python)"
fi

MEDIA_DIR="$SCRIPT_DIR/media"
KEYS_DIR="$MEDIA_DIR/keys"
HLS_ROOT="$MEDIA_DIR/hls"
KEY_FILE="$KEYS_DIR/1.key"

mkdir -p "$MEDIA_DIR" "$KEYS_DIR" "$HLS_ROOT"

# Clean previous generated HLS and temporary files
rm -rf "$HLS_ROOT"/*
W="$(mktemp -d "$MEDIA_DIR/.work.XXXXXX")"
trap 'rm -rf "$W"' EXIT

SRC="${1:-}"
if [[ -z "$SRC" ]]; then
  SRC="$W/synthetic_60s.mp4"
  echo "[1/4] Generating 60s synthetic test video (testsrc2 timecode/frame counter + 440Hz beep audio)..."
  ffmpeg -v error -y \
    -f lavfi -i "testsrc2=size=1280x720:rate=25:duration=60" \
    -f lavfi -i "sine=frequency=440:beep_factor=4:sample_rate=44100:duration=60" \
    -c:v libx264 -preset veryfast -pix_fmt yuv420p -b:v 1800k \
    -c:a aac -b:a 96k -ac 2 \
    -shortest "$SRC"
else
  echo "[1/4] Using provided source video: $SRC"
fi

echo "[2/4] Generating random 16-byte AES-128 key, 16-byte IV, and random HLS path segment..."
read -r IV_HEX RAND_SEG < <("$PYTHON_BIN" - "$KEY_FILE" <<'PY'
import pathlib, secrets, sys
key_path = pathlib.Path(sys.argv[1])
key_path.write_bytes(secrets.token_bytes(16))
print(secrets.token_hex(16), secrets.token_hex(16))
PY
)

# Verify key file is strictly 16 bytes
KEY_SIZE="$(wc -c < "$KEY_FILE" | tr -d ' ')"
if [[ "$KEY_SIZE" != "16" ]]; then
  echo "ERROR: Expected 16-byte key, got $KEY_SIZE bytes" >&2
  exit 1
fi

# T-10 key.info format:
#   Line 1: Key URI embedded in m3u8
#   Line 2: Local path to raw 16-byte key file
#   Line 3: 32-char hex IV
cat > "$W/key.info" <<EOF
/api/hls/keys/1
$KEY_FILE
$IV_HEX
EOF

mkdir -p "$W/720p" "$W/540p"

echo "[3/4] Transcoding with exact T-10 two-rendition AES-128 HLS FFmpeg command..."
ffmpeg -v error -y -i "$SRC" -filter_complex "[0:v]split=2[a][b];[a]scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2,setsar=1[v7];[b]scale=960:540:force_original_aspect_ratio=decrease,pad=960:540:(ow-iw)/2:(oh-ih)/2,setsar=1[v5]" \
  -map "[v7]" -map "0:a:0?" -c:v libx264 -preset veryfast -profile:v high -pix_fmt yuv420p \
  -b:v 1200k -maxrate 1320k -bufsize 2400k -force_key_frames "expr:gte(t,n_forced*6)" -c:a aac -b:a 64k -ac 2 \
  -f hls -hls_time 6 -hls_playlist_type vod -hls_key_info_file "$W/key.info" \
  -hls_segment_filename "$W/720p/%05d.ts" "$W/720p/index.m3u8" \
  -map "[v5]" -map "0:a:0?" -c:v libx264 -preset veryfast -profile:v high -pix_fmt yuv420p \
  -b:v 800k -maxrate 880k -bufsize 1600k -force_key_frames "expr:gte(t,n_forced*6)" -c:a aac -b:a 64k -ac 2 \
  -f hls -hls_time 6 -hls_playlist_type vod -hls_key_info_file "$W/key.info" \
  -hls_segment_filename "$W/540p/%05d.ts" "$W/540p/index.m3u8"

# Remove key.info immediately after transcode; move HLS atomically into random subdir (R-19)
rm -f "$W/key.info"
DEST_DIR="$HLS_ROOT/1/$RAND_SEG"
mkdir -p "$(dirname "$DEST_DIR")"
mkdir -p "$DEST_DIR"
mv "$W/720p" "$DEST_DIR/720p"
mv "$W/540p" "$DEST_DIR/540p"

SRC_DUR="$(ffprobe -v error -show_entries format=duration -of default=nw=1:nk=1 "$SRC")"

"$PYTHON_BIN" - "$MEDIA_DIR/meta.json" "$RAND_SEG" "$SRC_DUR" <<'PY'
import json, pathlib, sys
meta = {
    "material_id": 1,
    "hls_prefix": f"/hls/1/{sys.argv[2]}",
    "hls_720p": f"/hls/1/{sys.argv[2]}/720p/index.m3u8",
    "hls_540p": f"/hls/1/{sys.argv[2]}/540p/index.m3u8",
    "duration_sec": round(float(sys.argv[3]), 2),
}
pathlib.Path(sys.argv[1]).write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
PY

echo "[4/4] Verifying generated playlists and key isolation..."
for q in 720p 540p; do
  M3U8="$DEST_DIR/$q/index.m3u8"
  if [[ ! -s "$M3U8" ]]; then
    echo "ERROR: Missing $M3U8" >&2
    exit 1
  fi
  if ! grep -q '#EXT-X-KEY:METHOD=AES-128,URI="/api/hls/keys/1"' "$M3U8"; then
    echo "ERROR: $M3U8 missing expected #EXT-X-KEY URI" >&2
    exit 1
  fi
  TS_COUNT="$(find "$DEST_DIR/$q" -maxdepth 1 -name '*.ts' | wc -l | tr -d ' ')"
  echo "  $q: $M3U8 ($TS_COUNT segments)"
done

# Ensure zero .key or key.info files exist inside served HLS root
LEAKED="$(find "$HLS_ROOT" \( -name '*.key' -o -name 'key.info' \) | wc -l | tr -d ' ')"
if [[ "$LEAKED" != "0" ]]; then
  echo "ERROR: Key file leaked into $HLS_ROOT" >&2
  exit 1
fi

echo "Done! HLS ready at $DEST_DIR (duration=${SRC_DUR}s, key stored outside HLS root)."
