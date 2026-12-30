#!/bin/sh
# Run from the root of a disposable workspace containing both 04B and 04C.
# Build the paired test without changing either package's dependencies.
if [ ! -f crates/osaka-voice/tests/pcm/native.rs ]; then
  echo "This check needs the 04B sources in crates/osaka-voice (see README.md)." >&2
  exit 1
fi
set -eu
profile=${1:-debug}
case "$profile" in
  debug) flag=; opt=0 ;;
  release) flag=--release; opt=3 ;;
  *) echo "Expected debug or release" >&2; exit 2 ;;
esac
out="${CARGO_TARGET_DIR:-target}/$profile"
cargo build --locked --offline $flag -p osaka-music -p osaka-voice -p serde_json -p tts-policy
rustc --test --edition=2021 -D warnings -C opt-level="$opt" crates/osaka-music/tests/mixer/paired.rs \
  -L dependency="$out/deps" --extern osaka_music="$out/libosaka_music.rlib" \
  --extern osaka_voice="$out/libosaka_voice.rlib" --extern serde_json="$out/libserde_json.rlib" \
  --extern tts_policy="$out/libtts_policy.rlib" -o "$out/paired-mixer"
"$out/paired-mixer" paired_ --test-threads=1
