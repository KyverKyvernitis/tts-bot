"""Push de onboarding com HTTP local simulado. Nenhum token ou servidor real."""

from __future__ import annotations

import asyncio
import copy
import json
import sqlite3
import unittest
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import test_cmd_sincronizacao as base

from cogs.terminal_fun.sincronizacao import onboarding, visual
from cogs.terminal_fun.sincronizacao.estado import Aviso
from cogs.terminal_fun.sincronizacao.lote import Lote
from cogs.terminal_fun.sincronizacao.painel import Botao, Painel

A, B, AUTOR = base.A, base.B, base.AUTOR


def opcao(id_, titulo, canais=(), cargos=(), emoji=None):
    d = {
        "id": str(id_),
        "title": titulo,
        "description": None,
        "channel_ids": list(canais),
        "role_ids": list(cargos),
    }
    if emoji:
        d["emoji"] = {"id": None, "name": emoji, "animated": False}
    return d


def pergunta(id_, titulo, *opcoes):
    return {
        "id": str(id_),
        "title": titulo,
        "type": 0,
        "required": False,
        "in_onboarding": True,
        "single_select": True,
        "options": list(opcoes) or [opcao(id_ * 10, "Sim"), opcao(id_ * 10 + 1, "Não")],
    }


def config(guild, *perguntas):
    return {
        "guild_id": guild["id"],
        "enabled": False,
        "mode": 0,
        "prompts": list(perguntas),
        "default_channel_ids": [],
    }


class OnboardingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.caso = base.SincronizacaoTests()
        self.caso.addCleanup = self.addCleanup
        self.caso.setUp()
        self.a, self.b = self.caso.a, self.caso.b
        self.http = self.caso.http
        self.srv = self.caso.servico
        self.plano = self.caso.plano
        self.aplicar = self.caso.aplicar
        self.puts = []
        self.antes_put = None
        self.ignorar = False
        self.regenerar = False
        self.timeout = False
        self.original = self.http.request
        self.http.request = self.enviar
        for lado, offset in ((self.a, 100), (self.b, 200)):
            lado["features"] = ["COMMUNITY"]
            lado["onboarding"] = config(lado, pergunta(offset + 1, "Jogos"), pergunta(offset + 2, "Projetos"))
        self.x, self.y = self.a["onboarding"]["prompts"], self.b["onboarding"]["prompts"]

    def novo_id(self):
        self.http.proximo += 1
        return str(self.http.proximo)

    async def enviar(self, route, **kwargs):
        if route.method != "PUT" or not route.url.endswith("/onboarding"):
            return await self.original(route, **kwargs)
        destino = route.url.split("/")[-2]
        servidor = self.http.guilds[destino]
        dados = copy.deepcopy(kwargs["json"])
        self.assertTrue(kwargs["reason"].startswith("Osaka"))
        self.puts.append((destino, copy.deepcopy(dados)))
        if self.antes_put:
            self.antes_put()
        cfg = servidor["onboarding"]
        if self.ignorar:
            return dict(cfg, **dados)
        ids = {q["id"] for q in cfg["prompts"]}
        for q in dados.get("prompts", []):
            if isinstance(q["id"], int):
                q["id"] = self.novo_id()
            else:
                self.assertIn(q["id"], ids)
                if self.regenerar:
                    q["id"] = self.novo_id()
            for op in q["options"]:
                self.assertNotIn("emoji", op)
                if not op.get("id") or self.regenerar:
                    op["id"] = self.novo_id()
                if op.get("emoji_name"):
                    op["emoji"] = {
                        "id": op.pop("emoji_id", None),
                        "name": op.pop("emoji_name"),
                        "animated": op.pop("emoji_animated", False),
                    }
        cfg.update(dados)
        if self.timeout:
            raise TimeoutError()
        return copy.deepcopy(cfg)

    async def executar(self, p, indices=None):
        lote = await asyncio.wait_for(self.aplicar(p, indices), 3)
        self.assertFalse(lote.falhas or lote.aviso, (lote.falhas, lote.aviso))
        return lote

    async def push_completo(self, origem=A):
        return (await self.srv.preparar(origem, AUTOR, None, push=True))[0]

    def preparar_clone(self, *, criar=False, permissoes="3072"):
        self.y.clear()
        for lado, inicio in ((self.a, 300), (self.b, 400)):
            lado["roles"][0]["permissions"] = permissoes
            if lado is self.b and criar:
                continue
            lado["channels"].extend(
                {"id": str(inicio + i), "type": 0, "name": f"canal-{i}"} for i in range(6)
            )
            self.caso._cargo(lado, inicio + 10, "Participante", 1)
        self.a["onboarding"].update(enabled=True, default_channel_ids=[c["id"] for c in self.a["channels"]])
        self.x[0].update(type=1, single_select=False, required=True)
        self.x[0]["options"][0].update(role_ids=["310"], channel_ids=["300"], description="Detalhes")
        self.x[1].update(in_onboarding=False)
        self.x[1]["options"][1].update(channel_ids=["11"], emoji={"id": None, "name": "⭐"})

    async def test_push_completo_do_original_inclui_onboarding_e_rele_ids_criados(self):
        self.preparar_clone(criar=True)
        await self.plano(B, A)
        antes = copy.deepcopy(self.a)
        p = await self.push_completo()
        painel = Painel(self.srv, AUTOR, p, "push")
        self.assertEqual(len(p.onboarding), 3)
        self.assertTrue(p.onboarding <= painel.selecao)
        self.assertIn("0 → 7", str(painel.to_components()))
        painel._navegar("revisar", None)
        painel.montar()
        self.assertIn("Canais padrão", str(painel.to_components()))
        self.assertFalse(self.puts or self.http.escritas)
        lote = await self.executar(p, painel.selecao)
        self.assertEqual(self.a, antes)
        self.assertEqual(len(self.puts), 1)
        cfg = self.b["onboarding"]
        self.assertTrue(cfg["enabled"])
        self.assertEqual(set(cfg["default_channel_ids"]), {c["id"] for c in self.b["channels"]})
        self.assertEqual([q["title"] for q in cfg["prompts"]], ["Jogos", "Projetos"])
        x, y = cfg["prompts"]
        self.assertEqual(
            (x["type"], x["single_select"], x["required"], y["in_onboarding"]), (1, False, True, False)
        )
        self.assertEqual(x["options"][0]["role_ids"], [self.b["roles"][-1]["id"]])
        self.assertEqual(x["options"][0]["channel_ids"], [p.mapa["300"]])
        self.assertEqual(y["options"][1]["channel_ids"], ["22"])
        self.assertEqual(y["options"][1]["emoji"]["name"], "⭐")
        self.assertIn("Canais padrão **7**", str(visual.resultado(lote, p.destino).to_components()))
        self.assertNotIn("Jogos", str(visual.resultado(lote).to_components()))
        self.assertFalse((await self.push_completo()).onboarding)
        self.assertFalse((await self.push_completo(B)).onboarding)

    async def test_push_inverso_atualiza_respostas_modo_e_ordem_sem_atalho(self):
        self.preparar_clone()
        await self.plano(A, B)
        await self.executar(await self.push_completo())
        cfg = self.b["onboarding"]
        cfg["mode"] = 1
        cfg["prompts"][0]["options"][0].update(channel_ids=["22", "401"], role_ids=[])
        cfg["prompts"][0]["options"].reverse()
        cfg["prompts"].reverse()
        p = await self.push_completo(B)
        self.assertEqual(p.onboarding, p.selecionadas())
        await self.executar(p)
        self.assertEqual(self.a["onboarding"]["mode"], 1)
        self.assertEqual(self.a["onboarding"]["prompts"][0]["title"], "Projetos")
        op = self.a["onboarding"]["prompts"][1]["options"][1]
        self.assertEqual(op["channel_ids"], ["11", "301"])
        self.assertFalse(op["role_ids"])
        self.assertFalse((await self.push_completo()).onboarding)

    async def test_sem_permissao_de_conversa_salva_desativado_e_depois_ativa_sem_repetir(self):
        self.preparar_clone(permissoes="1024")
        await self.plano(B, A)
        p = await self.push_completo()
        lote = await self.executar(p)
        self.assertNotIn("enabled", self.puts[0][1])
        self.assertFalse(self.b["onboarding"]["enabled"])
        self.assertEqual(len(self.b["onboarding"]["default_channel_ids"]), 7)
        self.assertEqual(len(self.b["onboarding"]["prompts"]), 2)
        self.assertIn("Ativação pendente", lote.onboarding_pendente)
        self.assertIn("5 canais", Lote.ler(lote.serializar()).onboarding_pendente)
        self.assertIn("Push com pendências", str(visual.resultado(lote).to_components()))
        inverso = await self.push_completo(B)
        self.assertFalse(inverso.onboarding & inverso.selecionadas())
        self.a["roles"][0]["permissions"] = "3072"
        await self.executar(await self.push_completo())
        self.assertEqual(self.puts[1], (B, {"enabled": True}))
        self.assertFalse((await self.push_completo()).onboarding)

    async def test_push_completo_sem_vaga_copia_resposta_e_recupera_emoji_depois(self):
        self.preparar_clone()
        self.a["emojis"].append({"id": "51", "name": "cubo"})
        self.x[0]["options"][0]["emoji"] = {"id": "51", "name": "cubo"}
        self.b.update(premium_tier=0, emojis=[{"id": str(i), "name": f"e{i}"} for i in range(700, 750)])
        await self.plano(B, A)
        p = await self.push_completo()
        self.assertTrue(p.onboarding <= p.selecionadas())
        lote = await self.executar(p)
        self.assertIn("Emojis", lote.onboarding_pendente)
        op = self.b["onboarding"]["prompts"][0]["options"][0]
        self.assertEqual((op["role_ids"], op["channel_ids"]), (["410"], ["400"]))
        self.assertFalse({"emoji", "emoji_id", "emoji_name"}.intersection(op))
        p = await self.push_completo()
        self.assertTrue(p.onboarding)
        self.assertFalse(p.selecionadas() & p.onboarding)
        inverso = await self.push_completo(B)
        self.assertFalse(inverso.selecionadas() & inverso.onboarding)
        self.b["emojis"].pop()
        await self.executar(await self.push_completo())
        self.assertEqual(len(self.puts), 2)
        self.assertEqual(self.puts[1][1]["prompts"][0]["options"][0]["emoji_id"], self.b["emojis"][-1]["id"])
        self.assertFalse((await self.push_completo()).onboarding)

    async def test_push_completo_revisa_desativacao_exclusoes_conflitos_e_cargos_sensiveis(self):
        self.b["onboarding"].update(enabled=True, default_channel_ids=["22"])
        for lado, chave in ((self.a, 51), (self.b, 52)):
            self.caso._cargo(lado, chave, "Moderador", 1)["permissions"] = "8192"
        await self.plano(B, A)
        self.x[0]["options"][0]["role_ids"] = ["51"]
        self.x.pop()
        p = await self.push_completo()
        self.assertEqual(len(p.onboarding), 3)
        self.assertFalse(p.onboarding & p.selecionadas())
        self.assertTrue(any("moderação" in m.aviso for m in p.mudancas))
        self.y[0]["options"][0]["title"] = "Outro nome"
        p = await self.push_completo()
        self.assertTrue(any("também mudou" in m.aviso for m in p.mudancas))
        self.assertFalse(p.onboarding & p.selecionadas())
        self.assertFalse(self.puts or self.http.escritas)

    async def test_push_completo_sem_cargo_nao_remove_o_acesso_da_resposta(self):
        self.preparar_clone()
        self.x[0]["options"][0]["role_ids"] = ["987"]
        await self.plano(A, B)
        p = await self.push_completo()
        self.assertEqual(len(p.onboarding & p.selecionadas()), 2)
        lote = await self.executar(p)
        self.assertEqual(lote.onboarding_fora, 1)
        self.assertIn("pergunta obrigatória", lote.onboarding_pendente)
        self.assertFalse(self.b["onboarding"]["enabled"])
        self.assertEqual([q["title"] for q in self.b["onboarding"]["prompts"]], ["Projetos"])
        self.assertEqual(len(self.b["onboarding"]["default_channel_ids"]), 7)
        self.assertIn("fora deste push", str(visual.resultado(lote, p.destino).to_components()))

    async def test_canal_padrao_ausente_avisa_sem_apagar_defaults_nem_bloquear_perguntas(self):
        self.preparar_clone()
        self.b["onboarding"]["default_channel_ids"] = ["22"]
        self.a["onboarding"]["default_channel_ids"].append("987")
        await self.plano(B, A)
        p = await self.push_completo()
        painel = Painel(self.srv, AUTOR, p, "push")
        self.assertIn("canal padrão está indisponível", str(painel.to_components()))
        self.assertEqual(len(p.onboarding & painel.selecao), 2)
        lote = await self.executar(p, painel.selecao)
        self.assertEqual(lote.onboarding_fora, 1)
        self.assertFalse(self.b["onboarding"]["enabled"])
        self.assertEqual(self.b["onboarding"]["default_channel_ids"], ["22"])
        self.assertEqual(len(self.b["onboarding"]["prompts"]), 2)

    async def test_retomar_onboarding_apos_criar_emoji_e_receber_429(self):
        self.preparar_clone()
        self.a["emojis"].append({"id": "51", "name": "cubo"})
        self.x[0]["options"][0]["emoji"] = {"id": "51", "name": "cubo"}
        await self.plano(B, A)

        def limite():
            if len(self.puts) == 1:
                raise discord.RateLimited(100)

        self.antes_put = limite
        lote = await self.caso.suspender_apos_limite(await self.push_completo())
        self.assertIn("onboarding", lote.esperas)
        self.caso.reiniciar()
        await asyncio.wait_for(self.caso.servico.recuperacao, 3)
        self.assertEqual(len(self.b["emojis"]), 1)
        self.assertEqual(len(self.puts), 2)
        self.assertEqual(self.puts[0], self.puts[1])
        self.assertFalse((await self.push_completo()).onboarding)

    async def test_sem_vaga_mantem_emoji_local_e_nao_substitui_o_original_na_volta(self):
        self.a["emojis"].append({"id": "51", "name": "cubo"})
        self.b.update(premium_tier=0, emojis=[{"id": str(i), "name": f"e{i}"} for i in range(700, 750)])
        self.y[0]["options"][0]["emoji"] = {"id": None, "name": "⭐"}
        await self.plano(A, B)
        self.x[0]["options"][0].update(title="Quero", emoji={"id": "51", "name": "cubo"})
        await self.executar(await self.push_completo())
        op = self.b["onboarding"]["prompts"][0]["options"][0]
        self.assertEqual((op["title"], op["emoji"]["name"]), ("Quero", "⭐"))
        p = await self.push_completo(B)
        self.assertFalse(p.onboarding & p.selecionadas())

    async def test_push_completo_retirar_onboarding_da_selecao_e_modo_estrutura(self):
        self.preparar_clone()
        await self.plano(A, B)
        self.a["channels"][0]["name"] = "novidades"
        p = await self.push_completo()
        estrutura = await self.srv.alternar_estrutura(p, AUTOR)
        self.assertFalse(estrutura.onboarding)
        escolhidas = p.selecionadas() - p.onboarding
        lote = await self.executar(p, escolhidas)
        self.assertFalse(self.puts)
        self.assertEqual(lote.onboarding_fora, 3)
        self.assertEqual(self.b["channels"][0]["name"], "novidades")
        self.assertFalse(self.b["onboarding"]["default_channel_ids"])
        self.assertFalse(self.b["onboarding"]["prompts"])

    async def test_clone_com_modo_avancado_usa_resposta_e_confirmacao_persiste(self):
        self.preparar_clone()
        self.a["onboarding"]["default_channel_ids"].remove("11")
        self.a["onboarding"]["mode"] = 1
        await self.plano(B, A)
        p = await self.push_completo()
        lote = await self.executar(p)
        self.assertFalse(lote.onboarding_pendente)
        self.assertEqual(
            Lote.ler(lote.serializar()).onboarding_confirmado, {"ativo": True, "canais": 6, "perguntas": 2}
        )
        self.assertEqual(self.b["onboarding"]["mode"], 1)
        self.assertNotIn("22", self.b["onboarding"]["default_channel_ids"])
        self.assertFalse((await self.push_completo()).onboarding)

    async def test_nao_desliga_destino_ativo_quando_acesso_impede_ativacao(self):
        self.preparar_clone(permissoes="1024")
        self.b["onboarding"]["enabled"] = True
        await self.plano(A, B)
        lote = await self.aplicar(await self.push_completo())
        self.assertTrue(lote.falhas)
        self.assertTrue(self.b["onboarding"]["enabled"])
        self.assertFalse(self.puts)

    async def test_push_completo_nao_marca_como_confirmado_quando_discord_ignora(self):
        self.preparar_clone()
        await self.plano(A, B)
        self.ignorar = True
        p = await self.push_completo()
        lote = await self.aplicar(p)
        self.assertFalse(lote.feitos or lote.onboarding_confirmado)
        self.assertEqual(len(lote.falhas), len(p.onboarding))
        self.assertFalse((await self.push_completo()).selecionadas())
        self.assertFalse(self.b["onboarding"]["default_channel_ids"])
        self.assertEqual(len(self.puts), 1)

    async def test_limpar_126_itens_filtrados_restaurar_e_enviar_um(self):
        self.a["emojis"] = [{"id": str(i), "name": f"emoji_{i}"} for i in range(700, 825)]
        self.x[0]["required"] = True
        p = await self.plano(A, B)
        painel = Painel(self.srv, AUTOR, p, "push")
        self.assertEqual(len(painel.selecao), 126)
        painel._navegar("filtrar", "emojis")
        painel._navegar("proxima", None)
        painel.montar()
        toque = SimpleNamespace(
            response=SimpleNamespace(defer=AsyncMock()), edit_original_response=AsyncMock()
        )

        async def apertar(acao):
            botao = next(b for b in painel.walk_children() if isinstance(b, Botao) and b.acao == acao)
            await botao.callback(toque)

        await apertar("limpar")
        self.assertFalse(painel.selecao)
        self.assertTrue(
            next(b for b in painel.walk_children() if isinstance(b, Botao) and b.acao == "revisar").disabled
        )
        self.assertEqual((painel.filtro, painel.pagina), ("emojis", 1))
        await apertar("desfazer_limpeza")
        self.assertEqual(painel.selecao, p.selecionadas())
        await apertar("limpar")
        painel._navegar("filtrar", "onboarding")
        painel.montar()
        textos = [x.content for x in painel.walk_children() if isinstance(x, discord.ui.TextDisplay)]
        self.assertNotIn("Novos emojis", " ".join(textos))
        self.assertEqual(sum("Pergunta" in x for x in textos), 1)
        (i,) = p.onboarding
        await apertar(str(i))
        await apertar("alternar")
        self.assertEqual(painel.selecao, {i})
        self.assertFalse(painel.antes_de_limpar)
        self.assertFalse(self.puts or self.http.escritas)
        await self.executar(p, painel.selecao)
        self.assertEqual(len(self.puts), 1)
        self.assertFalse(self.b["emojis"])
        self.assertTrue(self.b["onboarding"]["prompts"][0]["required"])

    async def test_limpar_inclui_exclusoes_e_nao_restaura_emojis_antigos(self):
        await self.plano(A, B)
        self.a["channels"].clear()
        self.a["emojis"] = [{"id": "701", "name": "Luz"}]
        self.x[0]["title"] = "Jogos favoritos"
        p = await self.plano()
        painel = Painel(self.srv, AUTOR, p, "push")
        painel._navegar("sem_emojis", None)
        self.assertTrue(painel.retiradas)
        painel.selecao.update(i for i, m in enumerate(p.mudancas) if m.acao == "excluir")
        painel._navegar("limpar", None)
        self.assertFalse(painel.selecao or painel.retiradas)
        painel._navegar("desfazer_limpeza", None)
        self.assertEqual({p.mudancas[i].acao for i in painel.selecao}, {"editar", "excluir"})
        self.assertNotIn("Desmarcar tudo", str(Painel(self.srv, AUTOR, p, "link").to_components()))

    async def test_link_pareia_traduz_e_push_inverso_preserva_ids(self):
        for lado, prefixo in ((self.a, 1), (self.b, 2)):
            self.caso._cargo(lado, 30 + prefixo, "Jogador", 1)
            lado["emojis"].append({"id": str(40 + prefixo), "name": "controle", "animated": True})
            op = lado["onboarding"]["prompts"][0]["options"][0]
            op.update(
                channel_ids=[lado["channels"][0]["id"]],
                role_ids=[str(30 + prefixo)],
                emoji={"id": str(40 + prefixo), "name": "controle", "animated": True},
            )
        self.assertFalse((await self.plano(A, B)).mudancas)
        self.assertFalse(self.puts or self.http.escritas)
        self.y[0].update(title="Qual jogo?", single_select=False, required=True, type=1, in_onboarding=False)
        self.y[0]["options"][0].update(title="Minecraft", description="Jogar junto")
        self.y[0]["options"].reverse()
        self.y.reverse()
        p = await self.plano(B)
        self.assertEqual({m.acao for m in p.mudancas}, {"editar", "ordenar"})
        self.assertEqual(len(p.mudancas), 2)
        lote = await self.executar(p, p.onboarding)
        self.assertIn("Ordem das perguntas conferida", str(visual.resultado(lote).to_components()))
        self.assertEqual(len(self.puts), 1)
        dest, dados = self.puts[0]
        self.assertEqual(dest, A)
        self.assertEqual([q["id"] for q in dados["prompts"]], ["102", "101"])
        op = dados["prompts"][1]["options"][1]
        self.assertEqual(
            (op["id"], op["role_ids"], op["channel_ids"], op["emoji_id"]), ("1010", ["31"], ["11"], "41")
        )
        self.assertTrue(op["emoji_animated"])
        self.assertFalse((await self.plano()).mudancas)
        self.assertFalse((await self.plano(B)).mudancas)

    async def test_uma_pergunta_mantem_ordem_locais_e_mudanca_nao_selecionada(self):
        self.y.insert(1, pergunta(208, "Só no destino"))
        self.y[0]["options"].insert(1, opcao(2083, "Depende", emoji="⭐"))
        await self.plano(A, B)
        self.x[0]["options"][0]["title"] = "Talvez"
        self.x[0]["options"].reverse()
        self.x[1]["title"] = "Não incluir"
        self.x.reverse()
        self.a["onboarding"]["mode"] = 1
        p = await self.plano()
        i = next(i for i in p.onboarding if p.mudancas[i].chave == "pergunta:101")
        await self.executar(p, {i})
        enviado = self.puts[0][1]
        self.assertEqual(set(enviado), {"prompts"})
        self.assertEqual([q["title"] for q in enviado["prompts"]], ["Jogos", "Só no destino", "Projetos"])
        self.assertEqual([o["title"] for o in enviado["prompts"][0]["options"]], ["Não", "Depende", "Talvez"])
        self.assertEqual(self.b["onboarding"]["mode"], 0)
        self.assertNotIn("pergunta:101", [m.chave for m in (await self.plano()).mudancas if m.aplicavel])
        p = await self.plano()
        await self.executar(p, {i for i in p.onboarding if p.mudancas[i].acao == "ordenar"})
        self.assertEqual(
            [q["title"] for q in self.b["onboarding"]["prompts"]], ["Projetos", "Só no destino", "Jogos"]
        )

    async def test_remover_opcao_e_pergunta_exige_inclusao_explicita(self):
        await self.plano(A, B)
        self.x.pop()
        self.x[0]["options"].pop()
        p = await self.plano()
        self.assertFalse(p.selecionadas())
        self.assertEqual(len(p.onboarding), 2)
        painel = Painel(self.srv, AUTOR, p, "push")
        for i in p.onboarding:
            painel._navegar(str(i), None)
            painel.montar()
            painel._navegar("alternar", None)
        painel._navegar("revisar", None)
        painel.montar()
        texto = str(painel.to_components())
        self.assertIn("Exclusão permanente", texto)
        self.assertIn("Opção · Não", texto)
        self.assertIn("Projetos", texto)
        await self.executar(p, painel.selecao)
        self.assertEqual(len(self.puts), 1)
        self.assertEqual(len(self.b["onboarding"]["prompts"]), 1)
        self.assertEqual(len(self.b["onboarding"]["prompts"][0]["options"]), 1)
        self.assertFalse((await self.plano()).mudancas)
        self.assertFalse((await self.plano(B)).mudancas)
        with closing(sqlite3.connect(self.srv.banco.caminho)) as db:
            registros = db.execute(
                "SELECT antes FROM historico WHERE acao='backup' AND item='onboarding'"
            ).fetchall()
        self.assertEqual(len(json.loads(registros[0][0])["prompts"]), 2)

    async def test_vinculo_antigo_primeira_leitura_reversa_nao_escreve_no_discord(self):
        self.a["features"] = []
        self.b["features"] = []
        p = await self.plano(A, B)
        with closing(sqlite3.connect(self.srv.banco.caminho)) as db:
            dados = json.loads(db.execute("SELECT dados FROM vinculos").fetchone()[0])
            dados.pop("onboarding")
            db.execute("UPDATE vinculos SET dados=?", (json.dumps(dados),))
            db.commit()
        self.a["features"] = ["COMMUNITY"]
        self.b["features"] = ["COMMUNITY"]
        salvo = await self.plano(B)
        self.assertFalse(salvo.mudancas)
        self.assertEqual(p.vinculo.codigo, salvo.vinculo.codigo)
        self.assertEqual(onboarding.mapas(salvo)[0], {"201": "101", "202": "102"})
        self.assertEqual(self.srv.banco.carregar(A).onboarding["pares"], {"101": "201", "102": "202"})
        self.assertFalse(self.puts or self.http.escritas)
        self.y[0]["title"] = "Testes"
        await self.executar(await self.plano(B))
        self.assertEqual(self.a["onboarding"]["prompts"][0]["title"], "Testes")

    async def test_config_padrao_traduz_canais_sem_reenviar_perguntas(self):
        for lado, inicio in ((self.a, 300), (self.b, 400)):
            lado["roles"][0]["permissions"] = "3072"
            lado["channels"].extend(
                {"id": str(inicio + i), "type": 0, "name": f"canal-{i}"} for i in range(6)
            )
        await self.plano(A, B)
        self.a["onboarding"].update(enabled=True, default_channel_ids=[c["id"] for c in self.a["channels"]])
        self.x[0]["title"] = "Apenas na origem"
        p = await self.plano()
        i = next(i for i in p.onboarding if p.mudancas[i].chave == "onboarding")
        self.assertNotIn(i, p.selecionadas())
        painel = Painel(self.srv, AUTOR, p, "push")
        painel._navegar(str(i), None)
        painel.montar()
        self.assertIn("Canais padrão", str(painel.to_components()))
        await self.executar(p, {i})
        self.assertEqual(
            self.puts, [(B, {"enabled": True, "default_channel_ids": [c["id"] for c in self.b["channels"]]})]
        )
        self.assertEqual(self.b["onboarding"]["prompts"][0]["title"], "Jogos")

    async def test_ativacao_invalida_ou_falta_de_permissao(self):
        self.a["onboarding"]["enabled"] = True
        p = await self.plano(A, B)
        lote = await self.aplicar(p, p.onboarding)
        self.assertIn("7 canais", lote.falhas[0][1])
        self.b["roles"][1]["permissions"] = "32"
        p = await self.plano()
        (i,) = p.onboarding
        self.assertFalse(p.mudancas[i].aplicavel)
        self.assertIn("Gerenciar cargos", p.mudancas[i].bloqueio)
        self.assertFalse(self.puts)

    async def test_criar_pergunta_com_dependencias_e_reusar_apos_troca_de_ids(self):
        self.x.insert(1, pergunta(103, "Outros jogos"))
        self.a["emojis"].append({"id": "51", "name": "cubo"})
        self.caso._cargo(self.a, 52, "Equipe", 1)
        self.a["channels"].append({"id": "53", "name": "jogos", "type": 0})
        self.x[1]["options"][0].update(
            emoji={"id": "51", "name": "cubo"}, role_ids=["52"], channel_ids=["53"]
        )
        p = await self.plano(A, B)
        self.assertEqual(p.dependencias(p.onboarding), {"51", "52", "53"})
        with self.assertRaises(Aviso):
            await self.aplicar(p, p.onboarding)
        self.regenerar = True
        await self.executar(p, p.selecionadas() | p.onboarding)
        self.assertEqual(len(self.puts), 1)
        q = self.puts[0][1]["prompts"][1]
        op = q["options"][0]
        self.assertEqual(q["title"], "Outros jogos")
        self.assertNotIn("id", op)
        self.assertEqual(op["emoji_id"], self.b["emojis"][0]["id"])
        self.assertEqual(op["role_ids"], [self.b["roles"][-1]["id"]])
        self.assertEqual(op["channel_ids"], [self.b["channels"][-1]["id"]])
        self.assertFalse((await self.plano()).onboarding)
        self.assertFalse((await self.plano(B)).onboarding)
        self.b["onboarding"]["prompts"][1]["options"][0]["title"] = "Novo nome"
        p = await self.plano(B)
        await self.executar(p, p.onboarding)
        self.assertEqual(self.a["onboarding"]["prompts"][1]["options"][0]["title"], "Novo nome")
        self.assertFalse((await self.plano()).onboarding)
        self.assertFalse((await self.plano(B)).onboarding)

    async def test_leitura_incompleta_ou_sem_comunidade_nao_exclui(self):
        await self.plano(A, B)
        del self.a["onboarding"]["prompts"]
        p = await self.plano()
        self.assertEqual(len(p.mudancas), 1)
        self.assertFalse(p.mudancas[0].aplicavel)
        self.assertEqual(p.mudancas[0].bloqueio, onboarding.LEITURA)
        self.a["features"] = []
        p = await self.plano(B)
        self.assertEqual(len(p.mudancas), 1)
        self.assertFalse(p.mudancas[0].aplicavel)
        self.assertIn("Comunidade", p.mudancas[0].bloqueio)
        self.assertFalse(self.puts)

    async def test_protege_canal_em_uso_ate_retirar_da_resposta(self):
        self.x[0]["options"][0]["channel_ids"] = ["11"]
        self.y[0]["options"][0]["channel_ids"] = ["22"]
        await self.plano(A, B)
        self.a["channels"].clear()
        self.x[0]["options"][0]["channel_ids"] = []
        p = await self.plano()
        excluir = {i for i, m in enumerate(p.mudancas) if m.acao == "excluir"}
        lote = await self.aplicar(p, excluir)
        self.assertIn("onboarding", lote.falhas[0][1])
        self.assertFalse(self.puts or self.http.escritas)
        p = await self.plano()
        await self.executar(p, {i for i, m in enumerate(p.mudancas) if m.aplicavel})
        self.assertFalse(self.b["channels"])
        self.assertFalse(self.b["onboarding"]["prompts"][0]["options"][0]["channel_ids"])

    async def test_429_retomada_com_dois_itens_sem_mudar_os_demais(self):
        self.x[0]["required"] = True
        self.x.reverse()
        self.a["onboarding"]["mode"] = 1
        p = await self.plano(A, B)

        def limite():
            if len(self.puts) == 1:
                raise discord.RateLimited(725)

        self.antes_put = limite
        self.assertEqual(len(p.selecionadas()), 2)
        lote = await self.caso.suspender_apos_limite(p)
        self.assertIn("onboarding", lote.esperas)
        self.assertFalse(self.srv.banco.carregar(B).pendentes)
        self.caso.reiniciar()
        await asyncio.wait_for(self.caso.servico.recuperacao, 3)
        self.assertFalse(self.srv.banco.execucoes())
        self.assertEqual(len(self.puts), 2)
        self.assertEqual(self.puts[0], self.puts[1])
        self.assertFalse(self.b["onboarding"]["mode"])
        self.assertTrue(self.b["onboarding"]["prompts"][1]["required"])
        self.assertEqual(len((await self.plano()).onboarding), 1)

    async def test_timeout_apos_gravacao_confere_sem_duplicar(self):
        self.x.append(pergunta(104, "Plataformas"))
        self.timeout = True
        await self.executar(await self.plano(A, B))
        self.assertEqual(len(self.puts), 1)
        self.assertFalse((await self.plano()).onboarding)
        self.assertFalse(self.srv.banco.carregar(B).pendentes)

    async def test_sem_confirmacao_nao_declara_sucesso_nem_repete(self):
        self.x[0]["required"] = True
        self.ignorar = True
        p = await self.plano(A, B)
        lote = await self.aplicar(p)
        self.assertFalse(lote.feitos)
        self.assertEqual(lote.falhas[0][1], onboarding.INCOMPLETO)
        p = await self.plano()
        self.assertFalse(p.selecionadas())
        self.assertEqual(len(self.puts), 1)
        lote = Lote.criar(p, AUTOR, p.onboarding)
        p.vinculo.pendentes["onboarding"] = lote.lote
        with self.assertRaises(Aviso):
            lote.revalidar(p)

    async def test_mudanca_simultanea_fora_da_selecao_aborta(self):
        self.x[0]["required"] = True
        p = await self.plano(A, B)
        self.y[1]["title"] = "Editado por outro administrador"
        with self.assertRaises(Aviso):
            await self.aplicar(p, p.onboarding)
        self.assertFalse(self.puts)

    async def test_vincular_pergunta_renomeada_sem_criar_duplicata(self):
        self.y[0]["title"] = "Quais jogos?"
        await self.plano(A, B)
        p = await self.plano(B)
        i = next(i for i in p.onboarding if p.mudancas[i].acao == "criar")
        self.assertNotIn(i, p.selecionadas())
        painel = Painel(self.srv, AUTOR, p, "push")
        painel._navegar(str(i), None)
        painel._navegar("pares", None)
        painel.montar()
        menu = next(c for c in painel.walk_children() if isinstance(c, discord.ui.Select))
        self.assertEqual([(x.label, x.value) for x in menu.options], [("Jogos", "101")])
        with self.assertRaises(Aviso):
            await self.srv.associar(p, AUTOR, i, "102")
        p = await self.srv.associar(p, AUTOR, i, "101")
        self.assertFalse(self.puts or self.http.escritas)
        self.assertEqual([m.acao for m in p.mudancas], ["editar"])
        self.assertEqual(onboarding.mapas(await self.plano())[1]["101"]["1010"], "2010")
        await self.executar(p)
        self.assertEqual(len(self.a["onboarding"]["prompts"]), 2)
        self.assertEqual(self.a["onboarding"]["prompts"][0]["title"], "Quais jogos?")
        self.assertFalse((await self.plano()).mudancas)

    async def test_modo_avancado_conta_canal_da_resposta_e_aplica_uma_vez(self):
        for lado, inicio in ((self.a, 700), (self.b, 800)):
            lado["roles"][0]["permissions"] = "3072"
            lado["channels"].extend(
                {"id": str(inicio + i), "name": f"canal-{i}", "type": 0} for i in range(6)
            )
        await self.plano(A, B)
        self.a["onboarding"].update(
            enabled=True, mode=1, default_channel_ids=[c["id"] for c in self.a["channels"][1:]]
        )
        self.x[0]["options"][1]["channel_ids"] = ["11"]
        self.x[0]["options"][0]["emoji"] = {"id": None, "name": "🎮"}
        p = await self.plano()
        await self.executar(p, p.onboarding)
        self.assertEqual(len(self.puts), 1)
        dados = self.puts[0][1]
        self.assertEqual(set(dados), {"mode", "enabled", "default_channel_ids", "prompts"})
        respostas = dados["prompts"][0]["options"]
        self.assertEqual(respostas[1]["channel_ids"], ["22"])
        self.assertEqual(respostas[0]["emoji_name"], "🎮")
        self.assertNotIn("emoji_id", respostas[0])
        self.assertFalse((await self.plano(B)).onboarding)

    async def test_substituir_opcao_com_mesmo_nome_exige_revisao(self):
        await self.plano(A, B)
        self.x[0]["options"][0]["id"] = "1012"
        p = await self.plano()
        self.assertFalse(p.selecionadas())
        (i,) = p.onboarding
        self.assertEqual(p.mudancas[i].remocoes, ("Sim",))
        self.assertEqual(p.mudancas[i].campos, ("options",))
        await self.executar(p, p.onboarding)
        self.assertNotIn("id", self.puts[0][1]["prompts"][0]["options"][0])
        p = await self.plano(B)
        self.assertFalse(p.mudancas)
        self.assertIn("1012", onboarding.mapas(p)[1]["201"].values())

    async def test_excluir_ultima_pergunta_nao_desliga_onboarding_nem_limpa_canais(self):
        self.a["onboarding"]["default_channel_ids"] = ["11"]
        self.b["onboarding"]["default_channel_ids"] = ["22"]
        await self.plano(A, B)
        self.x.clear()
        p = await self.plano()
        self.assertFalse(p.selecionadas())
        await self.executar(p, p.onboarding)
        self.assertEqual(self.puts, [(B, {"prompts": []})])
        self.assertEqual(self.b["onboarding"]["default_channel_ids"], ["22"])
        self.assertFalse((await self.plano(B)).onboarding)

    async def test_falha_de_leitura_nao_trava_edicao_de_canal(self):
        await self.plano(A, B)
        self.a["channels"][0]["name"] = "conversas"
        original = self.http.request

        async def negado(route, **kwargs):
            if route.url.endswith(f"/{A}/onboarding"):
                raise discord.Forbidden(SimpleNamespace(status=403, reason=""), "Forbidden")
            return await original(route, **kwargs)

        self.http.request = negado
        p = await self.plano()
        self.assertEqual(len(p.onboarding), 1)
        self.assertFalse(p.onboarding & p.selecionadas())
        await self.executar(p)
        self.assertEqual(self.b["channels"][0]["name"], "conversas")
        self.assertFalse(self.puts)

    async def test_uma_pergunta_longa_continua_um_item_com_detalhes_paginados(self):
        self.a["icon"] = "origem"
        self.b["icon"] = "destino"
        self.x.append(pergunta(107, "Plataformas", *(opcao(10000 + i, f"Teste {i}") for i in range(12))))
        for i, op in enumerate(self.x[-1]["options"]):
            op["description"] = str(i) * 90
        p = await self.plano(A, B)
        (i,) = p.onboarding
        m = p.mudancas[i]
        _, paginas = visual.detalhes(p, m, 0)
        self.assertGreater(paginas, 1)
        painel = Painel(self.srv, AUTOR, p, "push")
        painel._navegar(str(i), None)
        for pagina in range(paginas):
            painel.pagina_detalhe = pagina
            painel.montar()
            self.assertLessEqual(painel.total_children_count, 40)
            self.assertLess(painel.content_length(), 4000)

    async def test_429_em_confirmacao_nao_repete_envio_aceito(self):
        await self.plano(A, B)
        self.x[0]["title"] = "Privado"
        self.x.append(pergunta(108, "Preferência"))
        self.regenerar = True
        original = self.http.request

        async def ler(route, **kwargs):
            if self.puts and route.method == "GET" and route.url.endswith("/onboarding"):
                raise discord.RateLimited(60)
            return await original(route, **kwargs)

        self.http.request = ler
        p = await self.plano()
        lote = await self.aplicar(p)
        self.assertFalse(lote.feitos or lote.esperas)
        self.assertEqual(len(self.puts), 1)
        self.assertNotIn("Privado", str(visual.resultado(lote).to_components()))
        self.assertIn("Privado", str(visual.resultado(lote, p.destino).to_components()))
        self.assertTrue(self.srv.banco.carregar(B).pendentes)
        self.http.request = original
        plano = await self.plano(B)
        self.assertFalse(plano.mudancas)
        self.assertFalse(self.srv.banco.carregar(B).pendentes)
        self.assertNotIn("confirmacao", plano.vinculo.onboarding)
        self.assertEqual(onboarding.mapas(plano)[0][self.b["onboarding"]["prompts"][2]["id"]], "108")
        self.assertEqual(len(self.puts), 1)
        self.assertFalse((await self.plano()).mudancas)
