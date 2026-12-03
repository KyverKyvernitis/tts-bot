"""Regressões de personalização do Piper, sem dependência de Discord no teste."""
import importlib.util
import math
from pathlib import Path
import wave

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _piper_module():
    path = ROOT / 'deploy/termux/phone-worker/phone_worker_runtime/tts_piper.py'
    spec = importlib.util.spec_from_file_location('piper_settings_fixture', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize('speed,pitch', [('0.7', '-4'), ('1.0', '0'), ('1.15', '2'), ('1.5', '4')])
def test_piper_values_validos(speed, pitch):
    assert _piper_module().normalize_audio_settings(speed, pitch) == (float(speed), float(pitch))


@pytest.mark.parametrize('speed,pitch', [('0', '0'), ('1.6', '0'), ('1', '5'), ('nan', '0'), ('1', 'inf')])
def test_piper_values_invalidos(speed, pitch):
    with pytest.raises(ValueError):
        _piper_module().normalize_audio_settings(speed, pitch)


def test_dsp_piper_respeita_velocidade_e_cria_wav(tmp_path):
    import array
    import shutil
    if not shutil.which('ffmpeg'):
        pytest.skip('FFmpeg ausente')
    path = tmp_path / 'original.wav'
    samples = array.array('h', [int(9000 * math.sin(i * math.pi / 25)) for i in range(22050)])
    with wave.open(str(path), 'wb') as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(22050)
        f.writeframes(samples.tobytes())
    _piper_module().apply_audio_settings(path, 1.15, 2)
    with wave.open(str(path), 'rb') as f:
        assert f.getnchannels() == 1
        assert f.getframerate() == 22050
        assert f.getsampwidth() == 2
        assert 18000 < f.getnframes() < 20500


def test_launcher_expoe_piper_com_modal_proprio():
    source = (ROOT / 'cogs/tts/interface/visao_lancador_publico.py').read_text()
    assert source.index('motor="edge"') < source.index('motor="gtts"') < source.index('motor="piper"')
    piper_handler = source[source.index('if acao == "piper":'):source.index('if acao == "teto":')]
    assert 'response.send_modal' in piper_handler
    assert '_enviar_modal_fallback' not in piper_handler


def test_cache_por_preferencias_e_roteamento():
    audio = (ROOT / 'cogs/tts/audio.py').read_text()
    stream = (ROOT / 'cogs/tts/streaming.py').read_text()
    worker = (ROOT / 'deploy/termux/phone-worker/phone_worker.py').read_text()
    assert '{item.piper_speed}|{item.piper_pitch}' in audio
    assert "'pitch_semitones': str(getattr(job.item, 'piper_pitch'" in stream
    assert 'audio_settings=settings' in worker
    assert 'stream_pcm_customized(' in worker


def test_modal_piper_sem_campos_personalizados_ou_descricoes_redundantes():
    source = (ROOT / 'cogs/tts/interface/modal_piper.py').read_text()
    assert '"custom"' not in source
    assert 'Valores personalizados' not in source
    assert 'criar_entrada_texto_modal' not in source
    assert 'description="Controla' not in source
    assert 'description="Ajuste' not in source
    assert '"1.0"' in source and '"0"' in source
    assert 'speed not in VELOCIDADES or pitch not in TONS' in source


@pytest.mark.parametrize("speed,pitch", [(0.5, 4), (1.25, -2)])
def test_ajustes_entregam_audio_antes_do_fim_da_sintese(tmp_path, monkeypatch, speed, pitch):
    import array
    import shutil
    import threading
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg ausente")
    module = _piper_module()
    rate = 22050
    samples = array.array("h", (int(9000 * math.sin(i * math.pi / 25)) for i in range(rate))).tobytes()
    expected = tmp_path / "referencia.wav"
    with wave.open(str(expected), "wb") as wav:
        wav.setparams((1, 2, rate, 0, "NONE", ""))
        wav.writeframes(samples * 2)
    module.apply_audio_settings(expected, speed, pitch)
    release_tail = threading.Event()

    def synthesize(*args, **kwargs):
        yield rate, samples
        if not release_tail.wait(4):
            raise AssertionError("o filtro esperou a última frase")
        yield rate, samples

    monkeypatch.setattr(module, "stream_pcm", synthesize)
    source = module.stream_pcm_customized("Teste", "", "", speed=speed, pitch_semitones=pitch, timeout_seconds=7)
    try:
        first_rate, first = next(source)
        assert first_rate == rate and len(first) >= 2 and len(first) % 2 == 0
        release_tail.set()
        actual = first + b"".join(pcm for _, pcm in source)
    finally:
        release_tail.set()
        source.close()
    with wave.open(str(expected), "rb") as wav:
        assert actual == wav.readframes(wav.getnframes())


def test_pcm16_em_blocos_preserva_amostras():
    import array
    import ctypes
    import io
    import struct
    import sys
    module = _piper_module()
    values = [-2, -1, -0.5, 0, 0.5, 1, 2, math.nan, math.inf, -math.inf] * 2500
    native = (ctypes.c_float * len(values))(*values)
    chunk = module._AudioChunk(samples=native, num_samples=len(values), sample_rate=22050, is_last=True)
    output = io.BytesIO()
    module._send_pcm(output, chunk, 22050)
    output.seek(0)
    blocks = []
    while tag := output.read(1):
        assert tag == b"D"
        size, = struct.unpack("!I", output.read(4))
        blocks.append(output.read(size))
    assert len(blocks[0]) == 4410 and len(blocks) > 1
    expected = array.array("h", [-32767, -32767, -16383, 0, 16383, 32767, 32767, 0, 0, 0] * 2500)
    if sys.byteorder != "little":
        expected.byteswap()
    assert b"".join(blocks) == expected.tobytes()


def test_cancelar_stream_personalizado_libera_o_produtor(monkeypatch):
    import shutil
    import threading
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg ausente")
    module = _piper_module()
    finished = threading.Event()

    def synthesize(*args, **kwargs):
        try:
            while True:
                yield 22050, b"\x00\x10" * 8192
        finally:
            finished.set()

    monkeypatch.setattr(module, "stream_pcm", synthesize)
    stream = module.stream_pcm_customized("Teste", "", "", speed=1.25, pitch_semitones=2)
    try:
        assert next(stream)[1]
    finally:
        stream.close()
    assert finished.wait(2)
