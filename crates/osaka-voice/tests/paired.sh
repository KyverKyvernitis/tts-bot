#!/bin/sh
# Ensaio opcional da #57 a partir da raiz do workspace, sem editar o lock.
set -eu
case ${1:-debug} in
  debug) profile=debug; flag=; opt=0 ;;
  release) profile=release; flag=--release; opt=3 ;;
  *) echo "Use debug ou release" >&2; exit 1 ;;
esac
out="${CARGO_TARGET_DIR:-target}/$profile"
cargo build --offline --locked $flag -p osaka-voice -p osaka-music -p serde_json -p tts-policy
set -- --test --edition=2021 -D warnings -C opt-level="$opt"
# Aceitar tanto deps como a disposição de artefatos separados por pacote.
for dir in "$out/deps" "$out"/build/*/*/out; do
  if [ -d "$dir" ]; then set -- "$@" -L "dependency=$dir"; fi
done
for lib in osaka_voice osaka_music serde_json tts_policy; do
  set -- "$@" --extern "$lib=$out/lib$lib.rlib"
done
rustc "$@" crates/osaka-voice/tests/paired/session.rs -o "$out/paired-voice"
"$out/paired-voice" session_ --nocapture --test-threads=1
