#!/bin/sh
# Optional joint lab on a disposable copy with the VoiceSession from #57.
set -eu
case ${1:-debug} in
  debug) profile=debug; flag=; opt=0 ;;
  release) profile=release; flag=--release; opt=3 ;;
  *) echo "Use debug or release" >&2; exit 2 ;;
esac
if [ ! -f crates/osaka-voice/src/session.rs ]; then
  echo "Needs osaka-voice from #57 (see README.md)" >&2
  exit 1
fi
out="${CARGO_TARGET_DIR:-target}/$profile"
cargo build --offline --locked $flag -p osaka-music -p osaka-voice -p serde_json -p tts-policy
set -- --test --edition=2021 -D warnings -C opt-level="$opt" -L "dependency=$out/deps"
for lib in osaka_music osaka_voice serde_json tts_policy; do
  set -- "$@" --extern "$lib=$out/lib$lib.rlib"
done
rustc "$@" crates/osaka-music/tests/mixer/hybrid.rs -o "$out/hybrid-worker"
"$out/hybrid-worker" --exact hybrid_voice_session --test-threads=1 --nocapture
