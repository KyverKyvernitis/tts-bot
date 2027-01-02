#!/bin/sh
# Monta o cliente com os dois pacotes, sem alterar o lock do laboratório.
set -eu
case ${1:-debug} in
  debug) profile=debug; flag=; opt=0 ;;
  release) profile=release; flag=--release; opt=3 ;;
  *) echo "Use debug ou release" >&2; exit 1 ;;
esac
filter=${2:-}
out="${CARGO_TARGET_DIR:-target}/$profile"
cargo build --offline --locked $flag -p osaka-voice -p osaka-music -p serde_json -p tts-policy
set -- --edition=2021 -D warnings -C opt-level="$opt"
for dir in "$out/deps" "$out"/build/*/*/out; do
  if [ -d "$dir" ]; then set -- "$@" -L "dependency=$dir"; fi
done
for lib in osaka_voice osaka_music serde_json tts_policy; do
  set -- "$@" --extern "$lib=$out/lib$lib.rlib"
done
rustc "$@" crates/osaka-voice/tests/control/peer.rs -o "$out/voice-control-peer"
rustc "$@" --test crates/osaka-voice/tests/control/paired.rs -o "$out/voice-control"
"$out/voice-control" "$filter" --nocapture --test-threads=1
