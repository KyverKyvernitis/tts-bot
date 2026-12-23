"""Filas e painel de _cmd push com o transporte local do discord.py."""

from __future__ import annotations

import asyncio
import copy
import time
import unittest
from types import SimpleNamespace

import discord
import test_cmd_sincronizacao as base
from test_cmd_permissoes import toque

from cogs.terminal_fun.sincronizacao import visual
from cogs.terminal_fun.sincronizacao.estado import Aviso
from cogs.terminal_fun.sincronizacao.lote import Lote
from cogs.terminal_fun.sincronizacao.painel import Botao, Painel

A, B, AUTOR = base.A, base.B, base.AUTOR


class CargosPushTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        c = self.c = base.SincronizacaoTests()
        c.addCleanup = self.addCleanup
        c.setUp()
        self.a, self.b = c.a, c.b
        self.s, self.http = c.servico, c.http

    def bot(self, g, ident, nome, pos, bot, gerido=True):
        r = self.c._cargo(g, ident, nome, pos, gerido)
        r["tags"] = {"bot_id": str(bot)}
        return r

    async def push(self, origem=A):
        return (await self.s.preparar(origem, AUTOR, None, push=True))[0]

    async def test_da_copia_para_o_original_so_o_topo_da_osaka_limita_a_ordem(self):
        # O administrador está abaixo de todos os cargos que quer organizar.
        for g, k in ((self.a, 100), (self.b, 200)):
            g.update(owner_id="9", cargos_autor=[str(k)])
            self.c._cargo(g, k, "Meu admin", 1)["permissions"] = "8"
            self.c._cargo(g, k + 1, "Staff", 3 if g is self.a else 2)
        self.bot(self.a, 102, "Ticket Tool", 2, 77)
        self.c._cargo(self.a, 103, "Local", 4)
        self.bot(self.a, 104, "DISBOARD", 5, 78)
        self.c._cargo(self.a, 105, "Integração", 6, True)
        self.bot(self.a, 106, "Acima da Osaka", 11, 79)
        self.c._cargo(self.a, 107, "Intocável", 12)
        copia = copy.deepcopy(self.b)
        await self.c.plano(A, B)
        p = await self.push(B)
        self.assertEqual(p.cargos_exclusivos, ["102", "103", "104"])
        self.assertCountEqual(p.exclusivos_protegidos, ["106", "107"])
        self.assertEqual(p.selecionadas(), {p.ordem_cargos})
        self.assertFalse(self.http.escritas)
        painel = Painel(self.s, AUTOR, p, "push")
        painel._navegar("so_ordem", None)
        painel.montar()
        tela = str(painel.to_components())
        self.assertIn("3 abaixo dos vinculados", tela)
        self.assertIn("DISBOARD", tela)
        self.assertNotIn("Intocável", tela)
        lote = await self.c.aplicar(p, painel.selecao)
        self.assertFalse(lote.falhas or lote.aviso)
        self.assertEqual(lote.ordem_cargos.certos, 5)
        self.assertEqual(self.b, copia)
        self.assertEqual(len(self.http.escritas), 1)
        metodo, rota, dados = self.http.escritas[0]
        self.assertEqual((metodo, rota), ("PATCH", ["guilds", A, "roles"]))
        self.assertEqual(
            {r["id"]: r["position"] for r in dados}, {"102": 1, "103": 2, "104": 3, "100": 4, "101": 5}
        )
        self.assertTrue(all(set(r) == {"id", "position"} for r in dados))
        self.assertEqual(self.a["roles"][2]["permissions"], "8")
        self.assertIsNone((await self.push(B)).ordem_cargos)

    async def test_um_par_acima_do_admin_exclusivo_sem_tirar_acesso(self):
        self.c._cargo(self.a, 100, "Geral", 1)
        self.c._cargo(self.b, 200, "Geral", 1)
        self.b.update(owner_id="9", cargos_autor=["201"])
        admin = self.c._cargo(self.b, 201, "Meu admin", 2)
        admin["permissions"] = "8"
        await self.c.plano(A, B)
        p = await self.push()
        self.assertEqual(p.selecionadas(), {p.ordem_cargos})
        lote = await self.c.aplicar(p)
        self.assertFalse(lote.falhas or lote.aviso)
        self.assertEqual((admin["position"], admin["permissions"]), (1, "8"))
        self.assertIsNone((await self.push()).ordem_cargos)
        admin["permissions"] = "0"
        with self.assertRaisesRegex(Aviso, "Administrador"):
            await self.push()

    async def test_primeira_criacao_fica_acima_dos_exclusivos(self):
        self.c._cargo(self.a, 101, "Novo", 1)
        self.c._cargo(self.b, 201, "Local", 1)
        self.bot(self.b, 202, "Bot local", 2, 99)
        await self.c.plano(A, B)
        p = await self.push()
        self.assertIn(p.ordem_cargos, p.selecionadas())
        self.assertFalse(visual.mudancas_de_ordem(p))
        lote = await self.c.aplicar(p)
        self.assertFalse(lote.falhas or lote.aviso)
        self.assertEqual([r["position"] for r in self.b["roles"][2:]], [1, 2, 3])
        self.assertEqual([m for m, _, _ in self.http.escritas], ["POST", "PATCH"])
        self.assertIsNone((await self.push()).ordem_cargos)

    async def test_cargo_ausente_na_origem_desce_sem_exclusao_automatica(self):
        for g, k in ((self.a, 100), (self.b, 200)):
            self.c._cargo(g, k, "Geral", 1)
            self.c._cargo(g, k + 1, "Antigo", 2)
        await self.c.plano(A, B)
        self.a["roles"].pop()
        p = await self.push()
        self.assertEqual(p.selecionadas(), {p.ordem_cargos})
        self.assertFalse((await self.c.aplicar(p)).falhas)
        self.assertEqual(self.b["roles"][-1]["position"], 1)
        self.assertEqual([m.acao for m in (await self.push()).mudancas], ["excluir"])

    async def test_exclusivo_perde_elegibilidade_antes_da_retomada(self):
        self.c._cargo(self.a, 100, "Staff", 1)
        self.c._cargo(self.b, 200, "Staff", 1)
        local = self.bot(self.b, 201, "Local", 3, 7)
        self.bot(self.b, 202, "Local", 2, 8)
        await self.c.plano(A, B)
        p = await self.push()
        lote = Lote.ler(Lote.criar(p, AUTOR, p.selecionadas()).serializar())
        self.assertTrue(lote.revalidar(await self.push()))
        for tags in ({"bot_id": "9"}, {"integration_id": "55"}, {"bot_id": "8"}):
            local["tags"] = tags
            with self.assertRaises(Aviso):
                lote.revalidar(await self.push())
        self.assertFalse(self.http.escritas)

    async def test_bot_agora_comum_nao_desce_como_exclusivo(self):
        for g, k in ((self.a, 100), (self.b, 200)):
            self.c._cargo(g, k, "Geral", 1)
        self.bot(self.b, 201, "Local", 2, 77)
        await self.c.plano(A, B)
        self.a["roles"][2]["name"] = "Staff"
        p = await self.push()
        original = self.http.request

        async def request(route, **kw):
            if route.method == "PATCH" and route.url.endswith("/roles/200"):
                self.bot(self.a, 101, "Local", 2, 77)
            return await original(route, **kw)

        self.http.request = request
        lote = await self.c.aplicar(p)
        self.assertEqual(len(lote.falhas), 1)
        self.assertIn("bots mudaram", lote.falhas[0][1])
        self.assertEqual([r[-1] for _, r, _ in self.http.escritas], ["200"])

    async def test_146_cargos_com_recusa_e_retomada_mantem_ordem_dos_exclusivos(self):
        self.b["roles"][1]["position"] = 147
        locais, pares = [], []
        for pos in range(1, 147):
            ident = 3000 - pos
            if pos % 4 == 0:
                self.c._cargo(self.b, ident, "Local", pos)
                locais.append(str(ident))
            else:
                self.c._cargo(self.b, ident, f"Par {pos}", pos)
                self.c._cargo(self.a, 1000 + pos, f"Par {pos}", 147 - pos)
                pares.append(str(ident))
        await self.c.plano(A, B)
        p = await self.push()

        def limitar(dados, n):
            if n == 1:
                self.c._negar_cargo()
            if n == 3:
                raise discord.RateLimited(60)

        envios = self.c._simular_hierarquia(limitar)
        lote = await self.c.suspender_apos_limite(p)
        self.assertEqual(lote.ordem_cargos.exclusivos, locais)
        self.assertEqual(lote.ordem_cargos.passos, 1)
        self.c.reiniciar()
        await asyncio.wait_for(self.c.servico.recuperacao, 3)
        self.assertEqual(envios.count(envios[1]), 1)
        self.assertEqual(envios[2], envios[3])
        ordem = sorted(self.b["roles"][2:], key=lambda r: r["position"])
        self.assertEqual([r["id"] for r in ordem], locais + list(reversed(pares)))
        self.assertIsNone((await self.push()).ordem_cargos)

    async def test_cargo_auxiliar_da_osaka_define_o_topo_mesmo_com_admin_abaixo(self):
        self.c._cargo(self.a, 100, "Equipe", 1)
        equipe = self.c._cargo(self.b, 200, "Equipe", 3)
        self.b["roles"][1].update(position=2, tags={"bot_id": str(base.BOT)})
        self.b.update(owner_id="9", cargos_autor=["201"])
        self.c._cargo(self.b, 201, "Meu admin", 1)["permissions"] = "8"
        local = self.bot(self.b, 202, "Outro bot", 4, 99)
        self.c._cargo(self.b, 203, "Topo da Osaka", 5)
        original = self.http.request

        async def request(route, **kw):
            dados = await original(route, **kw)
            if route.url.endswith(f"/guilds/{B}/members/{base.BOT}"):
                dados["roles"].append("203")
            return dados

        self.http.request = request
        await self.c.plano(A, B)
        p = await self.push()
        self.assertEqual(p.destino.hierarquia, (5, -203))
        lote = await self.c.aplicar(p, {p.ordem_cargos})
        self.assertFalse(lote.falhas or lote.aviso)
        self.assertEqual((equipe["position"], local["position"]), (4, 3))
        self.assertEqual({d["id"] for d in self.http.escritas[0][2]}, {"200", "202"})
        self.assertIsNone((await self.push()).ordem_cargos)

    async def test_subir_osaka_na_pausa_nao_amplia_a_ordem_aprovada(self):
        for g, k in ((self.a, 100), (self.b, 200)):
            self.c._cargo(g, k, "Equipe", 1)
            self.c._cargo(g, k + 1, "Admin", 11)
        self.c._cargo(self.b, 202, "Local", 2)
        self.c._cargo(self.b, 203, "Topo", 12, True)
        await self.c.plano(A, B)
        p = await self.push()
        self.assertEqual(p.cargos_protegidos, ["101"])
        lote = Lote.criar(p, AUTOR, {p.ordem_cargos})
        original = self.http.request

        async def request(route, **kw):
            dados = await original(route, **kw)
            if route.url.endswith(f"/guilds/{B}/members/{base.BOT}"):
                dados["roles"].append("203")
            return dados

        self.http.request = request
        atual = await self.push()
        self.assertFalse(atual.cargos_protegidos)
        with self.assertRaises(Aviso):
            lote.revalidar(atual)
        self.assertFalse(self.http.escritas)

    async def exclusoes(self, n=2):
        for i in range(n):
            for g, inicio in ((self.a, 100), (self.b, 200)):
                self.c._cargo(g, inicio + i, f"Antigo {i}", i + 1)
        await self.c.plano(A, B)
        del self.a["roles"][2:]
        return await self.push()

    async def test_bots_distintos_e_integracoes_nao_viram_copia_ou_exclusao(self):
        self.bot(self.a, 110, "Música", 1, 7)
        self.bot(self.b, 210, "Música", 1, 8)
        for g, inicio in ((self.a, 100), (self.b, 200)):
            for i, tag in enumerate(
                (
                    "bot_id",
                    "integration_id",
                    "premium_subscriber",
                    "subscription_listing_id",
                    "guild_connections",
                ),
                1,
            ):
                r = self.c._cargo(g, inicio + i, "Cargo " + tag, i + 1)
                r["tags"] = {tag: "55" if tag.endswith("_id") else None}
        p = await self.c.plano(A, B)
        self.assertEqual(p.mapa, {"perfil": "perfil", A: B, "11": "22"})
        self.assertEqual(p.bots, {"101": "201"})
        del self.a["roles"][2:]
        for lado in (A, B):
            p = await self.push(lado)
            self.assertFalse(p.mudancas)
            self.assertFalse(p.bots)
        self.assertFalse(self.http.escritas)

    async def test_mesmo_bot_por_id_muda_so_posicao_sem_refazer_vinculo(self):
        self.c._cargo(self.a, 100, "Geral", 1)
        self.c._cargo(self.b, 200, "Geral", 3)
        await self.c.plano(A, B)
        self.bot(self.a, 101, "Som", 3, 55, False)["permissions"] = "8"
        bot = self.bot(self.b, 201, "Rádio", 1, 55)
        self.bot(self.b, 202, "Local", 2, 88)
        self.a["roles"][1]["tags"] = self.b["roles"][1]["tags"] = {"bot_id": str(base.BOT)}
        antes = copy.deepcopy(self.a)
        p = await self.push()
        self.assertEqual(p.bots, {"101": "201"})
        self.assertNotIn("101", p.mapa)
        self.assertEqual(p.selecionadas(), {p.ordem_cargos})
        painel = Painel(self.s, AUTOR, p, "push")
        self.assertIn("Cargos de bots", str(painel.to_components()))
        painel._navegar("so_ordem", None)
        painel.montar()
        self.assertIn("Rádio", str(painel.to_components()))
        lote = await self.c.aplicar(p, painel.selecao)
        self.assertFalse(lote.falhas or lote.aviso)
        self.assertEqual(self.a, antes)
        self.assertEqual((bot["position"], bot["permissions"], bot["name"]), (3, "0", "Rádio"))
        self.assertEqual(self.b["roles"][-1]["position"], 1)
        self.assertEqual(len(self.http.escritas), 1)
        metodo, caminho, dados = self.http.escritas.pop()
        self.assertEqual((metodo, caminho), ("PATCH", ["guilds", B, "roles"]))
        self.assertEqual({r["id"] for r in dados}, {"200", "201", "202"})
        self.assertTrue(all(set(r) == {"id", "position"} for r in dados))
        self.assertFalse((await self.push()).mudancas)
        self.assertFalse((await self.push(B)).mudancas)
        # A saída do bot não vira exclusão do cargo no servidor original.
        self.b["roles"].remove(bot)
        reverso = await self.push(B)
        self.assertEqual([m.acao for m in reverso.mudancas], ["ordenar"])
        self.assertEqual(reverso.cargos_exclusivos, ["101"])

    async def test_ordem_inversa_so_com_bots_de_nomes_iguais(self):
        for g, inicio in ((self.a, 100), (self.b, 200)):
            for i in (1, 2):
                self.bot(g, inicio + i, "Mesmo nome", i if g is self.a else 3 - i, 900 + i)
        await self.c.plano(A, B)
        p = await self.push(B)
        lote = await self.c.aplicar(p)
        self.assertEqual(lote.ordem_cargos.certos, 2)
        self.assertEqual([r["position"] for r in self.a["roles"][2:]], [2, 1])
        self.assertFalse((await self.push()).mudancas)

    async def test_hierarquia_duplicatas_e_osaka_ficam_fora(self):
        for g, inicio in ((self.a, 100), (self.b, 200)):
            g["roles"][1]["tags"] = {"bot_id": str(base.BOT)}
            self.bot(g, inicio, "Auxiliar", 1, 7)
            self.bot(g, inicio + 1, "No topo", 2 if g is self.a else 12, 8)
            self.c._cargo(g, inicio + 2, "Geral", 3)
        self.bot(self.a, 111, "Ambíguo", 4, 7)
        p = await self.c.plano(A, B)
        self.assertEqual(p.bots, {"101": "201"})
        self.assertEqual(p.cargos_protegidos, ["101"])
        self.assertIsNone(p.ordem_cargos)
        self.assertFalse(p.selecionadas())

    async def test_retomada_nao_adiciona_bot_que_nao_estava_na_revisao(self):
        for g, inicio in ((self.a, 100), (self.b, 200)):
            self.c._cargo(g, inicio, "Normal", 1 if g is self.a else 2)
            self.bot(g, inicio + 1, "B", 2 if g is self.a else 1, 88)
        await self.c.plano(A, B)
        p = await self.push()
        lote = Lote.ler(Lote.criar(p, AUTOR, p.selecionadas()).serializar())
        self.assertTrue(lote.revalidar(await self.push()))
        self.a["roles"][-1]["tags"] = self.b["roles"][-1]["tags"] = {"bot_id": "89"}
        with self.assertRaises(Aviso):
            lote.revalidar(await self.push())
        self.b["roles"].pop()
        with self.assertRaises(Aviso):
            lote.revalidar(await self.push())
        self.assertFalse(lote.feitos)
        self.assertFalse(self.http.escritas)

    async def test_protege_ultimo_administrador_e_continua_outras_exclusoes(self):
        await self.exclusoes(3)
        self.b.update(owner_id="9", cargos_autor=["200", "201"])
        for r in self.b["roles"][2:4]:
            r["permissions"] = "8"
        p = await self.push()
        bloqueios = [m for m in p.mudancas if m.bloqueio]
        self.assertEqual(len(bloqueios), 1)
        self.assertIn("Administrador", bloqueios[0].bloqueio)
        painel = Painel(self.s, AUTOR, p, "push")
        painel._navegar("filtrar", "excluir")
        painel._navegar("marcar_excluir", None)
        lote = await self.c.aplicar(p, painel.selecao)
        self.assertEqual(len(lote.feitos), 2)
        self.assertFalse(lote.aviso or lote.falhas)
        self.assertEqual(self.b["roles"][-1]["id"], "201")
        self.assertTrue(await self.push())

    async def test_nao_revoga_admin_em_edicao_mas_renomeia_cargo(self):
        self.b.update(owner_id="9", cargos_autor=["200"])
        for g, k in ((self.a, 100), (self.b, 200)):
            self.c._cargo(g, k, "Equipe", 1)["permissions"] = "8"
        await self.c.plano(A, B)
        self.a["roles"][-1].update(name="Staff", permissions="0")
        p = await self.push()
        acesso = next(m for m in p.mudancas if "permissions" in m.campos)
        self.assertFalse(acesso.aplicavel)
        self.assertIn("Administrador", acesso.bloqueio)
        lote = await self.c.aplicar(p)
        self.assertEqual(len(lote.feitos), 1)
        self.assertEqual(self.b["roles"][-1]["permissions"], "8")
        self.assertEqual(self.b["roles"][-1]["name"], "Staff")

    async def test_recusa_isolada_ou_cargo_que_virou_integracao_nao_bloqueiam_os_demais(self):
        p = await self.exclusoes(5)
        original = self.http.request
        enviados = []

        async def request(route, **kw):
            if route.method == "GET" and route.url.endswith("/roles/200"):
                return dict(await original(route, **kw), tags={"bot_id": "77"})
            if route.method == "GET" and route.url.endswith("/roles/201"):
                raise discord.NotFound(SimpleNamespace(status=404, reason=""), {"code": 10011})
            if route.method == "DELETE":
                enviados.append(route.url.rsplit("/", 1)[-1])
                if route.url.endswith("/202"):
                    raise discord.Forbidden(SimpleNamespace(status=403, reason=""), {"code": 50013})
            return await original(route, **kw)

        self.http.request = request
        lote = await self.c.aplicar(p, set(range(5)))
        self.assertEqual(enviados, ["202", "203", "204"])
        self.assertEqual((len(lote.feitos), len(lote.falhas)), (2, 3))
        self.assertFalse(Lote.ler(lote.serializar()).bloqueia_exclusoes)
        tela = str(visual.resultado(lote, p.destino).to_components())
        for s in ("integração", "não existe mais", "50013"):
            self.assertIn(s, tela)
        self.assertNotIn("Antigo", str(visual.resultado(lote).to_components()))

    async def test_exclusao_inconclusiva_continua_bloqueando(self):
        p = await self.exclusoes()
        original = self.http.request

        async def request(route, **kw):
            if route.method == "DELETE" and route.url.endswith("/200"):
                raise TimeoutError
            return await original(route, **kw)

        self.http.request = request
        lote = await self.c.aplicar(p, {0, 1})
        self.assertTrue(lote.bloqueia_exclusoes)
        self.assertEqual(len(lote.falhas), 2)
        self.assertFalse(self.http.escritas)

    async def test_limite_ao_conferir_cargo_revalida_sem_repetir_exclusao(self):
        p = await self.exclusoes()
        original = self.http.request
        limites = []

        async def request(route, **kw):
            if route.method == "GET" and route.url.endswith("/roles/201") and not limites:
                limites.append("cargo")
                self.assertTrue(kw.get("raise_for_status"))
                raise discord.RateLimited(60)
            return await original(route, **kw)

        async def andamento(app):
            if app.lote.esperas:
                self.assertEqual(set(app.lote.esperas), {"cargo"})
                app.lote.esperas["cargo"] = time.time() - 1

        self.http.request = request
        lote = await asyncio.wait_for(self.s.aplicar(p, AUTOR, {0, 1}, andamento), timeout=3)
        self.assertFalse(lote.falhas or lote.aviso)
        self.assertEqual(limites, ["cargo"])
        self.assertEqual([r[-1] for _, r, _ in self.http.escritas], ["200", "201"])

    async def test_429_na_autorizacao_de_exclusao_poupa_cargo_protegido_durante_pausa(self):
        p = await self.exclusoes()
        original = self.http.request
        pausas = []

        async def request(route, **kw):
            if (
                route.method == "GET"
                and route.url.endswith(f"/members/{AUTOR}")
                and kw.get("raise_for_status")
                and not pausas
            ):
                pausas.append(True)
                raise discord.RateLimited(60)
            return await original(route, **kw)

        async def andamento(app):
            if app.lote.esperas:
                self.assertFalse(self.http.escritas)
                self.b["roles"][2]["tags"] = {"bot_id": "57"}
                app.lote.esperas["cargo"] = time.time() - 1

        self.http.request = request
        lote = await asyncio.wait_for(self.s.aplicar(p, AUTOR, {0, 1}, andamento), timeout=3)
        self.assertEqual(len(pausas), 1)
        self.assertFalse(lote.aviso)
        self.assertEqual(len(lote.falhas), 1)
        self.assertTrue(lote.falhas[0][0].cargo_mantido)
        self.assertEqual([r[-1] for _, r, _ in self.http.escritas], ["201"])

    async def test_bot_saiu_da_origem_no_meio_do_push_nao_move_outros_cargos(self):
        for g, inicio in ((self.a, 100), (self.b, 200)):
            self.c._cargo(g, inicio, "Normal", 1 if g is self.a else 2)
            self.bot(g, inicio + 1, "B", 2 if g is self.a else 1, 88)
        await self.c.plano(A, B)
        self.a["roles"][2]["name"] = "Novo nome"
        p = await self.push()
        original = self.http.request

        async def request(route, **kw):
            if route.method == "PATCH" and route.url.endswith("/roles/200"):
                self.a["roles"].pop()
            return await original(route, **kw)

        self.http.request = request
        lote = await self.c.aplicar(p)
        self.assertEqual(len(lote.falhas), 1)
        self.assertIn("bots mudaram", lote.falhas[0][1])
        self.assertEqual([r[-1] for _, r, _ in self.http.escritas], ["200"])

    async def test_perda_externa_do_admin_interrompe_antes_da_proxima_exclusao(self):
        p = await self.exclusoes()
        original = self.http.request

        async def request(route, **kw):
            if route.method == "DELETE" and route.url.endswith("/200"):
                self.b["owner_id"] = "9"
            return await original(route, **kw)

        self.http.request = request
        lote = await self.c.aplicar(p, {0, 1})
        self.assertIn("Administrador", lote.aviso)
        self.assertEqual(len(self.http.escritas), 1)

    async def test_marcar_todas_as_paginas_preserva_demais_filtros_ate_confirmar(self):
        for g, inicio in ((self.a, 100), (self.b, 400)):
            for n in range(102):
                g["channels"].append({"type": 0, "name": f"sala-{n}", "id": str(inicio + n)})
        await self.c.plano(A, B)
        del self.a["channels"][-9:]
        for ch in self.a["channels"][1:]:
            ch["name"] += "nova"
        self.a["channels"].append({"type": 0, "name": "nova", "id": "999"})
        self.b["channels"][-1]["name"] = "edição no destino"
        p = await self.push()
        painel = Painel(self.s, AUTOR, p, "push")

        async def apertar(acao):
            botao = next(b for b in painel.walk_children() if isinstance(b, Botao) and b.acao == acao)
            self.assertFalse(botao.disabled)
            await botao.callback(toque())
            self.assertLessEqual(painel.total_children_count, 40)
            self.assertLessEqual(painel.content_length(), 4000)

        exclusoes = {i for i, m in enumerate(p.mudancas) if m.grupo == "excluir"}
        edicoes = {i for i, m in enumerate(p.mudancas) if m.grupo == "editar"}
        self.assertEqual((len(exclusoes), len(edicoes)), (9, 93))
        self.assertTrue(painel.selecao.isdisjoint(exclusoes))
        inicial = painel.selecao - edicoes
        await painel.clicar(toque(), "filtrar", "excluir")
        await apertar("proxima")
        await apertar("marcar_excluir")
        self.assertEqual(painel.pagina, 1)
        self.assertIn("9/9", str(painel.to_components()))
        self.assertEqual(painel.selecao, inicial | edicoes | exclusoes)
        await painel.clicar(toque(), "filtrar", "editar")
        await apertar("desmarcar_editar")
        self.assertEqual(painel.selecao, inicial | exclusoes)
        await apertar("proxima")
        await apertar("marcar_editar")
        self.assertEqual(painel.selecao, inicial | exclusoes | edicoes)
        self.assertIn("93/93", str(painel.to_components()))
        await painel.clicar(toque(), "filtrar", "excluir")
        await apertar("desmarcar_excluir")
        self.assertEqual(painel.selecao, inicial | edicoes)
        await apertar("marcar_excluir")
        await apertar("revisar")
        tela = str(painel.to_components())
        self.assertIn("Exclusão permanente", tela)
        self.assertIn("com aviso", tela)
        self.assertFalse(self.http.escritas)
        painel._navegar("desmarcar_excluir", None)
        self.assertEqual(painel.selecao, inicial | edicoes | exclusoes)
        link = Painel(self.s, AUTOR, p, "link")
        link._navegar("filtrar", "excluir")
        link._navegar("marcar_excluir", None)
        link.montar()
        self.assertNotIn("Marcar tudo", str(link.to_components()))
        self.assertFalse(link.selecao or self.http.escritas)

    async def test_marcar_edicoes_nao_inclui_cargos_faltantes_ou_conflitos(self):
        await self.c.plano(A, B)
        self.c._cargo(self.a, 100, "Cargo ausente", 2)
        self.a["channels"][0].update(
            name="chat",
            permission_overwrites=[{"id": "100", "allow": "1024", "deny": "0", "type": 0}],
            topic="Assunto A",
        )
        self.b["channels"][0].update(topic="Assunto B")
        p = await self.push()
        painel = Painel(self.s, AUTOR, p, "push")
        painel._navegar("limpar", None)
        painel._navegar("filtrar", "editar")
        painel._navegar("marcar_excluir", None)
        self.assertFalse(painel.selecao)
        painel._navegar("marcar_editar", None)
        painel.montar()
        self.assertEqual([p.mudancas[i].campos for i in painel.selecao], [("name",)])
        self.assertIn("Dependem de outros itens", str(painel.to_components()))
        self.assertFalse(self.http.escritas)
        await self.c.aplicar(p, painel.selecao)
        self.assertEqual(self.b["channels"][0]["name"], "chat")
        self.assertEqual(self.b["channels"][0]["topic"], "Assunto B")
