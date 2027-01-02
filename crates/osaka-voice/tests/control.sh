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
if [ "$filter" = process ]; then
  export MIXER_WORKER="${MIXER_WORKER:-$out/mixer-worker}"
  if [ ! -x "$MIXER_WORKER" ]; then
    echo "Compile o mixer-worker da #58 e informe seu caminho em MIXER_WORKER" >&2
    exit 2
  fi
  VOICE_CONTROL_LAB=$(mktemp -d)
  export VOICE_CONTROL_LAB
  trap 'rm -rf -- "$VOICE_CONTROL_LAB"' EXIT
  set -- "$@" --cfg with_worker
  filter=process::
else
  rustc "$@" crates/osaka-voice/tests/control/peer.rs -o "$out/voice-control-peer"
fi
rustc "$@" --test crates/osaka-voice/tests/control/paired.rs -o "$out/voice-control"
"$out/voice-control" "$filter" --nocapture --test-threads=1
