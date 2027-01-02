#!/bin/sh
# Keep the single workspace lock and avoid a dependency cycle with the voice
# adapter. Build the two libraries as Cargo targets, like tests/mixer/hybrid.sh.
set -eu
case ${1:-debug} in
  debug) profile=debug; flag=; opt=0 ;;
  release) profile=release; flag=--release; opt=3 ;;
  *) echo "Usage: sh crates/osaka-music/lab/worker.sh [debug|release] [build|test|pipe|output|recovery]" >&2; exit 2 ;;
esac
out="${CARGO_TARGET_DIR:-target}/$profile"
lab=crates/osaka-music/lab/mixer-worker
tests=crates/osaka-music/tests/mixer
cargo build --locked --offline $flag -p osaka-music -p osaka-voice -p tts-policy -p serde_json
export MIXER_WORKER="$out/mixer-worker"
compile() {
  rustc --edition=2021 -D warnings -C opt-level="$opt" -L "dependency=$out/deps" \
    --extern "osaka_music=$out/libosaka_music.rlib" \
    --extern "osaka_voice=$out/libosaka_voice.rlib" \
    --extern "tts_policy=$out/libtts_policy.rlib" \
    --extern "serde_json=$out/libserde_json.rlib" "$@"
}
run_test() {
  compile --test "$1" -o "$out/$2"
  "$out/$2" --test-threads=1 --nocapture
}
compile "$lab/main.rs" -o "$MIXER_WORKER"
case ${2:-build} in
  build) echo "$MIXER_WORKER" ;;
  test)
    run_test "$lab/main.rs" worker-unit
    for suite in pipe recovery output; do
      run_test "$tests/process_$suite.rs" "worker-$suite"
    done ;;
  pipe|recovery|output) run_test "$tests/process_$2.rs" "worker-$2" ;;
  *) echo 'Use build, test, pipe, recovery or output' >&2; exit 2 ;;
esac
