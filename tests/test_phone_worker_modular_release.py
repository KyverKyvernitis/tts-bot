"""Build local release fixtures and exercise the original bootstrap 1.0.0."""
import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

import pytest

ROOT = Path(__file__).resolve().parents[1]
PHONE = ROOT / "deploy/termux/phone-worker"
BOOTSTRAP_100 = ROOT / "tests/fixtures/phone_worker_bootstrap_1_0_0.py"
BOOTSTRAP_SHA = "c103058fab021b591e6af384379da8183646a9a29033160c96791bebcd829aa5"
NEW_FILES = {"phone_worker_runtime/__init__.py", "phone_worker_runtime/config.py",
             "phone_worker_runtime/telemetry.py", "phone_worker_runtime/control_plane.py",
             "phone_worker_runtime/voice_state.py", "phone_worker_runtime/tts_policy.py", "phone_worker_runtime/tts_cache.py", "phone_worker_runtime/tts_android.py", "phone_worker_runtime/tts_providers.py", "phone_worker_runtime/pcm_io.py",
             "cogs/__init__.py", "cogs/musica/__init__.py",
             "phone_worker_runtime/native_tts.py",
             "phone_worker_runtime/tts_piper.py",
             "cogs/musica/runtime_telefone/agente/configuracao.py",
             "cogs/musica/runtime_telefone/agente/ciclo_vida.py",
             "cogs/musica/runtime_telefone/agente/correspondencia.py",
             "cogs/musica/runtime_telefone/agente/utilitarios.py",
             "cogs/musica/runtime_telefone/agente/estado.py",
             "cogs/musica/runtime_telefone/agente/efeitos.py",
             "cogs/musica/runtime_telefone/agente/mixer_pcm.py",
             "cogs/musica/runtime_telefone/agente/buffer_pcm.py",
             "cogs/musica/runtime_telefone/agente/preparacao_audio.py",
             "cogs/musica/runtime_telefone/agente/validade_stream.py",
             "cogs/musica/runtime_telefone/agente/archive_manifest.py",
             "cogs/musica/runtime_telefone/agente/archive_ogg.py",
             "cogs/musica/runtime_telefone/agente/archive_pipeline.py",
             "cogs/musica/runtime_telefone/agente/archive_staging.py",
             "cogs/musica/runtime_telefone/agente/audio_segmentado.py",
             "cogs/musica/runtime_telefone/agente/resolucao.py",
    "cogs/musica/runtime_telefone/agente/ytdlp_quente.py",
             "cogs/musica/runtime_telefone/agente/reproducao.py",
             "cogs/musica/runtime_telefone/agente/tts.py",
             "cogs/musica/runtime_telefone/agente/servidor.py",
             "cogs/musica/runtime_telefone/ponte_worker/__init__.py",
             "cogs/musica/runtime_telefone/ponte_worker/configuracao.py",
             "cogs/musica/runtime_telefone/ponte_worker/control_plane.py",
             "cogs/musica/runtime_telefone/ponte_worker/streams.py",
             "cogs/musica/runtime_telefone/ponte_worker/resolucao.py",
             "cogs/musica/runtime_telefone/ponte_worker/proxy.py",
             "cogs/musica/runtime_telefone/ponte_worker/telemetria.py",
             "cogs/musica/runtime_telefone/ponte_worker/voz_compartilhada.py",
             "cogs/musica/runtime_telefone/ponte_worker/servico.py",
             "cogs/musica/runtime_telefone/termux/integracao-worker.sh",
             "cogs/musica/runtime_telefone/termux/iniciar-agente-musica.sh",
             "teto_renderer/ptbr_g2p.py", "teto_renderer/pururu_profile.py"}


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def publisher(tmp_path, monkeypatch):
    module = load("phone_modular_release_publisher", ROOT / "scripts/core-worker-automation.py")
    monkeypatch.setattr(module, "AGENT_RELEASE_ROOT", tmp_path / "release")
    monkeypatch.setattr(module, "_public_base_url", lambda: "https://vps.invalid")
    return module


def original_bootstrap():
    assert hashlib.sha256(BOOTSTRAP_100.read_bytes()).hexdigest() == BOOTSTRAP_SHA
    module = load("phone_original_bootstrap_100", BOOTSTRAP_100)
    assert module.BOOTSTRAP_VERSION == "1.0.0" and module.DEFAULT_MAX_MEMBERS == 64
    return module


def source_copy(tmp_path, monkeypatch, publisher):
    root = tmp_path / "source"
    phone = root / "deploy/termux/phone-worker"
    shutil.copytree(PHONE, phone, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(ROOT / "cogs/musica/runtime_telefone", root / "cogs/musica/runtime_telefone")
    shutil.copy2(ROOT / "cogs/__init__.py", root / "cogs/__init__.py")
    shutil.copy2(ROOT / "cogs/musica/__init__.py", root / "cogs/musica/__init__.py")
    # Espelha o layout instalado para o hash calculado pelo próprio worker.
    shutil.copytree(root / "cogs", phone / "cogs")
    monkeypatch.setattr(publisher, "ROOT", root)
    monkeypatch.setattr(publisher, "PHONE_WORKER_CANONICAL_ROOT", phone.resolve())
    return phone


def test_music_agent_release_list_covers_every_canonical_python_module(publisher):
    prefix = "cogs/musica/runtime_telefone/agente/"
    canonical = {
        str(path.relative_to(ROOT)).replace(os.sep, "/")
        for path in (ROOT / prefix).glob("*.py")
    }
    published = {name for name, _mode in publisher.PHONE_WORKER_FILES if name.startswith(prefix) and name.endswith(".py")}
    # O pacote agente é um namespace no release; __init__ contém só docstring.
    assert published == canonical - {prefix + "__init__.py"}


def test_installation_files_stay_in_checkout_outside_runtime_release(publisher):
    runtime_files = {name for name, _mode in publisher.PHONE_WORKER_FILES}
    installation_files = {name for name, _mode in publisher.PHONE_WORKER_INSTALLATION_FILES}
    assert not runtime_files & installation_files
    assert len(runtime_files) + 1 == original_bootstrap().DEFAULT_MAX_MEMBERS
    assert installation_files == publisher.PHONE_WORKER_SOURCE_HASH_EXCLUDED
    for name in installation_files:
        assert publisher._phone_worker_source_path(PHONE, name).is_file()


def test_complete_modular_release_is_accepted_by_original_bootstrap(publisher, tmp_path):
    bootstrap = original_bootstrap()
    payload = publisher._build_worker_update_payload()
    latest = publisher._publish_phone_worker_release(payload)
    outer = bootstrap._validate_manifest(latest, "https://vps.invalid")
    archive = publisher.AGENT_RELEASE_ROOT / "releases" / (outer["source_hash"] + ".zip")
    with zipfile.ZipFile(archive) as z:
        members = set(z.namelist())
        assert NEW_FILES <= members
        assert "phone_worker_runtime/tts_piper.py" in members
        assert "cogs/musica/runtime_telefone/agente/__init__.py" not in members
        assert "cogs/musica/runtime_telefone/termux/__init__.py" not in members
        assert members == {name for name, _ in publisher.PHONE_WORKER_FILES} | {"phone-worker-release.json"}
        assert len(z.infolist()) == len(publisher.PHONE_WORKER_FILES) + 1 <= bootstrap.DEFAULT_MAX_MEMBERS
        assert sum(info.file_size for info in z.infolist()) <= bootstrap.DEFAULT_MAX_EXPANDED_BYTES
    assert archive.stat().st_size <= bootstrap.DEFAULT_MAX_ARCHIVE_BYTES
    staging = tmp_path / "staging"
    extracted = bootstrap._extract_and_validate(archive, staging, outer)
    assert extracted["members"] == len(publisher.PHONE_WORKER_FILES)
    for name, mode in publisher.PHONE_WORKER_FILES:
        assert (staging / name).read_bytes() == publisher._phone_worker_source_path(PHONE, name).read_bytes()
        assert (staging / name).stat().st_mode & 0o777 == mode
    # Import the extracted entrypoint from an unrelated working directory,
    # with site-packages disabled: no accidental imports from the source tree.
    env = os.environ.copy()
    env.update(PHONE_WORKER_RELEASE_DIR=str(staging), PHONE_WORKER_DIR=str(tmp_path / "install"),
               PHONE_WORKER_ENV=str(tmp_path / "absent.env"), PHONE_WORKER_STATE_DIR=str(tmp_path / "state"),
               MUSIC_AGENT_AUTO_TOKEN="0", PYTHONDONTWRITEBYTECODE="1")
    code = r'''
import importlib.util, sys
from pathlib import Path
# O launcher executa phone_worker.py como script, com a release em sys.path.
sys.path.insert(0, str(Path(sys.argv[1]).resolve().parent))
spec = importlib.util.spec_from_file_location("release_phone", sys.argv[1])
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)
assert worker._PHONE_WORKER_CONFIG_MODULE is None
assert worker._PHONE_WORKER_TELEMETRY_MODULE is None
assert worker._PHONE_WORKER_CONTROL_PLANE_MODULE is None
assert worker._PHONE_WORKER_VOICE_STATE_MODULE is None
assert worker._PHONE_WORKER_TTS_POLICY_MODULE is None
assert worker._PHONE_WORKER_TTS_CACHE_MODULE is None
assert worker._PHONE_WORKER_TTS_ANDROID_MODULE is None
assert worker._PHONE_WORKER_TTS_PROVIDERS_MODULE is None
assert worker._PHONE_WORKER_PCM_IO_MODULE is None
assert worker._safe_env_key(" CONFIG_KEY ") == "CONFIG_KEY"
assert worker._phone_worker_source_hash() == sys.argv[2]
worker._run_json_command = lambda *a, **kw: {"level": 37}
assert worker._battery_snapshot()["level"] == 37
assert worker._phone_worker_telemetry_module().__file__.startswith(str(worker.Path(sys.argv[1]).parent))
assert worker._phone_worker_control_plane_module().__file__.startswith(str(worker.Path(sys.argv[1]).parent))
assert worker._phone_worker_voice_state_module().__file__.startswith(str(worker.Path(sys.argv[1]).parent))
assert worker._phone_worker_tts_policy_module().__file__.startswith(str(worker.Path(sys.argv[1]).parent))
assert worker._phone_worker_tts_cache_module().__file__.startswith(str(worker.Path(sys.argv[1]).parent))
assert worker._phone_worker_tts_android_module().__file__.startswith(str(worker.Path(sys.argv[1]).parent))
assert worker._phone_worker_tts_providers_module().__file__.startswith(str(worker.Path(sys.argv[1]).parent))
assert worker._phone_worker_pcm_io_module().__file__.startswith(str(worker.Path(sys.argv[1]).parent))
assert worker._phone_worker_tts_piper_module().__file__.startswith(str(worker.Path(sys.argv[1]).parent))
import cogs.musica.runtime_telefone.agente as music_agent
assert music_agent.__file__ is None
assert worker._native_tts_bridge_module().__file__.startswith(str(worker.Path(sys.argv[1]).parent))
assert worker._PHONE_WORKER_MUSIC_BRIDGE_MODULES == {}
music_streams = worker._phone_worker_music_bridge_module("streams")
assert music_streams._MUSIC_PCM_PREPARATIONS == {}
assert music_streams.__file__.startswith(str(worker.Path(sys.argv[1]).parent))
assert worker._tts_agent_normalize_engine("google-cloud") == "gtts"
assert worker._TETO_RENDERER is None
import importlib
termux = importlib.import_module("cogs.musica.runtime_telefone.termux")
assert termux.__file__ is None
assert (worker.Path(next(iter(termux.__path__))) / "iniciar-agente-musica.sh").is_file()
assert (worker.Path(next(iter(termux.__path__))) / "integracao-worker.sh").is_file()
'''
    result = subprocess.run([sys.executable, "-S", "-c", code, str(staging / "phone_worker.py"), outer["source_hash"]],
                            env=env, cwd=tmp_path, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr
    help_result = subprocess.run([sys.executable, "-S", str(staging / "phone_worker.py"), "--help"],
                                 env=env, cwd=tmp_path, capture_output=True, text=True, timeout=10)
    assert help_result.returncode == 0, help_result.stdout + help_result.stderr

    # Import a runtime module from the extracted release with the source tree
    # unavailable. This catches local dependencies omitted from PHONE_WORKER_FILES.
    resolver_code = r'''
import sys
sys.path.insert(0, sys.argv[1])
from cogs.musica.runtime_telefone.agente.resolucao import ResolucaoMixin
from cogs.musica.runtime_telefone.agente.correspondencia import avaliar_correspondencia
from cogs.musica.runtime_telefone.agente.efeitos import velocidade
from cogs.musica.runtime_telefone.agente import archive_manifest, archive_ogg, archive_staging, archive_pipeline, audio_segmentado
import cogs.musica.runtime_telefone.termux as termux_launchers
assert ResolucaoMixin is not None and callable(avaliar_correspondencia)
assert velocidade(nightcore=True) == 1.25
from pathlib import Path
assert termux_launchers.__file__ is None
launcher_root = Path(next(iter(termux_launchers.__path__)))
assert launcher_root.is_relative_to(Path(sys.argv[1]))
for filename in ("integracao-worker.sh", "iniciar-agente-musica.sh"):
    assert (launcher_root / filename).is_file()
    assert (launcher_root / filename).stat().st_mode & 0o777 == 0o755
for module in (archive_manifest, archive_ogg, archive_staging, archive_pipeline, audio_segmentado):
    assert Path(module.__file__).is_relative_to(Path(sys.argv[1]))
'''
    resolver_result = subprocess.run(
        [sys.executable, "-c", resolver_code, str(staging)],
        cwd=tmp_path, capture_output=True, text=True, timeout=10,
    )
    assert resolver_result.returncode == 0, resolver_result.stdout + resolver_result.stderr


def test_piper_http_task_works_from_extracted_release_with_rust_enabled(publisher, tmp_path, monkeypatch):
    """O ZIP instalado precisa responder /task sem delegar Piper ao Rust."""
    from http.server import ThreadingHTTPServer
    from threading import Thread
    from urllib.request import Request, urlopen
    import base64
    import wave

    bootstrap = original_bootstrap()
    latest = publisher._publish_phone_worker_release(publisher._build_worker_update_payload())
    outer = bootstrap._validate_manifest(latest, "https://vps.invalid")
    archive = publisher.AGENT_RELEASE_ROOT / "releases" / (outer["source_hash"] + ".zip")
    staging = tmp_path / "release-installed"
    bootstrap._extract_and_validate(archive, staging, outer)
    assert not (staging / "cogs/musica/runtime_telefone/agente/__init__.py").exists()
    assert (staging / "phone_worker_runtime/tts_piper.py").is_file()

    cli = tmp_path / "piper"
    cli.write_text('''#!/usr/bin/env python3
import array, pathlib, sys
args = sys.argv[1:]
pathlib.Path(args[args.index("-f") + 1]).write_bytes(array.array("f", [0.15] * 2000).tobytes())
''')
    cli.chmod(0o755)
    model = tmp_path / "pt_BR-faber-medium.onnx"
    model.write_bytes(b"mock-model")
    (tmp_path / (model.name + ".json")).write_text('{"audio":{"sample_rate":22050}}')
    voices = tmp_path / "piper-termux-teste" / "voices"
    voices.mkdir(parents=True)
    shutil.copyfile(model, voices / "pt_BR-dii-medium.onnx")
    shutil.copyfile(Path(str(model) + ".json"), voices / "pt_BR-dii-medium.onnx.json")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PHONE_WORKER_PIPER_BIN", str(cli))
    monkeypatch.setenv("PHONE_WORKER_PIPER_MODEL", str(model))
    monkeypatch.setenv("PHONE_WORKER_PIPER_CONFIG", str(model) + ".json")
    monkeypatch.setenv("PHONE_WORKER_PIPER_ENABLED", "true")
    monkeypatch.setenv("PHONE_WORKER_PIPER_OUTPUT_FORMAT", "wav")
    monkeypatch.setenv("TTS_NATIVE_WORKER", "1")
    monkeypatch.setenv("PHONE_WORKER_RELEASE_DIR", str(staging))

    worker = load("release_piper_worker", staging / "phone_worker.py")
    assert worker._native_tts_enabled()
    assert worker._phone_worker_source_hash() == outer["source_hash"]
    assert worker._phone_worker_tts_piper_module().__file__.startswith(str(staging))

    with ThreadingHTTPServer(("127.0.0.1", 0), worker.WorkerHandler) as server:
        server.worker_token = "test-token"
        server.max_body_bytes = 1024 * 1024
        server.max_output_bytes = 1024 * 1024
        server.job_timeout = 15
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            payload = {"task": "tts_synthesize_piper", "text": "Teste Piper", "cache_mode": "bypass"}
            request = Request(
                f"http://127.0.0.1:{server.server_address[1]}/task",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Authorization": "Bearer test-token", "Content-Type": "application/json"},
            )
            with urlopen(request, timeout=10) as response:
                assert response.status == 200
                answer = json.load(response)
        finally:
            server.shutdown()
            thread.join(timeout=3)
    assert answer["ok"] is True and answer["engine"] == "piper"
    assert answer["audio_format"] == "wav" and answer["size"] > 44
    audio = base64.b64decode(answer["data_b64"])
    with wave.open(__import__("io").BytesIO(audio), "rb") as wav:
        assert wav.getnframes() == 2000 and wav.getframerate() == 22050


def test_teto_g2p_dependency_is_in_immutable_runtime_release(publisher, tmp_path):
    bootstrap = original_bootstrap()
    latest = publisher._publish_phone_worker_release(publisher._build_worker_update_payload())
    outer = bootstrap._validate_manifest(latest, "https://vps.invalid")
    archive = publisher.AGENT_RELEASE_ROOT / "releases" / (outer["source_hash"] + ".zip")
    staging = tmp_path / "teto-runtime"
    bootstrap._extract_and_validate(archive, staging, outer)

    code = r'''
import sys
sys.path.insert(0, sys.argv[1])
from types import SimpleNamespace
from teto_renderer import TetoRenderer
from teto_renderer.phonemizer import phonemize
from teto_renderer.ptbr_g2p import g2p_word
assert TetoRenderer is not None
assert g2p_word("Brasil").phonemes == ("b", "r", "a", "z", "i", "w")
available = {"- br", "ra", "a zi", "i w"}
def resolve(candidates):
    for candidate in candidates:
        if candidate in available:
            return SimpleNamespace(alias=candidate)
    return None
moras = phonemize("Brasil", resolve_alias=resolve, voicebank_profile="english-cvvc")
assert [m.candidates[0] for m in moras] == ["- br", "ra", "a zi", "i w"]
assert not any(m.role == "epenthetic" for m in moras)
'''
    result = subprocess.run(
        [sys.executable, "-c", code, str(staging)],
        cwd=tmp_path, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("module_file", ["config.py", "telemetry.py", "control_plane.py", "voice_state.py", "tts_policy.py", "tts_cache.py", "tts_android.py", "tts_piper.py", "tts_providers.py", "pcm_io.py"])
def test_module_only_edit_changes_runtime_hash_and_immutable_release(publisher, tmp_path, monkeypatch, module_file):
    phone = source_copy(tmp_path, monkeypatch, publisher)
    worker = load("phone_source_hash_live", phone / "phone_worker.py")
    monkeypatch.setenv("PHONE_WORKER_RELEASE_DIR", str(phone))
    first = publisher._publish_phone_worker_release(publisher._build_worker_update_payload())
    assert worker._phone_worker_source_hash() == first["source_hash"]
    first_zip = publisher.AGENT_RELEASE_ROOT / "releases" / (first["source_hash"] + ".zip")
    original = first_zip.read_bytes()
    module = phone / "phone_worker_runtime" / module_file
    module.write_text(module.read_text() + "\n# module-only release edit\n")
    second = publisher._publish_phone_worker_release(publisher._build_worker_update_payload())
    assert second["source_hash"] != first["source_hash"]
    assert worker._phone_worker_source_hash() == second["source_hash"]
    assert second["sha256"] != first["sha256"] and second["url"] != first["url"]
    assert first_zip.read_bytes() == original


@pytest.mark.parametrize("missing", sorted(NEW_FILES))
def test_missing_new_module_prevents_release(publisher, tmp_path, monkeypatch, missing):
    phone = source_copy(tmp_path, monkeypatch, publisher)
    source_path = publisher._phone_worker_source_path(phone, missing)
    source_path.unlink()
    if missing in publisher.PHONE_WORKER_SOURCE_HASH_EXCLUDED:
        assert publisher._hash_phone_worker_files(phone)
    else:
        assert publisher._hash_phone_worker_files(phone) == ""
    with pytest.raises(RuntimeError, match="arquivos obrigatórios"):
        publisher._build_worker_update_payload()
    assert not publisher.AGENT_RELEASE_ROOT.exists()


@pytest.mark.parametrize("ancestor", [False, True])
def test_module_symlink_cannot_publish_bytes_outside_source(publisher, tmp_path, monkeypatch, ancestor):
    phone = source_copy(tmp_path, monkeypatch, publisher)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "config.py").write_text("PRIVATE_OUTSIDE = True\n")
    (outside / "__init__.py").write_text("# outside\n")
    if ancestor:
        shutil.rmtree(phone / "phone_worker_runtime")
        (phone / "phone_worker_runtime").symlink_to(outside, target_is_directory=True)
    else:
        (phone / "phone_worker_runtime/config.py").unlink()
        (phone / "phone_worker_runtime/config.py").symlink_to(outside / "config.py")
    with pytest.raises(ValueError, match="link|raiz"):
        publisher._build_worker_update_payload()
    with pytest.raises(ValueError, match="link|raiz"):
        publisher._hash_phone_worker_files(phone)
    assert not publisher.AGENT_RELEASE_ROOT.exists()


def inline_files(count, raw=b"# harmless fixture\n"):
    return {"version": "1.11.6", "source_hash": "c" * 64, "files": [
        {"target": f"module/file_{i}.py", "mode": 0o644, "sha256": hashlib.sha256(raw).hexdigest(),
         "data_b64": base64.b64encode(raw).decode()} for i in range(count)]}


def test_publisher_counts_internal_manifest_in_old_bootstrap_member_budget(publisher):
    bootstrap = original_bootstrap()
    with pytest.raises(ValueError, match="membros"):
        publisher._publish_phone_worker_release(inline_files(bootstrap.DEFAULT_MAX_MEMBERS))
    assert not publisher.AGENT_RELEASE_ROOT.exists()


@pytest.mark.parametrize("target", ["phone-worker-release.json", "module/file\x00alias.py"])
def test_publisher_rejects_reserved_manifest_and_truncated_zip_names(publisher, target):
    payload = inline_files(1)
    payload["files"][0]["target"] = target
    with pytest.raises(ValueError, match="caminho inválido"):
        publisher._publish_phone_worker_release(payload)
    assert not publisher.AGENT_RELEASE_ROOT.exists()


@pytest.mark.parametrize("budget", ["EXPANDED", "ARCHIVE"])
def test_oversized_release_does_not_replace_latest_or_leave_temporary(publisher, monkeypatch, budget):
    latest = publisher._publish_phone_worker_release(publisher._build_worker_update_payload())
    latest_bytes = (publisher.AGENT_RELEASE_ROOT / "latest.json").read_bytes()
    monkeypatch.setattr(publisher, "PHONE_WORKER_RELEASE_MAX_" + budget + "_BYTES", 16, raising=False)
    with pytest.raises(ValueError, match="limite"):
        publisher._publish_phone_worker_release(inline_files(1, os.urandom(256)))
    assert (publisher.AGENT_RELEASE_ROOT / "latest.json").read_bytes() == latest_bytes
    release_dir = publisher.AGENT_RELEASE_ROOT / "releases"
    assert not list(release_dir.glob("*.tmp"))
    assert not (release_dir / ("c" * 64 + ".zip")).exists()
    assert (release_dir / (latest["source_hash"] + ".zip")).is_file()
