#!/usr/bin/env bash
# Passe o SHA completo já conferido no clone. A cópia de ensaio, os pacotes e
# o log ficam separados do worker instalado e de outros builds do repositório.
set -euo pipefail
umask 077

osaka_termux_verify() {
    local rev=${1:-} target=aarch64-linux-android lab log n tool mode rc=0
    [[ $rev =~ ^[0-9a-f]{40}$ && $(git rev-parse --verify "$rev^{commit}") == "$rev" ]] || {
        echo "Informe um SHA de commit completo disponível neste clone." >&2
        return 1
    }
    [[ $(rustc -vV | awk '/^host:/{print $2}') == "$target" ]] || {
        echo "Este ensaio requer o Rust nativo do Termux ARM64." >&2
        return 1
    }
    for tool in python cargo sha256sum ffmpeg; do
        command -v "$tool" >/dev/null || { echo "Falta o comando $tool." >&2; return 1; }
    done
    lab=$(mktemp -d "$HOME/osaka-v11.XXXXXX")
    log="$lab/termux-v11.log"
    echo "Log em $log"
    git worktree add --quiet --detach "$lab/src" "$rev"
    cd "$lab/src"
    [[ $(git rev-parse HEAD) == "$rev" && -z $(git status --porcelain) ]] || {
        echo "Cópia de ensaio divergente." >&2
        return 1
    }
    export CARGO_TARGET_DIR="$lab/target" CARGO_BUILD_JOBS=4 CARGO_INCREMENTAL=0
    export CARGO_PROFILE_DEV_DEBUG=0 RUST_BACKTRACE=1
    export PYTHONDONTWRITEBYTECODE=1
    osaka_termux_check() {
        echo "===== $* =====" | tee -a "$log"
        "$@" 2>&1 | tee -a "$log" || rc=1
    }
    osaka_termux_check git rev-parse HEAD
    osaka_termux_check rustc -vV
    osaka_termux_check cargo -V
    osaka_termux_check python -V
    osaka_termux_check df -h "$lab"
    osaka_termux_check cargo build --locked --release --workspace -q
    [[ $rc == 0 ]] || { echo "Falhou a preparação. Veja $log"; return 1; }
    osaka_termux_check cargo test --locked --release --workspace --no-fail-fast -q
    osaka_termux_check cargo test --locked --release -p tts-worker --lib \
        tests::cancelled_response_retains_leases_until_blocking_native_call_returns \
        -- --exact --nocapture
    for n in 1 8 8 8 8 8; do
        osaka_termux_check cargo test --locked --release -p tts-render --lib -q -- --test-threads="$n"
    done

    export OSAKA_RELEASE_BIN="$lab/target/release/osaka-release"
    export TTS_PROOF_PACKAGE_A="$lab/A/$target" TTS_PROOF_PACKAGE_B="$lab/B/$target"
    python -B scripts/build-tts-native.py --binaries-only --no-install --profile dev --out "$lab/A" 2>&1 | tee -a "$log"
    TTS_PROOF_SHA_A=$(sha256sum "$TTS_PROOF_PACKAGE_A/manifest.json" | cut -d' ' -f1)
    python -B scripts/build-tts-native.py --binaries-only --no-install --profile release --out "$lab/B" 2>&1 | tee -a "$log"
    TTS_PROOF_SHA_B=$(sha256sum "$TTS_PROOF_PACKAGE_B/manifest.json" | cut -d' ' -f1)
    export TTS_PROOF_SHA_A TTS_PROOF_SHA_B TTS_PROOF_LIVE=1
    for mode in --cache --shared-cache; do
        osaka_termux_check python -B scripts/prove-tts-native.py "$mode" --target "$target" \
            --verifier "$OSAKA_RELEASE_BIN" \
            --package-a "$TTS_PROOF_PACKAGE_A" --sha-a "$TTS_PROOF_SHA_A" \
            --package-b "$TTS_PROOF_PACKAGE_B" --sha-b "$TTS_PROOF_SHA_B"
    done
    osaka_termux_check env PYTHONPATH=tests python -B -m unittest -v \
        test_tts_native_process.PinnedControls.test_old_worker_still_responding_on_its_private_socket \
        test_tts_native_shared_cache.LiveSharedCache.test_shortened_file_before_first_read_in_b
    echo "Resultado geral = $rc | Log = $log" | tee -a "$log"
    return "$rc"
}

osaka_termux_verify "$@" </dev/null
