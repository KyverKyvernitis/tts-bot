"""Verificações estáticas do modal Piper e da proteção da sessão Discord."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_modal_opcoes_iguais_a_edge():
    modal = (ROOT / "cogs/tts/interface/modal_piper.py").read_text()
    for name in ("Bem mais lenta", "Mais lenta", "Normal", "Mais rápida", "Bem mais rápida",
                 "Bem mais grave", "Mais grave", "Mais agudo", "Bem mais agudo"):
        assert name in modal
    for val in ('"0.5"', '"0.75"', '"1.0"', '"1.25"', '"1.5"', '"-4"', '"-2"', '"0"', '"2"', '"4"'):
        assert val in modal
    assert "Voz feminina" in modal
    assert "Selecionar voz" not in modal
    assert 'Valores personalizados' not in modal


def test_piper_erro_de_audio_nao_reseta_call():
    audio = (ROOT / "cogs/tts/audio.py").read_text()
    assert 'item.engine == "piper" and not self._is_voice_disconnected_error(exc)' in audio
    assert '[tts_piper] falha de áudio sem reset da call' in audio
    assert 'speech_seconds / piper_speed' in audio


def test_default_feminina_em_todos_os_caminhos():
    assert 'TTS_PIPER_MODEL_NAME = "pt_BR-dii-medium"' in (ROOT / 'config.py').read_text()
    for rel in ('db.py', 'cogs/tts/mensagens/preparacao.py', 'cogs/tts/audio.py', 'cogs/tts/streaming.py'):
        source = (ROOT / rel).read_text()
        assert "TTS_PIPER_MODEL_NAME" in source
        assert "pt_BR-miro-high" not in source
