from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from cogs.terminal_fun.anuncios_tts import DIA, HistoricoAnunciosTTS, ler_autodelete
from cogs.tts.uso_para_anuncios import registrar_reproducao_tts


class AnunciosTTSTests(unittest.TestCase):
    agora = 1_796_200_000.0

    def setUp(self):
        pasta = tempfile.TemporaryDirectory()
        self.addCleanup(pasta.cleanup)
        self.banco = HistoricoAnunciosTTS(Path(pasta.name) / "anuncios" / "historico.sqlite3")
        self.banco.iniciar()

    def test_elege_por_uso_real_e_exige_sintese_recente(self):
        recente = self.agora - DIA
        semana_passada = self.agora - 8 * DIA
        expirada = self.agora - 31 * DIA
        self.banco.registrar_uso([
            ("1", "1", "11", semana_passada, semana_passada),
            ("1", "1", "11", recente, recente),  # pedaço repetido da mesma mensagem
            ("2", "1", "11", None, recente),
            ("3", "1", "12", None, recente),
            ("4", "1", "12", None, recente - 10),
            ("5", "1", "13", recente, None),  # sintetizou sem áudio na call
            ("6", "2", "21", None, recente),  # servidor com somente cache
            ("7", "3", "31", expirada, expirada),
            ("8", "3", "31", None, recente),
            ("9", "4", "41", recente, None),
        ])
        self.assertEqual(self.banco.canais_por_uso(self.agora), {1: [12, 11]})

    def test_expiracao_retomada_e_entrega_incerta_sem_reenvio_apos_reinicio(self):
        self.banco.criar("a", "Atualização", 60, (91, 92), [(1, 11), (2, 21), (3, 31)], 2)
        confirmada, incerta = self.banco.reservar_envios(2)
        self.banco.concluir_envio(confirmada["entrega_id"], "enviado", self.agora, canal=11, mensagem=111)
        reaberto = HistoricoAnunciosTTS(self.banco.caminho)
        reaberto.iniciar()
        falta, = reaberto.reservar_envios(3)
        self.assertEqual(falta["servidor"], "3")
        self.assertNotEqual(falta["entrega_id"], incerta["entrega_id"])
        reaberto.concluir_envio(falta["entrega_id"], "ignorado", self.agora)
        resumo, = reaberto.resumos()
        self.assertEqual((resumo["enviados"], resumo["ignorados"], resumo["falhas"]), (1, 3, 1))
        self.assertFalse(reaberto.exclusoes_vencidas(self.agora + 59, 6))
        exclusiva, = reaberto.exclusoes_vencidas(self.agora + 60, 6)
        self.assertEqual((exclusiva["canal"], exclusiva["mensagem"]), ("11", "111"))
        reaberto.concluir_exclusao(exclusiva["entrega_id"])
        self.assertFalse(reaberto.exclusoes_vencidas(self.agora + 120, 6))

    def test_recolhe_entrega_em_andamento_e_cancela_as_pendentes(self):
        self.banco.criar("b", "Atualização", 0, (91, 92), [(1, 11), (2, 21)], 0)
        enviando, = self.banco.reservar_envios(1)
        self.assertTrue(self.banco.recolher("b", self.agora))
        self.assertFalse(self.banco.reservar_envios(1))
        self.banco.concluir_envio(enviando["entrega_id"], "enviado", self.agora, canal=11, mensagem=111)
        excluir, = self.banco.exclusoes_vencidas(self.agora, 6)
        self.assertEqual(excluir["mensagem"], "111")

    def test_recibos_de_cache_ou_reproducao_incompleta(self):
        bot = SimpleNamespace(record_tts_announcement_usage=Mock())
        item = object()
        recibo = {"ok": True, "engine": "piper-cache", "first_frame_observed": True}
        registrar_reproducao_tts(bot, item, {"ok": True, "worker_result": recibo}, worker_sintetiza=True)
        bot.record_tts_announcement_usage.assert_called_once_with(item, sintetizado=False, reproduzido=True)
        bot.record_tts_announcement_usage.reset_mock()
        registrar_reproducao_tts(bot, item, {**recibo, "ok": False}, worker_sintetiza=True)
        registrar_reproducao_tts(bot, item, {**recibo, "first_frame_observed": False}, worker_sintetiza=True)
        bot.record_tts_announcement_usage.assert_not_called()
        registrar_reproducao_tts(bot, item, {**recibo, "engine": "piper"}, worker_sintetiza=True)
        bot.record_tts_announcement_usage.assert_called_once_with(item, sintetizado=True, reproduzido=True)

    def test_limites_do_autodelete(self):
        self.assertEqual(ler_autodelete("48h"), 2 * DIA)
        self.assertEqual(ler_autodelete("30d"), 30 * DIA)
        for valor in ("", "0m", "31d", "-30m", "5 semanas"):
            with self.subTest(valor=valor), self.assertRaises(ValueError):
                ler_autodelete(valor)
