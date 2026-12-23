"""Exercita os payloads reais do discord.py com o transporte substituído."""

from __future__ import annotations

import asyncio
import copy
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiohttp
import discord
from aiohttp import web
from aiohttp.test_utils import TestServer
from discord.http import HTTPClient, Route

from cogs.terminal_cmd import TerminalCommandCog
from cogs.terminal_fun.sincronizacao import Sincronizacao, emojis, visual
from cogs.terminal_fun.sincronizacao.acompanhamento import Controle
from cogs.terminal_fun.sincronizacao.aplicacao import motivo
from cogs.terminal_fun.sincronizacao.estado import Aviso
from cogs.terminal_fun.sincronizacao.limites import Escritas, observar
from cogs.terminal_fun.sincronizacao.lote import Lote
from cogs.terminal_fun.sincronizacao.painel import Abertura, Botao, Painel

A, B = "100000000000000001", "200000000000000001"
AUTOR, BOT = 300000000000000001, 400000000000000001


def guild(gid):
    return {
        "id": gid,
        "name": "Oficina",
        "owner_id": str(AUTOR),
        "roles": [
            {"id": gid, "name": "@everyone", "position": 0, "permissions": "1024"},
            {"id": str(int(gid) + 1), "name": "Osaka", "managed": True, "position": 10, "permissions": "8"},
        ],
        "channels": [],
        "threads": [],
        "emojis": [],
        "soundboard-sounds": [],
    }


class Transporte(HTTPClient):
    def __init__(self):
        self.guilds = {gid: guild(gid) for gid in (A, B)}
        self.escritas = []
        self.proximo = 500000000000000000
        self.interromper = False
        self.invisiveis = set()
        self.paginas = []

    def _etiquetas(self, item):
        for e in item.get("available_tags", []):
            if "id" not in e:
                self.proximo += 1
                e["id"] = str(self.proximo)

    def _topicos(self, guild, pai, metodo, dados):
        if metodo == "GET":
            antes = dados["params"].get("before")
            self.paginas.append((pai, antes))
            itens = [
                i
                for i in guild["threads"]
                if i["parent_id"] == pai
                and i["thread_metadata"]["archived"]
                and (not antes or i["thread_metadata"]["archive_timestamp"] < antes)
            ]
            itens.sort(key=lambda i: i["thread_metadata"]["archive_timestamp"], reverse=True)
            limite = dados["params"]["limit"]
            return {"threads": copy.deepcopy(itens[:limite]), "has_more": len(itens) > limite}
        assert metodo == "POST" and dados["params"] == {"use_nested_fields": 1}
        campos = copy.deepcopy(dados["json"])
        assert campos.pop("message")["content"]
        assert not {"parent_id", "archived", "locked", "type"}.intersection(campos)
        self.proximo += 1
        meta = {
            "archived": False,
            "locked": False,
            "archive_timestamp": "2026-12-12T21:00:00+00:00",
            "auto_archive_duration": campos.pop("auto_archive_duration", 1440),
        }
        item = dict(campos, parent_id=pai, type=11, id=str(self.proximo), thread_metadata=meta)
        guild["threads"].append(item)
        return copy.deepcopy(item)

    async def get_from_cdn(self, url):
        if "soundboard-sounds" in url:
            return b"OggS-audio"
        if ".gif?" in url:
            return b"GIF89a-imagem"
        return b"\x89PNG\r\n\x1a\n-imagem"

    async def request(self, route, **kwargs):
        partes = route.url.removeprefix(route.BASE + "/").split("/")
        if route.method != "GET":
            self.escritas.append((route.method, partes, kwargs.get("json", {})))
            assert kwargs["reason"].startswith("Osaka")
        if partes[0] == "channels":
            chave = partes[1]
            if chave in self.invisiveis:
                raise discord.Forbidden(SimpleNamespace(status=403, reason=""), "Forbidden")
            for guild in self.guilds.values():
                for topico in guild["threads"]:
                    if topico["id"] == chave:
                        assert route.method == "PATCH"
                        for k, v in kwargs["json"].items():
                            if k in ("archived", "locked", "auto_archive_duration"):
                                topico["thread_metadata"][k] = v
                            else:
                                topico[k] = v
                        return copy.deepcopy(topico)
                for canal in guild["channels"]:
                    if canal["id"] == chave:
                        if partes[2:3] == ["threads"]:
                            return self._topicos(guild, chave, route.method, kwargs)
                        if route.method == "DELETE":
                            guild["channels"].remove(canal)
                        elif route.method == "PATCH":
                            canal.update(copy.deepcopy(kwargs["json"]))
                            self._etiquetas(canal)
                        return copy.deepcopy(canal)
            raise discord.NotFound(SimpleNamespace(status=404, reason=""), {"code": 10003})
        guild = self.guilds[partes[1]]
        if len(partes) == 2:
            if route.method == "PATCH":
                guild.update(kwargs["json"])
                for campo in ("icon", "banner"):
                    if (guild.get(campo) or "").startswith("data:"):
                        guild[campo] = "novo_hash"
            return copy.deepcopy(guild)
        recurso = partes[2]
        if recurso == "onboarding" and route.method == "GET":
            return copy.deepcopy(
                guild.get(
                    "onboarding",
                    {
                        "guild_id": guild["id"],
                        "enabled": False,
                        "mode": 0,
                        "prompts": [],
                        "default_channel_ids": [],
                    },
                )
            )
        if recurso == "threads":
            assert partes[3] == "active" and route.method == "GET"
            return {
                "threads": copy.deepcopy(
                    [t for t in guild["threads"] if not t["thread_metadata"]["archived"]]
                )
            }
        if recurso == "members":
            roles = [guild["roles"][1]["id"]] if int(partes[3]) == BOT else guild.get("cargos_autor", [])
            return {"user": {"id": partes[3]}, "roles": roles}
        itens = guild[recurso]
        identificador = "sound_id" if recurso == "soundboard-sounds" else "id"
        if route.method == "GET":
            if len(partes) == 4:
                return copy.deepcopy(next(i for i in itens if i[identificador] == partes[3]))
            if recurso == "soundboard-sounds":
                return {"items": copy.deepcopy(itens)}
            return copy.deepcopy([i for i in itens if i["id"] not in self.invisiveis])
        if route.method == "POST":
            self.proximo += 1
            novo = {identificador: str(self.proximo), "position": 1, **copy.deepcopy(kwargs["json"])}
            if recurso == "roles":
                for anterior in itens:
                    if anterior["id"] != guild["id"]:
                        anterior["position"] += 1
            if recurso == "channels":
                self._etiquetas(novo)
            if recurso == "emojis":
                novo["animated"] = novo["image"].startswith("data:image/gif")
            itens.append(novo)
            if self.interromper:
                self.interromper = False
                raise TimeoutError
            return copy.deepcopy(novo)
        if len(partes) == 3:
            for pos in kwargs["json"]:
                next(i for i in itens if i["id"] == pos["id"]).update(pos)
            return copy.deepcopy(itens)
        item = next(i for i in itens if i[identificador] == partes[-1])
        if route.method == "DELETE":
            itens.remove(item)
        else:
            item.update(kwargs["json"])
        return copy.deepcopy(item)


class SincronizacaoTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        pasta = tempfile.TemporaryDirectory()
        self.addCleanup(pasta.cleanup)
        self.http = Transporte()
        self.bot = SimpleNamespace(
            http=self.http,
            user=SimpleNamespace(id=BOT),
            get_guild=lambda gid: self.http.guilds.get(str(gid)),
        )
        self.servico = Sincronizacao(self.bot, Path(pasta.name) / "dados.sqlite3")
        self.a = self.http.guilds[A]
        self.b = self.http.guilds[B]
        self.a["channels"].append({"id": "11", "type": 0, "name": "geral"})
        self.b["channels"].append({"id": "22", "type": 0, "name": "geral"})

    async def plano(self, origem=A, argumento=None):
        return (await self.servico.preparar(origem, AUTOR, argumento))[0]

    async def aplicar(self, plano, selecao=None):
        if selecao is None:
            selecao = plano.selecionadas()
        return await self.servico.aplicar(plano, AUTOR, selecao, AsyncMock())

    async def test_link_somente_leitura_push_reverso_edita_por_id(self):
        self.bot.fetch_invite = AsyncMock(return_value=SimpleNamespace(guild=SimpleNamespace(id=int(B))))
        p = await self.plano(A, "https://discord.gg/abc")
        self.assertEqual(p.mapa["11"], "22")
        self.assertFalse(self.http.escritas)
        self.b["channels"][0]["name"] = "bate-papo"
        p = await self.plano(B)
        self.assertFalse((await self.aplicar(p)).falhas)
        self.assertEqual(self.http.escritas, [("PATCH", ["channels", "11"], {"name": "bate-papo"})])
        self.assertFalse((await self.plano(A)).mudancas)
        await self.servico.desvincular(await self.plano(B), AUTOR)
        self.assertIsNone(self.servico.banco.carregar(A))
        self.assertIsNone(self.servico.banco.carregar(B))

    async def test_cria_dependencias_traduz_ids_e_ogg_sem_duplicar(self):
        self.a["roles"].append({"id": "31", "name": "Editor", "position": 1, "permissions": "1024"})
        self.a["channels"].extend(
            [
                {"id": "32", "type": 4, "name": "Equipe"},
                {
                    "id": "33",
                    "type": 0,
                    "name": "equipe",
                    "parent_id": "32",
                    "permission_overwrites": [
                        {"type": 0, "id": A, "allow": "0", "deny": "1024"},
                        {"type": 0, "id": "31", "allow": "1024", "deny": "0"},
                    ],
                },
            ]
        )
        self.a["emojis"].append({"id": "34", "name": "ok", "roles": ["31"]})
        self.a["soundboard-sounds"].append({"sound_id": "35", "name": "bip", "emoji_id": "34"})
        p = await self.plano(A, B)
        self.assertFalse(self.http.escritas)
        self.assertFalse((await self.aplicar(p)).falhas)
        mapa = (await self.plano()).mapa
        canal = self.b["channels"][-1]
        self.assertEqual(canal["parent_id"], mapa["32"])
        self.assertEqual({o["id"] for o in canal["permission_overwrites"]}, {B, mapa["31"]})
        self.assertEqual(self.b["emojis"][0]["roles"], [mapa["31"]])
        som = self.b["soundboard-sounds"][0]
        self.assertEqual(som["emoji_id"], mapa["34"])
        self.assertTrue(som["sound"].startswith("data:audio/ogg;base64,"))
        for lado in (A, B):
            self.assertFalse((await self.plano(lado)).mudancas)

    async def test_destino_exclusivo_e_perda_de_acesso_nao_sao_exclusao(self):
        self.b["channels"].append({"id": "23", "name": "local", "type": 0})
        await self.plano(A, B)
        self.http.invisiveis.add("11")
        p = await self.plano()
        self.assertEqual({m.grupo for m in p.mudancas}, {"pendente", "local"})
        self.assertFalse(p.selecionadas())
        self.http.invisiveis.clear()
        self.a["channels"].clear()
        p = await self.plano()
        self.assertEqual(p.mudancas[0].grupo, "excluir")
        self.assertFalse(p.selecionadas())
        await self.aplicar(p, {0})
        self.assertEqual([i["id"] for i in self.b["channels"]], ["23"])
        self.assertNotIn("11", (await self.plano()).mapa)

    async def test_conflito_e_previa_desatualizada(self):
        await self.plano(A, B)
        self.a["channels"][0]["name"] = "chat"
        p = await self.plano()
        self.b["channels"][0]["name"] = "conversa"
        with self.assertRaises(Aviso):
            await self.aplicar(p)
        novo = await self.plano()
        self.assertEqual(novo.mudancas[0].grupo, "revisar")
        self.assertFalse(novo.selecionadas())
        self.assertFalse(self.http.escritas)
        await self.aplicar(novo, {0})
        self.assertEqual(self.b["channels"][0]["name"], "chat")

    async def test_admin_nos_dois_inclusive_na_confirmacao(self):
        self.b["owner_id"] = "0"
        with self.assertRaises(Aviso):
            await self.plano(A, B)
        self.b["owner_id"] = str(AUTOR)
        self.b["channels"].clear()
        p = await self.plano(A, B)
        self.a["owner_id"] = "0"
        with self.assertRaises(Aviso):
            await self.aplicar(p)
        self.assertFalse(self.http.escritas)

    async def test_administrador_por_cargo_sem_ser_dono_e_revogacao(self):
        for servidor, chave in ((self.a, "123"), (self.b, "456")):
            servidor["owner_id"] = "99"
            servidor["cargos_autor"] = [chave]
            servidor["roles"].append({"id": chave, "name": "Admin", "position": 3, "permissions": "8"})
        await self.plano(A, B)
        self.a["channels"][0]["name"] = "novo"
        await self.aplicar(await self.plano(A))
        self.assertEqual(self.b["channels"][0]["name"], "novo")
        self.b["roles"][-1]["permissions"] = "32"
        with self.assertRaises(Aviso):
            await self.plano(A)

    async def test_queda_apos_post_exige_revisao_e_permite_reassociar(self):
        self.b["channels"].clear()
        self.http.interromper = True
        self.assertTrue((await self.aplicar(await self.plano(A, B))).falhas)
        novo = await self.plano()
        self.assertEqual(novo.mudancas[0].grupo, "revisar")
        self.assertNotIn(0, novo.selecionadas())
        reparado = await self.servico.associar(novo, AUTOR, 0, self.b["channels"][0]["id"])
        self.assertFalse(reparado.mudancas)
        self.assertEqual(len(self.b["channels"]), 1)

    async def test_admin_comum_nao_chega_ao_terminal(self):
        cog = TerminalCommandCog(self.bot)
        cog._sincronizacao = self.servico
        cog._run_shell = AsyncMock()
        cog._is_owner = AsyncMock(return_value=False)
        ctx = SimpleNamespace(
            guild=SimpleNamespace(id=int(A)),
            reply=AsyncMock(),
            author=SimpleNamespace(id=AUTOR, guild_permissions=discord.Permissions(administrator=True)),
        )
        for comando in ("link " + B, "link", "push", "push ; ls", "unlink extra", "linkx", "ls", "nano x"):
            await cog.terminal_command.callback(cog, ctx, command=comando)
        self.assertEqual(ctx.reply.await_count, 5)
        self.assertEqual(cog._is_owner.await_count, 3)
        cog._run_shell.assert_not_called()
        self.assertFalse(self.http.escritas)

    async def test_painel_v2_paginacao_e_exclusao_opt_in(self):
        self.a["icon"] = "hash"
        self.b["channels"].extend({"id": str(100 + n), "name": "teste", "type": 2} for n in range(61))
        p = await self.plano(A, B)
        self.a["channels"].clear()
        p = await self.plano()
        for modo in ("link", "push", "unlink"):
            painel = Painel(self.servico, AUTOR, p, modo)
            self.assertLessEqual(painel.total_children_count, 40)
            self.assertLessEqual(painel.content_length(), 4000)
            dados = json.dumps(painel.to_components(), ensure_ascii=False)
            self.assertIn('"type": 17', dados)
            if modo == "link":
                self.assertNotIn("Aplicar", dados)
            if modo == "push":
                indice = next(i for i, m in enumerate(p.mudancas) if m.grupo == "excluir")
                self.assertNotIn(indice, painel.selecao)
                painel._navegar(str(indice), None)
                painel.montar()
                self.assertIn("Incluir exclusão", str(painel.to_components()))
                painel._navegar("alternar", None)
                painel._navegar("revisar", None)
                painel.montar()
                self.assertIn("Exclusão permanente", str(painel.to_components()))

    async def test_dois_pushes_concorrentes_e_versao_antiga(self):
        await self.plano(A, B)
        self.a["channels"][0]["name"] = "conversa"
        plano, reverso = await self.plano(), await self.plano(B)
        pronto = asyncio.Event()
        concluir = asyncio.Event()

        async def segurar(*args):
            pronto.set()
            await concluir.wait()

        tarefa = asyncio.create_task(self.servico.aplicar(plano, AUTOR, plano.selecionadas(), segurar))
        await asyncio.wait_for(pronto.wait(), 2)
        try:
            with self.assertRaises(Aviso):
                await self.servico.desvincular(reverso, AUTOR)
            with self.assertRaises(Aviso):
                await self.aplicar(reverso, {0})
        finally:
            concluir.set()
            await tarefa
        with self.assertRaises(Aviso):
            await self.aplicar(reverso, {0})
        self.assertEqual(len(self.http.escritas), 1)

    async def test_botoes_com_autor_exclusivo_e_confirmacao_no_painel(self):
        await self.plano(A, B)
        self.a["channels"][0]["name"] = "conversa"
        abertura = Abertura(self.servico, AUTOR, await self.plano(), "push")
        resposta = SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock())
        toque = SimpleNamespace(
            user=SimpleNamespace(id=BOT),
            guild_id=int(A),
            response=resposta,
            edit_original_response=AsyncMock(),
        )
        self.assertFalse(await abertura.interaction_check(toque))
        self.assertTrue(resposta.send_message.await_args.kwargs["ephemeral"])
        toque.user.id = AUTOR
        self.assertTrue(await abertura.interaction_check(toque))
        self.assertNotIn("conversa", str(abertura.to_components()))

        async def apertar(view, acao):
            controle = next(c for c in view.walk_children() if isinstance(c, Botao) and c.acao == acao)
            await controle.callback(toque)
            return toque.edit_original_response.await_args.kwargs["view"]

        vista = await apertar(abertura, "abrir")
        self.assertTrue(resposta.defer.await_args.kwargs["ephemeral"])
        self.assertIn("conversa", str(vista.to_components()))
        await apertar(vista, "0")
        await apertar(vista, "voltar")
        await apertar(vista, "revisar")
        self.assertFalse(self.http.escritas)
        fim = await apertar(vista, "aplicar")
        self.assertIn("Push concluído", str(fim.to_components()))
        self.assertTrue(vista.is_finished())
        self.assertEqual(len(self.http.escritas), 1)

    async def test_canais_que_se_mencionam_entre_si_usam_ids_do_destino(self):
        x, y = "100000000000000012", "100000000000000013"
        self.a["channels"].extend(
            [
                {"id": x, "name": "um", "type": 0, "topic": f"Ver <#{y}>"},
                {"id": y, "name": "dois", "type": 0, "topic": f"Ver <#{x}>"},
            ]
        )
        p = await self.plano(A, B)
        qtd = len(p.selecionadas())
        lote = await self.aplicar(p)
        self.assertEqual(len(lote.feitos), qtd)
        self.assertFalse(lote.falhas)
        novo = await self.plano()
        self.assertEqual(self.b["channels"][1]["topic"], f"Ver <#{novo.mapa[y]}>")
        self.assertEqual(self.b["channels"][2]["topic"], f"Ver <#{novo.mapa[x]}>")
        self.assertFalse(novo.mudancas)

    async def test_permissoes_locais_e_reordenacao(self):
        self.a["channels"].append({"id": "12", "type": 0, "name": "regras", "position": 1})
        self.b["channels"].append({"id": "23", "type": 0, "name": "regras", "position": 1})
        pessoal = {"id": "301", "type": 1, "allow": "1024", "deny": "0"}
        self.b["channels"][0]["permission_overwrites"] = [pessoal]
        await self.plano(A, B)
        self.a["channels"][0].update(
            position=2, permission_overwrites=[{"id": A, "type": 0, "allow": "0", "deny": "1024"}]
        )
        p = await self.plano()
        self.assertEqual([m.grupo for m in p.mudancas], ["ordenar", "revisar"])
        self.assertEqual(p.selecionadas(), {0})
        await self.aplicar(p, {0, 1})
        self.assertIn(pessoal, self.b["channels"][0]["permission_overwrites"])
        self.assertFalse((await self.plano(B)).mudancas)

    async def test_nome_repetido_pareamento_e_bloqueio_de_hierarquia(self):
        self.b["channels"].append({"id": "23", "name": "geral", "type": 0})
        for guild, chave in ((self.a, "12"), (self.b, "24")):
            guild["roles"].append({"id": chave, "position": 30, "name": "Equipe", "permissions": "0"})
        p = await self.plano(A, B)
        self.assertNotIn("11", p.mapa)
        indice = next(i for i, m in enumerate(p.mudancas) if m.chave == "11")
        self.assertNotIn(indice, p.selecionadas())
        novo = await self.servico.associar(p, AUTOR, indice, "23")
        self.assertEqual(novo.mapa["11"], "23")
        self.a["roles"][-1]["name"] = "Admin"
        protegido = next(m for m in (await self.plano()).mudancas if m.chave == "12")
        self.assertFalse(protegido.aplicavel)
        self.assertFalse(self.http.escritas)

    async def test_perfil_e_midia_com_novo_hash_e_revisao_explicita(self):
        self.a.update(name="Clube", icon="abc", banner="foto", features=["BANNER"])
        self.b.update(icon="antiga", features=["BANNER"])
        p = await self.plano(A, B)
        self.assertFalse(p.selecionadas())
        painel = Painel(self.servico, AUTOR, p, "push")
        painel._navegar("0", None)
        painel.montar()
        self.assertTrue(any(isinstance(i, discord.ui.MediaGallery) for i in painel.walk_children()))
        self.assertFalse((await self.aplicar(p, {0})).falhas)
        self.assertEqual(self.b["icon"], "novo_hash")
        self.assertEqual(self.b["name"], "Clube")
        self.assertFalse((await self.plano(B)).mudancas)
        self.assertFalse((await self.plano(A)).mudancas)

    async def test_detalhes_longos_e_mais_de_25_pares(self):
        self.a["channels"][0].update(topic="x" * 1000)
        self.b["channels"] = [{"id": str(200 + i), "name": "outro", "type": 0} for i in range(51)]
        p = await self.plano(A, B)
        indice = next(i for i, m in enumerate(p.mudancas) if m.chave == "11")
        detalhe, paginas = visual.detalhes(p, p.mudancas[indice], 0)
        self.assertGreater(paginas, 1)
        self.assertTrue(detalhe)
        painel = Painel(self.servico, AUTOR, p, "link")
        painel._navegar(str(indice), None)
        painel._navegar("pares", None)
        for qtd in (25, 25, 1):
            painel.montar()
            menu = next(i for i in painel.walk_children() if isinstance(i, discord.ui.Select))
            self.assertEqual(len(menu.options), qtd)
            self.assertLessEqual(painel.content_length(), 4000)
            painel._navegar("mais", None)

    async def test_exclusao_de_cargo_som_e_emoji_previamente_pareados(self):
        for lado, numero in ((self.a, 100), (self.b, 200)):
            lado["roles"].append({"id": str(numero), "name": "Redação", "position": 2, "permissions": "0"})
            lado["emojis"].append({"id": str(numero + 1), "name": "cafe"})
            lado["soundboard-sounds"].append({"sound_id": str(numero + 2), "name": "cafe"})
        await self.plano(A, B)
        self.b["roles"].pop()
        self.b["emojis"].clear()
        self.b["soundboard-sounds"].clear()
        p = await self.plano(B)
        self.assertFalse(p.selecionadas())
        self.assertEqual(len(p.mudancas), 3)
        self.assertFalse((await self.aplicar(p, {0, 1, 2})).falhas)
        self.assertFalse((await self.plano(A)).mudancas)

    async def test_falha_de_criacao_antes_de_exclusao_preserva_canal(self):
        await self.plano(A, B)
        self.a["channels"] = [{"id": "999", "type": 0, "name": "novo"}]
        p = await self.plano()
        self.http.interromper = True
        lote = await self.aplicar(p, set(range(len(p.mudancas))))
        self.assertEqual(len(lote.falhas), 2)
        self.assertEqual(self.b["channels"][0]["id"], "22")
        self.assertFalse(any(metodo == "DELETE" for metodo, _, _ in self.http.escritas))

    def limitar(self, *recursos, segundos=3555.66):
        original = self.http.request
        tentativas = []

        async def com_limite(route, **kwargs):
            for recurso in recursos:
                if route.method == "POST" and route.url.endswith("/" + recurso):
                    tentativas.append(recurso)
                    if tentativas.count(recurso) == 1:
                        resposta = SimpleNamespace(
                            status=429,
                            headers={"Via": "teste"},
                            json=AsyncMock(return_value={"retry_after": segundos, "global": False}),
                        )
                        await kwargs["raise_for_status"](resposta)
            return await original(route, **kwargs)

        self.http.request = com_limite
        return tentativas

    async def aguardar(self, condicao):
        async def aguardar_evento():
            while not condicao():
                await asyncio.sleep(0.005)

        await asyncio.wait_for(aguardar_evento(), 3)

    async def test_429_do_discord_py_real_sem_espera_interna(self):
        async def responder(request):
            return web.json_response(
                {"retry_after": 3555.66, "global": False}, status=429, headers={"Via": "teste"}
            )

        api = web.Application()
        api.router.add_post("/guilds/{guild}/emojis", responder)
        async with TestServer(api) as servidor, aiohttp.ClientSession() as sessao:
            cliente = HTTPClient(asyncio.get_running_loop())
            cliente._HTTPClient__session = sessao
            cliente._global_over = asyncio.Event()
            cliente._global_over.set()
            with (
                patch.object(Route, "BASE", str(servidor.make_url("/")).rstrip("/")),
                self.assertRaises(discord.RateLimited) as erro,
            ):
                await asyncio.wait_for(Escritas(cliente).create_custom_emoji(int(A), "abc", "imagem"), 2)
            self.assertEqual(erro.exception.retry_after, 3555.66)
            self.assertTrue(cliente._global_over.is_set())
            self.assertIsNone(cliente.max_ratelimit_timeout)

    async def test_429_global_fica_com_cliente_do_bot(self):
        resposta = SimpleNamespace(
            status=429,
            headers={"Via": "teste"},
            json=AsyncMock(return_value={"global": True, "retry_after": 20}),
        )
        await observar(resposta)
        resposta.json.return_value = {"global": False}
        resposta.headers["Retry-After"] = "91.73"
        with self.assertRaises(discord.RateLimited) as limite:
            await observar(resposta)
        self.assertEqual(limite.exception.retry_after, 91.73)

    async def test_emoji_limitado_nao_trava_canal_cargo_som_e_cancelar_acorda(self):
        self.a["roles"].append({"id": "31", "name": "Editor", "position": 1, "permissions": "1024"})
        self.a["emojis"].append({"id": "34", "name": "privado"})
        self.a["channels"].extend(
            [
                {"id": "32", "type": 4, "name": "Equipe"},
                {"id": "33", "type": 0, "name": "assuntos", "parent_id": "32"},
            ]
        )
        self.a["soundboard-sounds"].extend(
            [
                {"sound_id": "35", "name": "preso", "emoji_id": "34"},
                {"sound_id": "36", "name": "livre"},
            ]
        )
        tentativas = self.limitar("emojis")
        p = await self.plano(A, B)
        pausado = asyncio.Event()

        async def progresso(app):
            if app.lote.esperas and not app.ativos:
                pausado.set()

        tarefa = asyncio.create_task(self.servico.aplicar(p, AUTOR, p.selecionadas(), progresso))
        await asyncio.wait_for(pausado.wait(), 2)
        app, painel = self.servico.ativos[p.vinculo.codigo]
        try:
            self.assertEqual(tentativas, ["emojis"])
            self.assertEqual([s["name"] for s in self.b["soundboard-sounds"]], ["livre"])
            self.assertEqual(self.b["channels"][-1]["name"], "assuntos")
            self.assertEqual(self.b["roles"][-1]["name"], "Editor")
            self.assertFalse(p.vinculo.pendentes)
            self.assertGreater(app.lote.esperas["emoji"] - time.time(), 3500)
            vista = Controle(painel, app)
            texto = json.dumps(vista.to_components(), ensure_ascii=False)
            self.assertIn("Cancelar push", texto)
            self.assertIn("Aguardando o Discord", texto)
            self.assertIn(":R>", texto)
            self.assertNotIn("privado", texto)
            self.assertNotIn("Equipe", texto)
            self.assertNotIn("Oficina", texto)
            self.assertLessEqual(vista.content_length(), 4000)
            self.assertLessEqual(vista.total_children_count, 40)
            self.assertIsNone(vista.timeout)
            with self.assertRaises(Aviso):
                await self.aplicar(await self.plano(B))
        finally:
            await app.cancelar()
        lote = await asyncio.wait_for(tarefa, 1)
        self.assertTrue(lote.cancelado)
        self.assertFalse(self.servico.banco.execucoes())
        self.assertFalse(self.servico.ativos)
        self.assertFalse(self.b["emojis"])
        self.assertEqual(len(self.b["channels"]), 3)

    async def test_retentativa_respeita_prazo_e_envia_dependencia(self):
        self.a["emojis"].append({"id": "34", "name": "ok"})
        self.a["soundboard-sounds"].append({"sound_id": "35", "name": "bip", "emoji_id": "34"})
        tentativas = self.limitar("emojis", segundos=1)
        p = await self.plano(A, B)
        inicio = time.monotonic()
        lote = await asyncio.wait_for(self.aplicar(p), 3)
        self.assertGreaterEqual(time.monotonic() - inicio, 1)
        self.assertEqual(tentativas, ["emojis", "emojis"])
        self.assertEqual(len(lote.feitos), 2)
        self.assertEqual(self.b["soundboard-sounds"][0]["emoji_id"], self.b["emojis"][0]["id"])
        self.assertFalse((await self.plano()).mudancas)

    async def suspender_apos_limite(self, p, mensagem=None, selecao=None):
        if selecao is None:
            selecao = p.selecionadas()

        async def suspender(app):
            if app.lote.esperas and not app.ativos:
                app.suspender()

        lote = await asyncio.wait_for(
            self.servico.aplicar(p, AUTOR, selecao, suspender, mensagem=mensagem), 2
        )
        self.assertTrue(lote.suspenso)
        self.assertEqual(len(self.servico.banco.execucoes()), 1)
        return lote

    def reiniciar(self, expirar=True):
        banco = self.servico.banco
        codigo, dados, cancelado = banco.execucoes()[0]
        lote = Lote.ler(dados, cancelado)
        if expirar:
            lote.esperas = {k: time.time() - 2 for k in lote.esperas}
            banco.salvar(banco.carregar(lote.origem), execucao=lote)
        self.servico = Sincronizacao(self.bot, banco.caminho)
        self.bot.wait_until_ready = AsyncMock()
        self.servico.iniciar()
        return codigo

    async def test_retomada_preserva_selecao_direcao_id_e_assunto_adiado(self):
        emoji = "200000000000000034"
        self.b["emojis"].append({"id": emoji, "name": "nuvem"})
        self.b["channels"].append({"id": "88", "type": 0, "name": "novidades", "topic": f"<:nuvem:{emoji}>"})
        self.b["soundboard-sounds"].append({"sound_id": "35", "name": "fora"})
        self.limitar("emojis")
        p = await self.plano(B, A)
        selecao = {i for i in p.selecionadas() if p.mudancas[i].chave != "35"}
        lote = await self.suspender_apos_limite(p, selecao=selecao)
        self.assertEqual(len(self.a["channels"]), 2)
        self.assertFalse(self.a["channels"][-1].get("topic"))
        self.reiniciar()
        await asyncio.wait_for(self.servico.recuperacao, 2)
        self.assertFalse(self.servico.banco.execucoes())
        self.assertEqual(len(self.a["channels"]), 2)
        self.assertEqual(len(self.a["emojis"]), 1)
        self.assertIn(self.a["emojis"][0]["id"], self.a["channels"][-1]["topic"])
        self.assertFalse(self.a["soundboard-sounds"])
        with self.servico.banco._conexao() as db:
            self.assertEqual(db.execute("SELECT DISTINCT lote FROM historico").fetchall(), [(lote.lote,)])

    async def test_reinicio_mantem_duas_esperas_e_restabelece_controle(self):
        self.a["emojis"].append({"id": "34", "name": "privado"})
        self.a["soundboard-sounds"].append({"sound_id": "35", "name": "bip"})
        tentativas = self.limitar("emojis", "soundboard-sounds")
        p = await self.plano(A, B)
        msg = SimpleNamespace(id=500, channel=SimpleNamespace(id=600), edit=AsyncMock())
        self.bot.get_partial_messageable = lambda *args, **kwargs: SimpleNamespace(
            get_partial_message=lambda _: msg
        )
        lote = await self.suspender_apos_limite(p, mensagem=msg)
        self.assertEqual(set(lote.esperas), {"emoji", "som"})
        msg.edit.reset_mock()
        codigo = self.reiniciar(expirar=False)
        await self.aguardar(lambda: msg.edit.await_count > 0)
        app, _painel = self.servico.ativos[codigo]
        try:
            self.assertEqual(len(tentativas), 2)
            controle = msg.edit.await_args.kwargs["view"]
            self.assertEqual(str(controle.to_components()).count(":R>"), 2)
            toque = SimpleNamespace(
                user=SimpleNamespace(id=BOT),
                guild_id=int(A),
                response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
                edit_original_response=AsyncMock(),
            )
            self.assertFalse(await controle.interaction_check(toque))
            toque.user.id = AUTOR
            self.assertTrue(await controle.interaction_check(toque))
            self.b["owner_id"] = "0"
            await controle.clicar(toque, "parar")
            self.assertFalse(app.parar.is_set())
            self.b["owner_id"] = str(AUTOR)
            await controle.clicar(toque, "detalhes")
            self.assertIn(
                "Oficina", str(toque.edit_original_response.await_args.kwargs["view"].to_components())
            )
            await controle.clicar(toque, "parar")
            self.assertTrue(app.lote.cancelado)
        finally:
            await app.cancelar()
            await asyncio.wait_for(self.servico.recuperacao, 2)
        self.assertIn("Push cancelado", str(msg.edit.await_args.kwargs["view"].to_components()))
        self.assertFalse(self.servico.banco.execucoes())

    async def test_retomada_bloqueada_se_origem_mudou(self):
        self.a["emojis"].append({"id": "34", "name": "antes"})
        self.limitar("emojis")
        await self.suspender_apos_limite(await self.plano(A, B))
        self.a["emojis"][0]["name"] = "depois"
        self.reiniciar()
        await self.servico.recuperacao
        self.assertFalse(self.b["emojis"])
        self.assertFalse(self.servico.banco.execucoes())

    async def test_retomada_bloqueada_se_admin_revogado(self):
        self.a["emojis"].append({"id": "34", "name": "antes"})
        self.limitar("emojis")
        await self.suspender_apos_limite(await self.plano(A, B))
        self.b["owner_id"] = "0"
        self.reiniciar()
        await self.servico.recuperacao
        self.assertFalse(self.b["emojis"])
        self.assertFalse(self.servico.banco.execucoes())

    async def test_cancelar_preserva_post_enviado_e_impede_exclusoes(self):
        await self.plano(A, B)
        self.a["channels"] = [
            {"id": "60", "type": 0, "name": "um"},
            {"id": "61", "type": 0, "name": "dois"},
        ]
        p = await self.plano()
        enviado = asyncio.Event()
        confirmar = asyncio.Event()
        requisitar = self.http.request

        async def aguardar_resposta(route, **kwargs):
            retorno = await requisitar(route, **kwargs)
            if route.method == "POST":
                enviado.set()
                await confirmar.wait()
            return retorno

        self.http.request = aguardar_resposta
        tarefa = asyncio.create_task(self.aplicar(p, set(range(len(p.mudancas)))))
        await asyncio.wait_for(enviado.wait(), 2)
        app, _ = self.servico.ativos[p.vinculo.codigo]
        await app.cancelar()
        self.assertTrue(self.servico.banco.execucoes()[0][2])
        confirmar.set()
        lote = await asyncio.wait_for(tarefa, 2)
        self.assertTrue(lote.cancelado)
        self.assertEqual(len(lote.feitos), 1)
        self.assertEqual([i["name"] for i in self.b["channels"]], ["geral", "um"])
        self.assertEqual((await self.plano()).mapa["60"], self.b["channels"][-1]["id"])
        self.assertFalse(self.servico.banco.execucoes())

    async def test_recuperar_painel_apagado_com_push_sem_repetir_pedidos(self):
        self.a["emojis"].append({"id": "34", "name": "interno"})
        tentativas = self.limitar("emojis")
        p = await self.plano(A, B)
        erro = discord.NotFound(SimpleNamespace(status=404, reason=""), {"code": 10008})
        antiga = SimpleNamespace(id=101, channel=SimpleNamespace(id=102), edit=AsyncMock(side_effect=erro))
        nova = SimpleNamespace(id=201, channel=SimpleNamespace(id=202), edit=AsyncMock())
        ctx = SimpleNamespace(
            guild=SimpleNamespace(id=int(A)),
            reply=AsyncMock(return_value=nova),
            author=SimpleNamespace(id=AUTOR, guild_permissions=discord.Permissions(administrator=True)),
        )
        tarefa = asyncio.create_task(self.servico.aplicar(p, AUTOR, p.selecionadas(), mensagem=antiga))
        await self.aguardar(
            lambda: bool(self.servico.ativos) and bool(self.servico.ativos[p.vinculo.codigo][0].lote.esperas)
        )
        app, _ = self.servico.ativos[p.vinculo.codigo]
        try:
            await self.servico.executar(ctx, "push", [])
            await self.aguardar(lambda: nova.edit.await_count > 0)
            vista = nova.edit.await_args.kwargs["view"]
            self.assertIsInstance(vista, Controle)
            self.assertIn("Cancelar push", str(vista.to_components()))
            self.assertEqual(tentativas, ["emojis"])
            dados = json.loads(self.servico.banco.execucoes()[0][1])
            self.assertEqual((dados["canal"], dados["mensagem"]), (202, 201))
        finally:
            await app.cancelar()
            await asyncio.wait_for(tarefa, 2)
        self.assertIn("Push cancelado", str(nova.edit.await_args.kwargs["view"].to_components()))

    async def test_cancelar_nao_apaga_o_prazo_do_servidor(self):
        self.a["emojis"].append({"id": "34", "name": "ok"})
        tentativas = self.limitar("emojis")
        prazos = []

        async def cancelar(app):
            if app.lote.esperas:
                prazos.append(app.lote.esperas["emoji"])
                await app.cancelar()

        for argumento in (B, None):
            p = await self.plano(A, argumento)
            await asyncio.wait_for(self.servico.aplicar(p, AUTOR, p.selecionadas(), cancelar), 2)
        self.assertEqual(tentativas, ["emojis"])
        self.assertEqual(prazos[0], prazos[1])
        self.assertFalse(self.servico.banco.limites(A))
        self.assertFalse(self.servico.banco.execucoes())

    async def test_queda_com_post_sem_resposta_nao_duplica_nem_exclui(self):
        await self.plano(A, B)
        self.a["channels"] = [{"id": "31", "name": "outro", "type": 0}]
        p = await self.plano()
        lote = Lote.criar(p, AUTOR, set(range(len(p.mudancas))))
        p.vinculo.pendentes["31"] = lote.lote
        self.servico.banco.salvar(p.vinculo, execucao=lote)
        self.b["channels"].append({"id": "32", "name": "outro", "type": 0})
        self.reiniciar()
        await self.servico.recuperacao
        self.assertFalse(self.servico.banco.execucoes())
        self.assertFalse(self.http.escritas)
        novo = await self.plano()
        self.assertEqual(next(m.grupo for m in novo.mudancas if m.chave == "31"), "revisar")
        self.assertFalse(novo.selecionadas())

    async def test_queda_depois_de_cancelar_nao_reinicia_o_push(self):
        self.a["emojis"].append({"id": "34", "name": "ok"})
        p = await self.plano(A, B)
        lote = Lote.criar(p, AUTOR, p.selecionadas())
        self.servico.banco.salvar(p.vinculo, execucao=lote)
        self.servico.banco.cancelar(p.vinculo.codigo, lote.lote)
        self.servico.banco.salvar(p.vinculo, execucao=lote)
        self.reiniciar(expirar=False)
        await self.servico.recuperacao
        self.assertFalse(self.http.escritas)
        self.assertFalse(self.servico.banco.execucoes())

    async def test_relatorio_de_falha_tem_detalhes_somente_no_privado(self):
        self.a["emojis"].append({"id": "34", "name": "confidencial"})
        self.http.interromper = True
        p = await self.plano(A, B)
        msg = SimpleNamespace(id=2, channel=SimpleNamespace(id=3), edit=AsyncMock())
        lote = await self.servico.aplicar(p, AUTOR, p.selecionadas(), mensagem=msg)
        publico = msg.edit.await_args.kwargs["view"]
        self.assertIsInstance(publico, Controle)
        self.assertTrue(publico.final)
        self.assertIn("Ver pendências", str(publico.to_components()))
        self.assertNotIn("confidencial", str(publico.to_components()))
        self.assertIn("confidencial", str(visual.resultado(lote, p.destino).to_components()))
        await publico.on_timeout()
        self.assertNotIn("Ver pendências", str(msg.edit.await_args.kwargs["view"].to_components()))

    async def test_oitenta_operacoes_confirmadas_e_queda_na_proxima(self):
        self.a["emojis"] = [{"id": str(1000 + i), "name": f"item_{i}"} for i in range(82)]
        original = self.http.request
        limitar = True

        async def enviar(route, **kwargs):
            nonlocal limitar
            if route.method == "POST" and len(self.b["emojis"]) == 80 and limitar:
                limitar = False
                raise discord.RateLimited(3555.66)
            return await original(route, **kwargs)

        self.http.request = enviar
        p = await self.plano(A, B)
        pausa = asyncio.Event()

        async def progresso(app):
            if app.lote.esperas and not app.ativos:
                pausa.set()

        tarefa = asyncio.create_task(self.servico.aplicar(p, AUTOR, p.selecionadas(), progresso))
        await asyncio.wait_for(pausa.wait(), 10)
        await asyncio.wait_for(self.servico.fechar(), 2)
        lote = await tarefa
        self.assertEqual(len(lote.feitos), 80)
        self.assertTrue(lote.suspenso)
        self.assertFalse(self.servico.banco.carregar(A).pendentes)
        self.reiniciar()
        await asyncio.wait_for(self.servico.recuperacao, 3)
        self.assertEqual(len(self.b["emojis"]), 82)
        self.assertEqual(len(self.http.escritas), 82)
        self.assertFalse(self.servico.banco.execucoes())
        self.assertFalse((await self.plano()).mudancas)

    async def test_perda_de_admin_durante_espera_impede_retentativa_e_exclusao(self):
        await self.plano(A, B)
        self.a["channels"].clear()
        self.a["emojis"].append({"id": "34", "name": "ok"})
        tentativas = self.limitar("emojis")
        p = await self.plano()

        async def avanca_relogio(app):
            if app.lote.esperas:
                self.b["owner_id"] = "0"
                app.lote.esperas["emoji"] = time.time() - 1

        lote = await asyncio.wait_for(
            self.servico.aplicar(p, AUTOR, set(range(len(p.mudancas))), avanca_relogio), 2
        )
        self.assertIn("Administrador", lote.aviso)
        self.assertEqual(tentativas, ["emojis"])
        self.assertFalse(self.http.escritas)
        self.assertEqual(self.b["channels"][0]["id"], "22")

    async def test_duas_esperas_terminam_em_horarios_diferentes(self):
        self.a["emojis"].append({"id": "34", "name": "ok"})
        self.a["soundboard-sounds"].append({"sound_id": "35", "name": "bip"})
        tentativas = self.limitar("emojis", "soundboard-sounds")
        p = await self.plano(A, B)
        passos = []

        async def progresso(app):
            if app.ativos:
                return
            if set(app.lote.esperas) == {"emoji", "som"}:
                passos.append("primeiro")
                app.lote.esperas["som"] = time.time() - 1
            elif "emoji" in app.lote.esperas:
                passos.append("segundo")
                self.assertEqual(len(self.b["soundboard-sounds"]), 1)
                self.assertFalse(self.b["emojis"])
                app.lote.esperas["emoji"] = time.time() - 1

        lote = await asyncio.wait_for(self.servico.aplicar(p, AUTOR, p.selecionadas(), progresso), 2)
        self.assertEqual(passos, ["primeiro", "segundo"])
        self.assertEqual(tentativas[-2:], ["soundboard-sounds", "emojis"])
        self.assertEqual(len(lote.feitos), 2)
        self.assertFalse(lote.aviso)
        self.assertFalse(lote.esperas)

    async def test_87_estaticos_em_servidor_novo_sem_post_excedente(self):
        self.b["premium_tier"] = 0
        self.a["emojis"] = [{"id": str(i), "name": f"icone_{i}"} for i in range(100, 187)]
        p = await self.plano(A, B)
        self.assertFalse(self.http.escritas)
        painel = Painel(self.servico, AUTOR, p, "push")
        self.assertEqual(len(painel.selecao), 50)
        self.assertIn("37** sem vaga", str(painel.to_components()))
        self.assertIn("Novos emojis", str(painel.to_components()))
        self.assertLessEqual(painel.total_children_count, 40)
        self.assertLessEqual(painel.content_length(), 4000)
        painel._navegar("filtrar", "emojis")
        painel._navegar("86", None)
        painel._navegar("alternar", None)
        painel._navegar("revisar", None)
        painel.montar()
        self.assertIn("retire **1**", str(painel.to_components()))
        self.assertNotIn("Aplicar 51", str(painel.to_components()))
        with self.assertRaisesRegex(Aviso, "excede"):
            await self.aplicar(p, painel.selecao)
        self.assertFalse(self.http.escritas)
        painel._navegar("voltar", None)
        painel._navegar("0", None)
        painel._navegar("alternar", None)
        lote = await self.aplicar(p, painel.selecao)
        self.assertEqual((len(lote.feitos), lote.restantes), (50, 37))
        self.assertEqual(len(self.http.escritas), 50)
        self.assertIn("icone_186", [e["name"] for e in self.b["emojis"]])
        self.assertFalse(lote.esperas)
        self.assertFalse((await self.plano()).selecionadas())

    async def test_105_de_142_pausa_e_retomada_exatamente_uma_vez(self):
        self.b["premium_tier"] = 0
        self.a["roles"].extend(
            {"id": str(i), "name": f"cargo_{i}", "permissions": "0", "position": i} for i in range(100, 128)
        )
        self.a["channels"].extend({"id": str(i), "name": f"canal_{i}", "type": 0} for i in range(200, 225))
        self.a["emojis"] = [
            {"id": str(i), "name": f"icone_{i}", "animated": i >= 350} for i in range(300, 387)
        ]
        original = self.http.request
        pausas = []

        async def responder(route, **kwargs):
            if (
                route.method == "POST"
                and route.url.endswith("/emojis")
                and len(self.b["emojis"]) == 50
                and not pausas
            ):
                pausas.append(time.time())
                raise discord.RateLimited(3555.66)
            return await original(route, **kwargs)

        self.http.request = responder
        p = await self.plano(A, B)
        self.assertEqual(len(p.selecionadas()), 142)

        async def progresso(app):
            if app.lote.esperas and not app.ativos:
                self.assertEqual(len(app.lote.feitos), 105)
                publico = str(visual.progresso(app).to_component_dict())
                self.assertIn("Emojis em pausa", publico)
                self.assertIn("37 na fila", publico)
                self.assertNotIn("icone_350", publico)
                privado = str(visual.progresso(app, privado=True).to_component_dict())
                self.assertIn("Animados 37", privado)
                self.assertIn("icone_350", privado)
                app.suspender()

        lote = await asyncio.wait_for(self.servico.aplicar(p, AUTOR, p.selecionadas(), progresso), 8)
        self.assertTrue(lote.suspenso, lote.aviso)
        self.assertGreaterEqual(lote.esperas["emoji"], pausas[0] + 3555.66)
        self.assertIn(
            "Próxima tentativa",
            str(Painel(self.servico, AUTOR, await self.plano(), "push").to_components()),
        )
        self.assertEqual(len(self.b["emojis"]), 50)
        self.reiniciar()
        await asyncio.wait_for(self.servico.recuperacao, 5)
        self.assertEqual(len(self.b["emojis"]), 87)
        self.assertEqual(len({e["name"] for e in self.b["emojis"]}), 87)
        self.assertEqual(sum(e["animated"] for e in self.b["emojis"]), 37)
        with self.servico.banco._conexao() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM historico").fetchone()[0], 142)
        self.assertFalse(self.servico.banco.execucoes())

    async def test_lotacao_na_api_bloqueia_apenas_criacoes_do_mesmo_tipo(self):
        self.b["premium_tier"] = 1
        self.a["emojis"] = [
            {"id": str(i), "name": f"icone_{i}", "animated": i == 100} for i in range(100, 140)
        ]
        self.a["soundboard-sounds"].append({"sound_id": "99", "name": "bip", "emoji_id": "138"})
        chamadas = []
        original = self.http.request

        async def responder(route, **kwargs):
            if route.method == "POST" and route.url.endswith("/emojis"):
                chamadas.append(kwargs["json"]["name"])
                if chamadas[-1] != "icone_100":
                    raise discord.HTTPException(
                        SimpleNamespace(status=400, reason=""), {"code": 30008, "message": "full"}
                    )
            return await original(route, **kwargs)

        self.http.request = responder
        p = await self.plano(A, B)
        lote = await self.aplicar(p)
        self.assertEqual(chamadas, ["icone_138", "icone_100"])
        self.assertEqual(len(lote.feitos), 1)
        self.assertEqual(len(lote.falhas), 40)
        self.assertFalse(self.b["soundboard-sounds"])
        self.assertFalse(lote.esperas)
        self.assertFalse(p.vinculo.pendentes)
        self.assertIn("Sem vagas para emojis estáticos", str(visual.resultado(lote).to_components()))

    async def test_sem_novos_emojis_reversivel_e_sem_referencias_quebradas(self):
        self.a["premium_tier"] = 0
        self.b["emojis"] = [{"id": "101", "name": "nub"}, {"id": "102", "name": "sol"}]
        self.b["channels"].append({"id": "31", "name": "lobby", "type": 0})
        self.b["soundboard-sounds"] = [
            {"sound_id": "142", "name": "com_emoji", "emoji_id": "102"},
            {"sound_id": "143", "name": "livre"},
        ]
        p = await self.plano(B, A)
        painel = Painel(self.servico, AUTOR, p, "push")
        inicial = set(painel.selecao)
        self.assertEqual(p.mudancas[0].chave, "102")
        painel._navegar("sem_emojis", None)
        painel.montar()
        self.assertIn("Restaurar seleção", str(painel.to_components()))
        self.assertFalse(p.dependencias(painel.selecao))
        self.assertEqual({p.mudancas[i].chave for i in painel.retiradas}, {"101", "102", "142"})
        painel._navegar("restaurar", None)
        self.assertEqual(painel.selecao, inicial)
        painel._navegar("sem_emojis", None)
        painel._navegar("revisar", None)
        painel.montar()
        self.assertIn("Itens que dependem deles **1**", str(painel.to_components()))
        lote = await self.aplicar(p, painel.selecao)
        self.assertFalse(lote.falhas)
        self.assertFalse(self.a["emojis"])
        self.assertEqual(self.a["channels"][-1]["name"], "lobby")
        self.assertEqual([s["name"] for s in self.a["soundboard-sounds"]], ["livre"])

    async def test_vagas_reais_e_prioridade_de_assunto_com_uma_vaga(self):
        self.b["premium_tier"] = 0
        self.b["roles"].append(
            {
                "id": "61",
                "position": 1,
                "name": "Assinante",
                "permissions": "0",
                "managed": True,
                "tags": {"subscription_listing_id": "9"},
            }
        )
        self.b["emojis"] = [{"id": str(i), "name": f"s_{i}"} for i in range(100, 149)]
        self.b["emojis"].extend(
            [
                {"id": "151", "name": "twitch", "managed": True},
                {"id": "152", "name": "sub", "roles": ["61"]},
                {"id": "153", "name": "gif", "animated": True},
            ]
        )
        chave = "100000000000000076"
        self.a["emojis"] = [{"id": "40", "name": "livre"}, {"id": chave, "name": "alvo"}]
        self.a["channels"][0]["topic"] = f"<:alvo:{chave}>"
        p = await self.plano(A, B)
        self.assertEqual(emojis.vagas(p.destino), {"estatico": 1, "animado": 49, "assinante": 24})
        lote = await self.aplicar(p)
        self.assertFalse(lote.falhas)
        self.assertEqual(self.b["emojis"][-1]["name"], "alvo")
        self.assertIn(self.b["emojis"][-1]["id"], self.b["channels"][0]["topic"])
        for nivel, limite in enumerate((50, 100, 150, 250)):
            self.b["premium_tier"] = nivel
            self.assertEqual((await self.plano()).destino.limite_emojis, limite)
        self.b.update(premium_tier=0, features=["MORE_EMOJI"])
        self.assertEqual((await self.plano()).destino.limite_emojis, 200)

    async def test_queda_de_nivel_durante_pausa_poupa_pedidos_e_mantem_vagas_animadas(self):
        self.b["premium_tier"] = 1
        self.b["emojis"] = [{"id": str(i), "name": f"s_{i}"} for i in range(100, 150)]
        self.a["emojis"] = [
            {"id": "31", "name": "extra"},
            {"id": "32", "name": "animado", "animated": True},
        ]
        self.a["soundboard-sounds"].append({"sound_id": "33", "name": "preso", "emoji_id": "31"})
        tentativas = self.limitar("emojis")
        await self.suspender_apos_limite(await self.plano(A, B))
        self.b["premium_tier"] = 0
        self.reiniciar()
        await asyncio.wait_for(self.servico.recuperacao, 3)
        self.assertEqual(tentativas, ["emojis", "emojis"])
        self.assertEqual(len(self.b["emojis"]), 51)
        self.assertEqual(self.b["emojis"][-1]["name"], "animado")
        self.assertFalse(self.b["soundboard-sounds"])
        self.assertFalse(self.servico.banco.execucoes())
        self.assertFalse(self.servico.banco.carregar(A).pendentes)

    async def test_429_respeita_o_maior_prazo_e_escopo_global(self):
        resposta = SimpleNamespace(
            status=429,
            headers={"Via": "teste", "Retry-After": "61"},
            json=AsyncMock(return_value={"retry_after": 60.3}),
        )
        with self.assertRaises(discord.RateLimited) as erro:
            await observar(resposta)
        self.assertEqual(erro.exception.retry_after, 61)
        resposta.headers["X-RateLimit-Scope"] = "global"
        await observar(resposta)

    async def test_categorias_com_cargos_premium_preservam_acessos_sem_icones(self):
        self.a["features"] = ["ROLE_ICONS", "ENHANCED_ROLE_COLORS"]
        self.a["roles"].extend(
            [
                {
                    "id": "31",
                    "name": "Equipe",
                    "position": 2,
                    "permissions": "1024",
                    "icon": "hash",
                    "colors": {"primary_color": 123, "secondary_color": 456},
                },
                {"id": "32", "name": "Leitor", "position": 1, "permissions": "0", "unicode_emoji": "⭐"},
            ]
        )
        acesso = [
            {"id": A, "type": 0, "allow": "0", "deny": "1024"},
            {"id": "31", "type": 0, "allow": "1024", "deny": "0"},
            {"id": "32", "type": 0, "allow": "1024", "deny": "2048"},
        ]
        self.a["channels"].extend(
            [
                {"id": "41", "type": 4, "name": "INFORMAÇÕES", "permission_overwrites": acesso},
                {"id": "42", "type": 4, "name": "SOCIAL", "permission_overwrites": acesso},
                {"id": "43", "type": 0, "name": "regras", "parent_id": "41", "permission_overwrites": acesso},
                {
                    "id": "44",
                    "type": 0,
                    "name": "bate-papo",
                    "parent_id": "42",
                    "permission_overwrites": acesso,
                },
            ]
        )
        self.b["premium_tier"] = 0
        self.b["emojis"] = [{"id": str(i), "name": f"local_{i}"} for i in range(100, 150)]
        self.a["emojis"] = [{"id": str(i), "name": f"fora_{i}"} for i in range(200, 275)]
        origem = copy.deepcopy(self.a)
        p = await self.plano(A, B)
        painel = Painel(self.servico, AUTOR, p, "push")
        self.assertEqual(len(p.estrutura & painel.selecao), 4)
        self.assertIn("4/4", str(painel.to_components()))
        self.assertIn("visual adaptado", str(painel.to_components()))
        self.assertEqual(p.origem.itens["31"].dados["icon"], "hash")
        self.assertFalse(self.http.escritas)
        self.http.get_from_cdn = AsyncMock(side_effect=AssertionError("mídia incompatível"))
        lote = await self.aplicar(p)
        self.assertFalse(lote.falhas or lote.aviso)
        self.http.get_from_cdn.assert_not_awaited()
        self.assertEqual(self.a, origem)
        for cargo in self.b["roles"][2:]:
            self.assertNotIn("icon", cargo)
            self.assertNotIn("unicode_emoji", cargo)
            self.assertIsNone(cargo["colors"]["secondary_color"])
        equipe = next(r for r in self.b["roles"] if r["name"] == "Equipe")
        self.assertEqual(equipe["colors"]["primary_color"], 123)
        self.assertEqual(equipe["permissions"], "1024")
        mapa = (await self.plano()).mapa
        for canal in self.b["channels"][1:]:
            self.assertEqual(
                {r["id"]: (r["allow"], r["deny"]) for r in canal["permission_overwrites"]},
                {B: ("0", "1024"), mapa["31"]: ("1024", "0"), mapa["32"]: ("1024", "2048")},
            )
            if canal["type"] == 0:
                self.assertEqual(canal["parent_id"], mapa["41" if canal["name"] == "regras" else "42"])
        for lado in (A, B):
            novo = await self.plano(lado)
            self.assertFalse([m for m in novo.mudancas if m.item.tipo in ("cargo", "categoria", "canal")])
        self.b["features"] = list(self.a["features"])
        habilitado = await self.plano()
        self.assertEqual(
            {k for m in habilitado.mudancas if m.item.tipo == "cargo" for k in m.campos},
            {"icon", "unicode_emoji", "colors"},
        )

    async def test_sem_vagas_cria_canal_e_completa_so_assunto_quando_liberar(self):
        emoji = "100000000000004001"
        assunto = f"Veja <:sol:{emoji}>"
        self.b["premium_tier"] = 0
        self.b["emojis"] = [{"id": str(i), "name": f"existente_{i}"} for i in range(100, 150)]
        self.a["emojis"].append({"id": emoji, "name": "sol"})
        self.a["channels"].append({"id": "50", "name": "dicas", "type": 0, "topic": assunto})
        p = await self.plano(A, B)
        self.assertEqual(p.assuntos_pendentes(p.selecionadas()), {p.criacoes["50"]: {emoji}})
        self.assertIn("sem o assunto", str(Painel(self.servico, AUTOR, p, "push").to_components()))
        lote = await self.aplicar(p)
        self.assertFalse(lote.falhas or lote.aviso)
        self.assertIn("assunto pendente", str(visual.resultado(lote).to_components()))
        criado = self.b["channels"][-1]
        self.assertNotIn("topic", criado)
        self.assertEqual((await self.plano()).mapa["50"], criado["id"])
        self.assertFalse((await self.plano()).selecionadas())
        inverso = await self.plano(B)
        self.assertFalse([m for m in inverso.mudancas if "topic" in m.campos])
        self.b["emojis"].pop()
        self.http.escritas.clear()
        lote = await self.aplicar(await self.plano())
        self.assertFalse(lote.falhas or lote.aviso)
        self.assertEqual([metodo for metodo, _, _ in self.http.escritas], ["POST", "PATCH"])
        self.assertEqual(self.http.escritas[-1][1], ["channels", criado["id"]])
        self.assertEqual(criado["topic"], assunto.replace(emoji, self.b["emojis"][-1]["id"]))
        self.assertEqual(self.a["channels"][-1]["topic"], assunto)
        self.assertFalse((await self.plano()).selecionadas())

    async def test_cargo_ambiguo_indica_dependencia_sem_aprovar_conflitos_ou_exclusoes(self):
        for servidor, ids in ((self.a, ("31",)), (self.b, ("32", "33"))):
            servidor["roles"].extend(
                {"id": k, "name": "Staff", "position": 1, "permissions": "0"} for k in ids
            )
        await self.plano(A, B)
        self.a["channels"].clear()
        self.a["channels"].extend(
            [
                {
                    "id": "41",
                    "name": "Social",
                    "type": 4,
                    "permission_overwrites": [{"id": "31", "type": 0, "allow": "0", "deny": "1024"}],
                },
                {"id": "42", "name": "regras", "type": 0, "parent_id": "41"},
                {
                    "id": "43",
                    "name": "privado",
                    "type": 0,
                    "permission_overwrites": [{"id": "123", "type": 1, "allow": "0", "deny": "1024"}],
                },
            ]
        )
        p = await self.plano()
        painel = Painel(self.servico, AUTOR, p, "push")
        self.assertFalse(painel.selecao & p.estrutura)
        painel._navegar("incluir_canais", None)
        self.assertFalse(painel.selecao & p.estrutura)
        painel._navegar("filtrar", "canais")
        painel.montar()
        self.assertIn("revise `@Staff`", str(painel.to_components()))
        painel._navegar(str(p.criacoes["42"]), None)
        painel.montar()
        self.assertIn("Ver cargo", str(painel.to_components()))
        painel._navegar(str(p.criacoes["31"]), None)
        painel._navegar("alternar", None)
        painel.montar()
        self.assertIn("Incluir canais · 2", str(painel.to_components()))
        painel._navegar("incluir_canais", None)
        self.assertEqual(p.estrutura & painel.selecao, {p.criacoes["41"], p.criacoes["42"]})
        self.assertFalse([i for i in painel.selecao if p.mudancas[i].acao == "excluir"])
        self.assertFalse(self.http.escritas)
        with self.assertRaises(Aviso):
            await self.aplicar(p, {p.criacoes["41"], p.criacoes["42"]})
        self.assertFalse(self.http.escritas)

    async def test_sem_novos_emojis_mantem_o_canal_e_nao_apaga_o_assunto_anterior(self):
        chave = "100000000000003215"
        assunto = f"Confira <:lua:{chave}>"
        self.a["emojis"].append({"id": chave, "name": "lua"})
        self.b["channels"][0]["topic"] = "Texto do destino"
        await self.plano(A, B)
        self.a["channels"][0].update(name="conversas", topic=assunto)
        self.a["channels"].append({"id": "70", "name": "regras", "type": 0, "topic": assunto})
        p = await self.plano()
        painel = Painel(self.servico, AUTOR, p, "push")
        painel._navegar("sem_emojis", None)
        self.assertIn(p.criacoes["70"], painel.selecao)
        painel._navegar(str(p.criacoes["70"]), None)
        painel.montar()
        privado = str(painel.to_components())
        self.assertIn("Assunto pendente", privado)
        self.assertIn("depende de `lua`", privado)
        lote = await self.aplicar(p, painel.selecao)
        self.assertFalse(lote.aviso or lote.falhas)
        self.assertFalse(self.b["emojis"])
        self.assertEqual(self.b["channels"][0]["name"], "conversas")
        self.assertEqual(self.b["channels"][0]["topic"], "Texto do destino")
        self.assertEqual(self.b["channels"][1]["name"], "regras")
        self.assertIsNone(self.b["channels"][1].get("topic"))
        self.assertNotIn("lua", str(visual.resultado(lote).to_components()))
        self.assertNotIn("regras", str(visual.resultado(lote).to_components()))

    async def test_emoji_falha_antes_ou_depois_do_canal_sem_bloquear_estrutura(self):
        chave = "100000000000003215"
        self.a["emojis"].append({"id": chave, "name": "lua"})
        self.a["channels"].extend(
            [
                {"id": str(i), "type": 0, "name": f"sala_{i}", "topic": f"<:lua:{chave}>"}
                for i in range(70, 76)
            ]
        )
        original = self.http.request
        pronto = asyncio.Event()
        falhou = asyncio.Event()

        async def responder(route, **kwargs):
            if route.method == "POST" and route.url.endswith("/emojis"):
                await pronto.wait()
                falhou.set()
                raise discord.HTTPException(SimpleNamespace(status=400, reason=""), {"code": 30008})
            if (
                route.method == "POST"
                and route.url.endswith("/channels")
                and kwargs["json"]["name"] == "sala_71"
            ):
                pronto.set()
                await falhou.wait()
            return await original(route, **kwargs)

        self.http.request = responder
        p = await self.plano(A, B)
        lote = await asyncio.wait_for(self.aplicar(p), 3)
        self.assertFalse(lote.aviso)
        self.assertEqual(len(lote.falhas), 1)
        self.assertEqual(len(self.b["channels"]), 7)
        self.assertEqual(sum(t.falta_assunto for t in lote.feitos), 6)
        self.assertFalse(p.vinculo.pendentes)
        self.assertFalse(self.servico.banco.execucoes())
        self.assertFalse([m for m in (await self.plano(B)).mudancas if "topic" in m.campos])

    async def test_nao_cria_canal_sem_regra_de_acesso_se_cargo_falha(self):
        self.a["roles"].append(
            {"id": "80", "name": "Reservado", "position": 1, "permissions": "1024", "icon": "hash"}
        )
        self.a["channels"].extend(
            [
                {
                    "id": "81",
                    "type": 4,
                    "name": "equipe",
                    "permission_overwrites": [{"type": 0, "id": "80", "allow": "0", "deny": "1024"}],
                },
                {"id": "82", "type": 0, "name": "restrito", "parent_id": "81"},
                {"id": "83", "type": 0, "name": "livre"},
            ]
        )
        original = self.http.request

        async def responder(route, **kwargs):
            if route.method == "POST" and route.url.endswith("/roles"):
                raise discord.Forbidden(SimpleNamespace(status=403, reason=""), {"code": 50013})
            return await original(route, **kwargs)

        self.http.request = responder
        p = await self.plano(A, B)
        self.assertTrue(p.estrutura <= p.selecionadas())
        lote = await self.aplicar(p)
        self.assertEqual({etapa.chave for etapa, _ in lote.falhas}, {"80", "81", "82"})
        self.assertEqual([c["name"] for c in self.b["channels"]], ["geral", "livre"])
        self.assertFalse(p.vinculo.pendentes)

    def _cargo(self, lado, ident, nome, posicao, gerido=False):
        item = {"id": str(ident), "name": nome, "position": posicao, "permissions": "0", "managed": gerido}
        lado["roles"].append(item)
        return item

    async def test_cargos_intercalados_hierarquia_real_e_reverso(self):
        for numero, nome in enumerate(("Verde", "Verde escuro", "Azul escuro", "Staff"), 1):
            self._cargo(self.a, 100 + numero, nome, numero)
            self._cargo(self.b, 200 + numero, nome, (6, 4, 3, 1)[numero - 1])
        local = self._cargo(self.b, 300, "Somente aqui", 2)
        bot = self._cargo(self.b, 301, "Integração", 5, True)
        for lado, n in ((self.a, 1040), (self.b, 2040)):
            self._cargo(lado, n, "Acima do Osaka", 11)
        p = await self.plano(A, B)
        self.assertEqual(len(p.cargos_protegidos), 1)
        self.assertIn(p.ordem_cargos, p.selecionadas())
        detalhes = str(visual.detalhes(p, p.mudancas[p.ordem_cargos], 0)[0][0].content)
        self.assertLess(detalhes.index("Staff"), detalhes.index("Verde escuro"))
        lote = await self.aplicar(p)
        self.assertFalse(lote.falhas or lote.aviso)
        self.assertEqual((local["position"], bot["position"]), (1, 5))
        self.assertEqual([r["position"] for r in self.b["roles"][2:6]], [2, 3, 4, 6])
        self.assertEqual({d["id"] for d in self.http.escritas[0][2]}, {"201", "202", "203", "204", "300"})
        self.assertEqual([m.chave for m in (await self.plano()).mudancas], ["300"])
        self.b["roles"][2]["position"], self.b["roles"][3]["position"] = 3, 2
        p = await self.plano()
        self.assertNotIn(p.ordem_cargos, p.selecionadas())
        painel = Painel(self.servico, AUTOR, p, "push")
        self.assertIn("Ver ordem dos cargos", str(painel.to_components()))
        painel._navegar(str(p.ordem_cargos), None)
        painel.montar()
        self.assertIn("Usar ordem da origem", str(painel.to_components()))
        reverso = await self.plano(B)
        self.assertIn(reverso.ordem_cargos, reverso.selecionadas())
        self.assertFalse((await self.aplicar(reverso, {reverso.ordem_cargos})).falhas)
        self.assertEqual([m.chave for m in (await self.plano()).mudancas], ["300"])

    async def test_cargos_novos_fora_da_ordem_e_empate(self):
        for ident, nome, posicao in [(55, "Verde", 1), (45, "Azul", 1), (60, "Staff", 7), (53, "Rosa", 1)]:
            self._cargo(self.a, ident, nome, posicao)
        self.assertFalse((await self.aplicar(await self.plano(A, B))).falhas)
        self.assertEqual(
            [d["name"] for acao, _, d in self.http.escritas if acao == "POST"],
            ["Staff", "Azul", "Rosa", "Verde"],
        )
        self.assertFalse((await self.plano()).mudancas)

    async def test_cargos_115_e_sucesso_sem_movimento(self):
        self.b["roles"][1]["position"] = 116
        for n in range(1, 116):
            self._cargo(self.a, 1000 + n, f"cor_{n}", n)
            self._cargo(self.b, 2000 + n, f"cor_{n}", 116 - n)
        p = await self.plano(A, B)
        original = self.http.request
        tentativas = []

        async def ignorar(route, **kwargs):
            if route.method == "PATCH" and route.url.endswith("/roles"):
                tentativas.append(kwargs["json"])
                return copy.deepcopy(self.b["roles"])
            return await original(route, **kwargs)

        self.http.request = ignorar
        lote = await self.aplicar(p)
        self.assertEqual(len(tentativas), 2)
        self.assertFalse(lote.feitos)
        self.assertIn("não confirmou a ordem", lote.falhas[0][1])
        self.assertEqual(tentativas[0], list(reversed(tentativas[1])))
        self.http.request = original
        self.assertFalse((await self.aplicar(await self.plano())).falhas)
        self.assertFalse((await self.plano()).mudancas)

    async def test_palco_forum_e_voz_com_e_sem_comunidade(self):
        self.a.update(features=["COMMUNITY"], premium_tier=3)
        self.b.update(features=[], premium_tier=0)
        self.a["channels"].extend(
            [
                {"id": "50", "type": 4, "name": "Eventos"},
                {"id": "51", "type": 13, "name": "Lo-Fi 24hrs", "parent_id": "50", "bitrate": 96000},
                {
                    "id": "52",
                    "type": 2,
                    "name": "Call Staffs",
                    "parent_id": "50",
                    "bitrate": 384000,
                    "user_limit": 6,
                },
                {"id": "53", "type": 15, "name": "Propostas", "parent_id": "50"},
            ]
        )
        p = await self.plano(A, B)
        self.assertEqual({p.mudancas[i].chave for i in p.estrutura & p.selecionadas()}, {"50", "52"})
        self.assertIn("Ative Comunidade", str(Painel(self.servico, AUTOR, p, "push").to_components()))
        lote = await self.aplicar(p)
        self.assertFalse(lote.falhas)
        self.assertEqual(self.b["channels"][-1]["bitrate"], 96000)
        self.assertEqual(self.b["channels"][-1]["user_limit"], 6)
        self.assertFalse(any(m.item.canal == 2 for m in (await self.plano(B)).mudancas))
        self.b["features"] = ["COMMUNITY"]
        p = await self.plano()
        self.assertFalse((await self.aplicar(p)).falhas)
        palco = next(c for c in self.b["channels"] if c["type"] == 13)
        self.assertEqual((palco["bitrate"], palco["parent_id"]), (64000, p.mapa["50"]))
        self.assertEqual(sum(c["type"] == 15 for c in self.b["channels"]), 1)
        self.assertFalse((await self.plano()).mudancas)
        self.b["premium_tier"] = 3
        p = await self.plano()
        self.assertEqual([m.campos for m in p.mudancas], [("bitrate",)])
        self.assertFalse((await self.aplicar(p)).falhas)
        self.assertFalse((await self.plano(B)).mudancas)

    async def test_sons_excedentes_e_lotacao_antecipada(self):
        self.b["premium_tier"] = 0
        self.a["soundboard-sounds"] = [{"sound_id": str(i), "name": f"som_{i}"} for i in range(70, 110)]
        self.a["channels"].append({"id": "50", "name": "regras", "type": 0})
        p = await self.plano(A, B)
        self.assertEqual(sum(emojis.novo_som(p.mudancas[i]) for i in p.selecionadas()), 8)
        painel = Painel(self.servico, AUTOR, p, "push")
        self.assertIn("32** sem vaga", str(painel.to_components()))
        with self.assertRaisesRegex(Aviso, "excede"):
            await self.aplicar(p, set(range(len(p.mudancas))))
        self.assertFalse(self.http.escritas)
        original = self.http.request
        tentativas = []

        async def lotado(route, **kwargs):
            if route.method == "POST" and route.url.endswith("/soundboard-sounds"):
                tentativas.append(kwargs["json"])
                raise discord.HTTPException(SimpleNamespace(status=400, reason=""), {"code": 30045})
            return await original(route, **kwargs)

        self.http.request = lotado
        lote = await self.aplicar(p)
        self.assertEqual(len(tentativas), 1)
        self.assertEqual(len(lote.falhas), 8)
        self.assertEqual(len(self.b["channels"]), 2)
        self.assertIn("Sem vagas no painel de sons", str(visual.resultado(lote, p.destino).to_components()))
        self.http.request = original
        self.assertFalse((await self.aplicar(await self.plano())).falhas)
        self.assertEqual(len(self.b["soundboard-sounds"]), 8)
        self.assertFalse((await self.plano()).selecionadas())
        self.a["soundboard-sounds"][0]["name"] = "atualizado"
        self.assertFalse((await self.aplicar(await self.plano())).falhas)
        self.assertEqual(self.b["soundboard-sounds"][0]["name"], "atualizado")
        for nivel, libres in ((1, 16), (2, 28), (3, 40)):
            self.b["premium_tier"] = nivel
            self.assertEqual(emojis.vagas_sons((await self.plano()).destino), libres)

    async def test_erros_50024_e_50035_exibem_causa_sem_imprimir_dados(self):
        resposta = SimpleNamespace(status=400, reason="")
        erro = discord.HTTPException(
            resposta, {"code": 50035, "errors": {"bitrate": {"_errors": [{"message": "texto privado"}]}}}
        )
        self.assertIn("taxa de bits", motivo(erro))
        self.assertNotIn("privado", motivo(erro))
        self.assertIn("tipo de canal", motivo(discord.HTTPException(resposta, {"code": 50024})))

    def _forum(self, lado, ident="51", nome="Propostas", tags=()):
        lado.update(features=["COMMUNITY"])
        forum = {
            "id": ident,
            "name": nome,
            "type": 15,
            "available_tags": [
                {"name": nome_tag, "id": str(int(ident) * 100 + n), "moderated": False, "emoji_name": "⭐"}
                for n, nome_tag in enumerate(tags)
            ],
        }
        lado["channels"].append(forum)
        return forum

    def _topico(self, lado, ident="71", pai="51", nome="Eventos", arquivo=False, trancado=False, tags=()):
        topico = {
            "id": ident,
            "parent_id": pai,
            "type": 11,
            "name": nome,
            "applied_tags": list(tags),
            "thread_metadata": {
                "archived": arquivo,
                "locked": trancado,
                "auto_archive_duration": 4320,
                "archive_timestamp": f"2026-11-02T00:00:00.{int(ident):06d}+00:00",
            },
            "rate_limit_per_user": 8,
        }
        lado["threads"].append(topico)
        return topico

    async def test_forum_ativo_arquivado_etiquetas_e_push_inverso(self):
        self._forum(self.a, tags=["Ideia", "Concluído"])
        self.b["features"] = ["COMMUNITY"]
        self._topico(self.a, nome="@everyone Eventos", tags=["5100"])
        self._topico(self.a, "72", nome="Old", arquivo=True, trancado=True, tags=["5101"])
        self._topico(self.a, "73", nome="privado")["type"] = 12
        self._topico(self.a, "74", pai="11", nome="comum")
        p = await self.plano(A, B)
        self.assertEqual(len(p.topicos), 2)
        self.assertFalse(self.http.escritas)
        painel = Painel(self.servico, AUTOR, p, "push")
        painel._navegar("filtrar", "topicos")
        painel.montar()
        self.assertIn("Retirar tópicos", str(painel.to_components()))
        self.assertNotIn("privado", str(painel.to_components()))
        painel._navegar("sem_topicos", None)
        self.assertFalse(p.topicos & painel.selecao)
        painel._navegar("incluir_topicos", None)
        self.assertTrue(p.topicos <= painel.selecao)
        for i in p.topicos:
            self.assertIn("Fórum", str(visual.detalhes(p, p.mudancas[i], 0)[0][0].content))
        painel._navegar("revisar", None)
        painel.montar()
        self.assertIn("histórico fica na origem", str(painel.to_components()))
        lote = await self.aplicar(p, painel.selecao)
        self.assertFalse(lote.falhas or lote.aviso)
        self.assertEqual(len(self.b["threads"]), 2)
        self.assertEqual(len(self.b["channels"]), 2)
        forum = self.b["channels"][-1]
        posts = [
            (partes, corpo)
            for verbo, partes, corpo in self.http.escritas
            if verbo == "POST" and partes[-1] == "threads"
        ]
        self.assertEqual(len(posts), 2)
        self.assertNotEqual(forum["available_tags"][0]["id"], "5100")
        for partes, corpo in posts:
            self.assertEqual(partes[1], forum["id"])
            self.assertEqual(corpo["message"]["allowed_mentions"], {"parse": []})
            self.assertEqual(corpo["message"]["flags"], 4096)
            self.assertNotIn("@everyone", corpo["message"]["content"])
            tag = 1 if corpo["name"] == "Old" else 0
            self.assertEqual(corpo["applied_tags"], [forum["available_tags"][tag]["id"]])
        fechado = next(t for t in self.b["threads"] if t["name"] == "Old")
        self.assertTrue(fechado["thread_metadata"]["archived"] and fechado["thread_metadata"]["locked"])
        self.assertFalse((await self.plano()).mudancas)
        self.assertFalse((await self.plano(B)).mudancas)
        ativo = next(t for t in self.b["threads"] if t["name"] != "Old")
        ativo["name"] = "Título novo"
        self.assertFalse((await self.aplicar(await self.plano(B))).falhas)
        self.assertEqual(self.a["threads"][0]["name"], "Título novo")
        self.assertFalse((await self.plano()).mudancas)
        self.assertEqual(len(self.b["threads"]), 2)

    async def test_topicos_com_paginacao_duplicatas_e_forum_correto(self):
        for lado, pai1, pai2 in ((self.a, "51", "52"), (self.b, "61", "62")):
            self._forum(lado, pai1, "Ideias")
            self._forum(lado, pai2, "Suporte")
            self._topico(lado, pai1 + "1", pai1, "Avisos")
            self._topico(lado, pai2 + "1", pai2, "Avisos")
        for n in range(125):
            self._topico(self.a, str(n + 1000), "51", f"Histórico {n}", True)
        p = await self.plano(A, B)
        self.assertEqual(len(p.topicos), 125)
        self.assertEqual((p.mapa["511"], p.mapa["521"]), ("611", "621"))
        self.assertEqual([k for k, _ in self.http.paginas].count("51"), 2)
        self.assertEqual(len(p.topicos & p.selecionadas()), 125)
        self.assertFalse(self.http.escritas)
        self._topico(self.a, "71", "51", "Repetido")
        self._topico(self.b, "72", "62", "Repetido")
        self._topico(self.b, "73", "61", "Igual")
        p = await self.plano()
        self.assertIn(p.criacoes["71"], p.selecionadas())
        self.assertEqual(p.candidatos(p.origem.itens["71"]), ["73"])

    async def test_forum_incompleto_nao_apaga_nem_duplica(self):
        self._forum(self.a)
        self._forum(self.b, "61")
        self._topico(self.a)
        self._topico(self.b, "81", "61")
        await self.plano(A, B)
        self._topico(self.a, "72", nome="Depois")
        self.http.invisiveis.add("61")
        p = await self.plano()
        self.assertFalse(p.selecionadas())
        self.assertIn("histórico", p.mudancas[p.criacoes["72"]].bloqueio)
        self.http.invisiveis.clear()
        self.a["threads"].clear()
        p = await self.plano()
        self.assertFalse(any(m.acao == "excluir" for m in p.mudancas))
        self.assertFalse(self.http.escritas)

    async def test_forum_v5_existente_preserva_tags_locais(self):
        self._forum(self.a)
        self._forum(self.b, "61", tags=["Local"])
        p = await self.plano(A, B)
        # Simular o vínculo antigo que não guardava etiquetas nem tópicos.
        for gid, k in ((A, "51"), (B, "61")):
            p.vinculo.bases[gid][k].pop("available_tags")
        self.servico.banco.salvar(p.vinculo)
        self.a["channels"][-1]["available_tags"] = [{"id": "999", "name": "Novidade", "moderated": False}]
        self._topico(self.a, tags=["999"])
        p = await self.plano()
        self.assertFalse((await self.aplicar(p)).falhas)
        tags = self.b["channels"][-1]["available_tags"]
        self.assertEqual([t["name"] for t in tags], ["Local", "Novidade"])
        self.assertEqual(tags[0]["id"], "6100")
        self.assertEqual(self.b["threads"][0]["applied_tags"], [tags[1]["id"]])
        self.assertFalse((await self.plano()).mudancas)

    async def test_429_ao_arquivar_e_reinicio_nao_repetem_o_post(self):
        self._forum(self.a)
        self._forum(self.b, "61")
        self._topico(self.a, arquivo=True, trancado=True)
        original = self.http.request
        bloqueio = []

        async def limitar_arquivo(route, **kwargs):
            if route.method == "PATCH" and "archived" in kwargs["json"] and not bloqueio:
                bloqueio.append(True)
                raise discord.RateLimited(120)
            return await original(route, **kwargs)

        self.http.request = limitar_arquivo
        lote = await self.suspender_apos_limite(await self.plano(A, B))
        self.assertIn("topico", lote.esperas)
        self.assertEqual(len(self.b["threads"]), 1)
        self.reiniciar()
        await asyncio.wait_for(self.servico.recuperacao, 2)
        self.assertFalse(self.servico.banco.execucoes())
        self.assertEqual(len(self.b["threads"]), 1)
        self.assertTrue(self.b["threads"][0]["thread_metadata"]["archived"])
        self.assertFalse((await self.plano()).mudancas)

    async def test_sem_acesso_ao_historico_trava_apenas_forum_incompleto(self):
        self._forum(self.a)
        self._forum(self.b, "61")
        self._topico(self.a)
        self.a["channels"].append({"id": "52", "name": "Voz", "type": 2})
        original = self.http.request

        async def negar(route, **kwargs):
            if route.url.endswith("/61/threads/archived/public"):
                raise discord.Forbidden(SimpleNamespace(status=403, reason=""), {"code": 50013})
            return await original(route, **kwargs)

        self.http.request = negar
        p = await self.plano(A, B)
        self.assertEqual(p.destino.foruns_incompletos, {"61"})
        self.assertIn("histórico", p.mudancas[p.criacoes["71"]].bloqueio)
        self.assertIn("Leitura incompleta", str(Painel(self.servico, AUTOR, p, "link").to_components()))
        self.assertFalse((await self.aplicar(p)).falhas)
        self.assertFalse(self.b["threads"])
        self.assertEqual(self.b["channels"][-1]["name"], "Voz")

    async def test_topico_exige_revisao_quando_destino_tem_outros_acessos(self):
        self._forum(self.a)["permission_overwrites"] = [{"id": A, "type": 0, "allow": "0", "deny": "1024"}]
        self._forum(self.b, "61")
        self._topico(self.a)
        p = await self.plano(A, B)
        self.assertFalse(p.selecionadas())
        self.assertIn("acessos diferentes", p.mudancas[p.criacoes["71"]].aviso)
        acesso = next(i for i, m in enumerate(p.mudancas) if "permission_overwrites" in m.campos)
        self.assertFalse((await self.aplicar(p, {acesso})).falhas)
        p = await self.plano()
        self.assertIn(p.criacoes["71"], p.selecionadas())

    async def test_forum_com_assunto_que_menciona_o_proprio_topico(self):
        ident = "123456789012345678"
        self._forum(self.a)["topic"] = f"Veja <#{ident}>"
        self._topico(self.a, ident)
        self.b["features"] = ["COMMUNITY"]
        p = await self.plano(A, B)
        lote = await self.aplicar(p)
        self.assertFalse(lote.falhas or lote.aviso)
        self.assertEqual(self.b["channels"][-1]["topic"], f"Veja <#{self.b['threads'][0]['id']}>")
        self.assertFalse((await self.plano()).mudancas)

    async def test_cargo_fora_da_hierarquia_nao_aparece_como_sincronizado(self):
        self._cargo(self.a, 51, "Visitante", 1)
        self._cargo(self.a, 52, "Mod", 2)
        self._cargo(self.b, 61, "Visitante", 12)
        self._cargo(self.b, 62, "Mod", 2)
        p = await self.plano(A, B)
        self.assertFalse(p.selecionadas())
        self.assertTrue(any("Mova o cargo" in m.bloqueio for m in p.mudancas))
        self.b["roles"][1]["position"] = 13
        novo = await self.plano()
        self.assertIn(novo.ordem_cargos, novo.selecionadas())
        self.assertFalse((await self.aplicar(novo)).falhas)
        self.assertFalse((await self.plano()).mudancas)

    async def test_painel_v2_com_filtros_e_todas_as_filas(self):
        self.a["icon"] = self.b["icon"] = "ativo"
        self._forum(self.a)
        self._forum(self.b, "61")
        self.b["premium_tier"] = 0
        for n in range(6):
            self._cargo(self.a, 101 + n, f"cargo{n}", n + 1)
            self._cargo(self.b, 201 + n, f"cargo{n}", n + 1)
            self._topico(self.a, str(301 + n), nome=f"Evento {n}")
            self.a["soundboard-sounds"].append({"sound_id": str(401 + n), "name": f"Som {n}"})
            self.a["emojis"].append({"id": str(501 + n), "name": f"emoji{n}"})
        await self.plano(A, B)
        self.b["roles"][2]["position"] = 7
        self.a["channels"].pop(0)
        self.a["channels"].append({"id": "777", "type": 0, "name": "Novo"})
        p = await self.plano()
        painel = Painel(self.servico, AUTOR, p, "push")
        painel.selecao.discard(p.criacoes["777"])
        painel.selecao.update(i for i, m in enumerate(p.mudancas) if m.acao == "excluir")
        for filtro in ("todas", "topicos", "sons", "cargos", "emojis", "canais"):
            painel._navegar("filtrar", filtro)
            painel.montar()
            self.assertLessEqual(painel.total_children_count, 40)
            self.assertLessEqual(painel.content_length(), 4000)
            self.assertTrue(
                all(
                    len(linha.children) <= 5
                    for linha in painel.walk_children()
                    if isinstance(linha, discord.ui.ActionRow)
                )
            )
        self.assertFalse(self.http.escritas)

    async def test_arquivar_antes_de_criar_o_proximo_e_falha_parcial(self):
        self._forum(self.a)
        self._forum(self.b, "61")
        self._topico(self.a, "72", nome="Recente")
        self._topico(self.a, "71", nome="Antigo", arquivo=True)
        original = self.http.request

        async def ignorar_arquivo(route, **kwargs):
            if route.method == "PATCH" and "archived" in kwargs["json"]:
                retorno = await original(route, **kwargs)
                retorno["thread_metadata"]["archived"] = False
                self.b["threads"][0]["thread_metadata"]["archived"] = False
                return retorno
            return await original(route, **kwargs)

        self.http.request = ignorar_arquivo
        p = await self.plano(A, B)
        lote = await self.aplicar(p)
        self.assertEqual([v for v, _, _ in self.http.escritas], ["POST", "PATCH", "POST"])
        self.assertEqual(len(lote.falhas), 1)
        self.assertIn("trava pendente", str(visual.resultado(lote, p.destino).to_components()))
        self.assertEqual(len(self.b["threads"]), 2)
        p = await self.plano()
        self.assertEqual([(m.acao, m.campos) for m in p.mudancas], [("editar", ("archived",))])
        self.http.request = original
        self.assertFalse((await self.aplicar(p, {0})).falhas)
        self.assertTrue(self.b["threads"][0]["thread_metadata"]["archived"])
        self.assertFalse((await self.plano()).mudancas)

    async def test_vagas_de_cargos_esparsas_com_integracao_intermediaria(self):
        self._cargo(self.a, 101, "Novato", 1)
        self._cargo(self.a, 102, "Staff", 2)
        self._cargo(self.b, 201, "Novato", 8)
        self._cargo(self.b, 202, "Staff", 2)
        self._cargo(self.b, 203, "Integração", 5, True)
        lote = await self.aplicar(await self.plano(A, B))
        self.assertFalse(lote.falhas)
        self.assertEqual(
            self.http.escritas[-1][2], [{"id": "201", "position": 2}, {"id": "202", "position": 8}]
        )
        self.assertFalse((await self.plano()).mudancas)

    def _inverter_cargos(self, total=8, *, empate=False):
        self.b["roles"][1]["position"] = 2 if empate else total + 1
        for i in range(1, total + 1):
            self._cargo(self.a, 1000 + i, f"cargo_{i}", i)
            self._cargo(self.b, 2000 + i, f"cargo_{i}", 1 if empate else total + 1 - i)

    def _simular_hierarquia(self, recusar=None):
        """Simula o limite numérico e recalcula a hierarquia após mover um só cargo."""
        original = self.http.request
        envios = []

        async def enviar(route, **kwargs):
            if route.method != "PATCH" or not route.url.endswith("/roles"):
                return await original(route, **kwargs)
            dados = kwargs["json"]
            cargos = self.b["roles"]
            topo = cargos[1]["position"]
            ordem = sorted(cargos[2:], key=lambda r: (r["position"], -int(r["id"])))
            por_id = {r["id"]: r for r in ordem}
            self.assertEqual(len(dados), len({r["id"] for r in dados}))
            for d in dados:
                self.assertIn(d["id"], por_id)
                self.assertFalse(por_id[d["id"]].get("managed"))
                self.assertGreater(d["position"], 0)
                self.assertLess(d["position"], topo)
            envios.append(copy.deepcopy(dados))
            if recusar:
                recusar(dados, len(envios))
            if len(dados) == 1:
                alterado = por_id[dados[0]["id"]]
                ordem.remove(alterado)
                ordem.insert(dados[0]["position"] - 1, alterado)
                for i, cargo in enumerate(ordem, 1):
                    cargo["position"] = i
                cargos[1]["position"] = len(ordem) + 1
                return copy.deepcopy(cargos)
            return await original(route, **kwargs)

        self.http.request = enviar
        return envios

    @staticmethod
    def _negar_cargo(status=400):
        erro = discord.Forbidden if status == 403 else discord.HTTPException
        raise erro(SimpleNamespace(status=status, reason=""), {"code": 50013})

    async def test_topo_2_e_115_cargos_empatados_sem_ultrapassar_bot(self):
        self._inverter_cargos(115, empate=True)
        envios = self._simular_hierarquia()
        p = await self.plano(A, B)
        lote = await self.aplicar(p)
        self.assertFalse(lote.falhas or lote.aviso)
        self.assertEqual(envios[0], [{"id": "2001", "position": 1}])
        self.assertEqual(len(envios), 2)
        self.assertEqual(lote.ordem_cargos.certos, 115)
        self.assertIn("115/115", str(visual.resultado(lote).to_components()))
        self.assertFalse((await self.plano()).mudancas)
        self.assertFalse((await self.plano(B)).mudancas)

    async def test_50013_reduz_pedido_confere_e_preserva_ids_locais(self):
        self._inverter_cargos(12)
        self.b["roles"][1]["position"] = 15
        for r in self.b["roles"][2:]:
            if r["position"] >= 6:
                r["position"] += 2
        self._cargo(self.b, 301, "Local", 6)
        self._cargo(self.b, 302, "Integração", 7, True)

        def limitar(dados, n):
            if len(dados) > 4:
                self._negar_cargo(400 if n == 1 else 403)

        envios = self._simular_hierarquia(limitar)
        lote = await self.aplicar(await self.plano(A, B))
        self.assertFalse(lote.falhas or lote.aviso)
        self.assertEqual(lote.ordem_cargos.certos, 13)
        self.assertEqual(lote.ordem_cargos.recusas, 2)
        self.assertEqual([len(d) for d in envios[:2]], [13, 6])
        self.assertFalse(any(d["id"] == "302" for ds in envios for d in ds))
        self.assertEqual([r["position"] for r in self.b["roles"][-2:]], [1, 7])
        self.assertIsNone((await self.plano()).ordem_cargos)

    async def test_50013_recusa_individual_tem_nome_so_no_privado_e_poupa_demais(self):
        self._inverter_cargos()

        def barrar(dados, n):
            if any(d["id"] == "2001" for d in dados):
                self._negar_cargo()

        envios = self._simular_hierarquia(barrar)
        p = await self.plano(A, B)
        lote = await self.aplicar(p)
        self.assertEqual(len(lote.falhas), 1)
        self.assertFalse(lote.feitos)
        self.assertIn("50013", lote.falhas[0][1])
        self.assertEqual(lote.ordem_cargos.isolados, ["2001"])
        self.assertNotIn("cargo_1", str(visual.resultado(lote).to_components()))
        self.assertIn("cargo_1", str(visual.resultado(lote, p.destino).to_components()))
        self.assertLess(len(envios), 10)
        self.assertEqual([r["position"] for r in self.b["roles"][2:]], [8, 1, 2, 3, 4, 5, 6, 7])
        self.assertIsNotNone((await self.plano()).ordem_cargos)

    async def test_50013_revogacao_entre_pedidos_interrompe_sem_segundo_patch(self):
        self._inverter_cargos()

        def revogar(dados, n):
            self.b["roles"][1]["permissions"] = "0"
            self._negar_cargo(403)

        envios = self._simular_hierarquia(revogar)
        lote = await self.aplicar(await self.plano(A, B))
        self.assertEqual(len(envios), 1)
        self.assertIn("Gerenciar cargos", lote.falhas[0][1])
        self.assertFalse(lote.feitos)

    async def test_50013_constante_nao_faz_tempestade_de_erros(self):
        self._inverter_cargos(115)
        envios = self._simular_hierarquia(lambda ds, n: self._negar_cargo())
        lote = await self.aplicar(await self.plano(A, B))
        self.assertLessEqual(len(envios), 5)
        self.assertEqual(len(envios), len({json.dumps(d) for d in envios}))
        self.assertEqual(len(lote.falhas), 1)
        self.assertFalse(lote.feitos)
        self.assertEqual(self.b["roles"][-1]["position"], 1)

    async def test_429_apos_parte_dos_cargos_reinicia_sem_repetir_blocos(self):
        self._inverter_cargos(14)

        def limitar(dados, n):
            if n == 1:
                self._negar_cargo()
            if n == 3:
                raise discord.RateLimited(3100)

        envios = self._simular_hierarquia(limitar)
        p = await self.plano(A, B)
        lote = await self.suspender_apos_limite(p)
        self.assertGreater(lote.ordem_cargos.certos, 0)
        self.assertLess(lote.ordem_cargos.certos, 14)
        self.reiniciar()
        await asyncio.wait_for(self.servico.recuperacao, 3)
        self.assertFalse(self.servico.banco.execucoes())
        self.assertEqual(envios[2], envios[3])
        self.assertEqual(envios.count(envios[1]), 1)
        self.assertFalse((await self.plano()).mudancas)

    async def test_somente_ordem_exclui_criacoes_canais_cores_e_exclusoes(self):
        self._inverter_cargos(15)
        self.a["roles"][-1]["color"] = 42
        self.a["channels"].append({"id": "777", "type": 0, "name": "outro"})
        self._cargo(self.a, 500, "Novo", 16)
        self.a["emojis"].append({"id": "313", "name": "Mais"})
        p = await self.plano(A, B)
        painel = Painel(self.servico, AUTOR, p, "push")
        self.assertIn("Só ordenar cargos", str(painel.to_components()))
        anterior = set(painel.selecao)
        painel._navegar("so_ordem", None)
        painel.montar()
        self.assertEqual(painel.selecao, {p.ordem_cargos})
        self.assertTrue(painel.confirmando)
        self.assertIn("Aplicar ordem", str(painel.to_components()))
        self.assertNotIn("Novo", str(painel.to_components()))
        painel._navegar("avancar", None)
        painel.montar()
        self.assertLessEqual(painel.total_children_count, 40)
        painel._navegar("voltar", None)
        self.assertEqual(painel.selecao, anterior)
        self.assertFalse(self.http.escritas)
        painel._navegar("so_ordem", None)
        lote = await self.aplicar(p, painel.selecao)
        self.assertFalse(lote.falhas)
        self.assertEqual([(m, r[-1]) for m, r, _ in self.http.escritas], [("PATCH", "roles")])
        self.assertEqual(lote.ordem_cargos.certos, 15)
        self.assertNotIn(
            "Só ordenar cargos", str(Painel(self.servico, AUTOR, await self.plano(), "push").to_components())
        )

    async def test_ordem_canais_distinta_de_cargos_recusados(self):
        self._inverter_cargos(5)
        self._simular_hierarquia(lambda dados, n: self._negar_cargo())
        self.a["channels"].append({"id": "33", "type": 0, "name": "chat", "position": 2})
        self.b["channels"].append({"id": "44", "type": 0, "name": "chat", "position": 0})
        self.b["channels"][0]["position"] = 1
        p = await self.plano(A, B)
        lote = await self.aplicar(p)
        texto = str(visual.resultado(lote, p.destino).to_components())
        self.assertIn("Ordem dos canais e categorias", texto)
        self.assertIn("Ordem dos cargos pendente", texto)
        self.assertNotIn("Ordem dos cargos conferida", texto)

    async def test_troca_dupla_negada_tenta_um_movimento_abaixo_do_topo(self):
        self._inverter_cargos(2)

        def limitar(dados, n):
            if len(dados) > 1:
                self._negar_cargo(403)

        envios = self._simular_hierarquia(limitar)
        lote = await self.aplicar(await self.plano(A, B))
        self.assertFalse(lote.falhas or lote.aviso)
        self.assertEqual([len(d) for d in envios], [2, 1])
        self.assertEqual(envios[-1], [{"id": "2001", "position": 1}])
        self.assertFalse((await self.plano()).mudancas)

    async def test_aplica_so_a_segunda_troca_apos_confirmacao_parcial(self):
        self._inverter_cargos(4)
        original = self.http.request
        lotes = []

        async def aplicar_so_extremos(route, **kwargs):
            if route.method == "PATCH" and route.url.endswith("/roles"):
                dados = kwargs["json"]
                lotes.append(copy.deepcopy(dados))
                if len(lotes) == 1:
                    kwargs["json"] = [dados[0], dados[-1]]
            return await original(route, **kwargs)

        self.http.request = aplicar_so_extremos
        lote = await self.aplicar(await self.plano(A, B))
        self.assertFalse(lote.falhas)
        self.assertEqual([len(d) for d in lotes], [4, 2])
        self.assertEqual({d["id"] for d in lotes[1]}, {"2002", "2003"})
        self.assertEqual(lote.ordem_cargos.certos, 4)

    async def test_mudanca_externa_de_ordem_interrompe_retentativa(self):
        self._inverter_cargos(6)

        def alterar(dados, n):
            self.b["roles"][2]["position"], self.b["roles"][3]["position"] = 5, 6
            self._negar_cargo()

        envios = self._simular_hierarquia(alterar)
        lote = await self.aplicar(await self.plano(A, B))
        self.assertEqual(len(envios), 1)
        self.assertFalse(lote.feitos)
        self.assertIn("hierarquia mudou", lote.falhas[0][1])

    async def test_retry_de_cargos_exige_administrador_tambem_na_origem(self):
        self._inverter_cargos(8)

        def revogar(dados, n):
            self.a["owner_id"] = "888"
            self._negar_cargo(403)

        envios = self._simular_hierarquia(revogar)
        lote = await self.aplicar(await self.plano(A, B))
        self.assertEqual(len(envios), 1)
        self.assertFalse(lote.feitos)
        self.assertIn("Administrador", lote.falhas[0][1])

    def _empatar_com_bot(self, total=4, topo=1):
        self.a["roles"][1]["position"] = total + 2
        self.b["roles"][1]["position"] = topo
        for n in range(1, total + 1):
            self._cargo(self.a, 1000 + n, f"cor{n}", n)
            self._cargo(self.b, int(B) + 1000 + n * 10, f"cor{n}", 1)

    def _simular_desempate(self, interceptar=None):
        """Usa o comparador do discord.py e simula a renumeração após o PATCH."""
        original = self.http.request
        envios = []
        destino = SimpleNamespace(id=int(B))

        async def enviar(route, **kwargs):
            if route.method != "PATCH" or not route.url.endswith("/roles"):
                return await original(route, **kwargs)
            self.assertTrue(route.url.endswith(f"/guilds/{B}/roles"))
            cargos = self.b["roles"]
            por_id = {r["id"]: r for r in cargos}
            # @everyone fica na base mesmo que outro cargo também tenha posição zero.
            ordem = [B] + sorted(
                (k for k in por_id if k != B),
                key=lambda k: discord.Role(guild=destino, state=None, data=por_id[k]),
            )
            topo = ordem.index(cargos[1]["id"])
            dados = kwargs["json"]
            envios.append(copy.deepcopy(dados))
            self.assertEqual(len(dados), len({d["id"] for d in dados}))
            self.assertEqual(len(dados), len({d["position"] for d in dados}))
            for d in dados:
                self.assertIn(d["id"], ordem[1:topo])
                self.assertFalse(por_id[d["id"]].get("managed"))
                self.assertIn(d["position"], range(1, topo))
            if interceptar and interceptar(dados, len(envios)):
                return copy.deepcopy(cargos)
            nova = ordem.copy()
            if len(dados) == 1:
                d = dados[0]
                nova.remove(d["id"])
                nova.insert(d["position"], d["id"])
            else:
                for d in dados:
                    nova[d["position"]] = d["id"]
                self.assertCountEqual(nova, ordem)
            self.assertEqual(nova[topo:], ordem[topo:])
            for i, chave in enumerate(nova):
                por_id[chave]["position"] = i
            return copy.deepcopy(cargos)

        self.http.request = enviar
        return envios

    async def test_bot_no_topo_e_115_cargos_na_mesma_posicao(self):
        self._empatar_com_bot(115)
        envios = self._simular_desempate()
        p = await self.plano(A, B)
        painel = Painel(self.servico, AUTOR, p, "push")
        painel._navegar("so_ordem", None)
        painel.montar()
        self.assertIn("115 com posição repetida", str(painel.to_components()))
        self.assertLessEqual(painel.total_children_count, 40)
        self.assertFalse(envios)
        with self.assertLogs("cogs.terminal_fun.sincronizacao.aplicacao", level="INFO") as logs:
            lote = await self.aplicar(p, painel.selecao)
        self.assertIn("topo_bruto=1 abaixo=115 empatados=115", " ".join(logs.output))
        self.assertFalse(lote.falhas or lote.aviso)
        self.assertEqual(lote.ordem_cargos.certos, 115)
        self.assertEqual(envios[0], [{"id": str(int(B) + 1010), "position": 1}])
        self.assertEqual(len(envios), 2)
        self.assertEqual([r["position"] for r in self.b["roles"][2:]], list(range(1, 116)))
        self.assertFalse((await self.plano()).mudancas)
        self.assertFalse((await self.plano(B)).mudancas)

    async def test_empate_quando_a_primeira_vaga_ja_esta_certa(self):
        self._empatar_com_bot(6, topo=2)
        self.b["roles"][2]["id"] = str(int(B) + 2000)
        envios = self._simular_desempate()
        lote = await self.aplicar(await self.plano(A, B))
        self.assertFalse(lote.falhas or lote.aviso)
        self.assertEqual(envios[0], [{"id": str(int(B) + 1020), "position": 2}])
        self.assertFalse((await self.plano()).mudancas)

    async def test_cargos_na_posicao_zero_nao_incluem_everyone_nem_superior(self):
        self._empatar_com_bot()
        self._cargo(self.a, 1100, "Protegido", 5)
        self._cargo(self.b, 1200, "Protegido", 0)
        for cargo in self.b["roles"]:
            cargo["position"] = 0
        envios = self._simular_desempate()
        p = await self.plano(A, B)
        self.assertEqual(p.cargos_protegidos, ["1100"])
        lote = await self.aplicar(p, {p.ordem_cargos})
        self.assertFalse(lote.falhas or lote.aviso)
        self.assertEqual(lote.ordem_cargos.certos, 4)
        self.assertFalse(any(d["id"] in {B, str(int(B) + 1), "1200"} for ds in envios for d in ds))
        self.assertEqual(self.b["roles"][0]["position"], 0)
        self.assertEqual(self.b["roles"][-1]["position"], 6)

    async def test_desempate_desce_local_e_preserva_integracao_e_cargo_acima_por_id(self):
        self._empatar_com_bot(2)
        local = self._cargo(self.b, int(B) + 1016, "Local", 1)
        integracao = self._cargo(self.b, int(B) + 1014, "Integração", 1, True)
        self._cargo(self.a, 1100, "Protegido", 3)
        protegido = self._cargo(self.b, 1200, "Protegido", 1)
        envios = self._simular_desempate()
        p = await self.plano(A, B)
        self.assertEqual(p.cargos_protegidos, ["1100"])
        lote = await self.aplicar(p, {p.ordem_cargos})
        self.assertFalse(lote.falhas or lote.aviso)
        self.assertEqual(len(envios), 2)
        self.assertEqual(envios[0], [{"id": local["id"], "position": 1}])
        self.assertEqual({d["id"] for d in envios[1]}, {str(int(B) + 1010), str(int(B) + 1020)})
        self.assertEqual(
            [r["position"] for r in (local, integracao, self.b["roles"][1], protegido)], [1, 3, 5, 6]
        )
        self.assertIsNone((await self.plano()).ordem_cargos)

    async def test_desempate_aceito_sem_efeito_tenta_troca_e_confere(self):
        self._empatar_com_bot()
        envios = self._simular_desempate(lambda dados, n: n == 1)
        lote = await self.aplicar(await self.plano(A, B))
        self.assertFalse(lote.falhas or lote.aviso)
        self.assertEqual([len(d) for d in envios], [1, 2, 2])
        self.assertFalse((await self.plano()).mudancas)

    async def test_desempate_sem_efeito_nao_confirma_nem_repete(self):
        self._empatar_com_bot()
        envios = self._simular_desempate(lambda dados, n: True)
        p = await self.plano(A, B)
        lote = await self.aplicar(p)
        self.assertEqual([len(d) for d in envios], [1, 2])
        self.assertFalse(lote.feitos)
        self.assertIn("manteve as posições", lote.falhas[0][1])
        self.assertIn("Só ordenar cargos", str(visual.resultado(lote, p.destino).to_components()))
        self.assertIsNotNone((await self.plano()).ordem_cargos)

    async def test_desempate_so_renumera_antes_de_aplicar_a_ordem(self):
        self._empatar_com_bot(6)

        def renumerar(dados, n):
            if n == 1:
                for i, cargo in enumerate(reversed(self.b["roles"][1:]), 1):
                    cargo["position"] = i
                return True

        envios = self._simular_desempate(renumerar)
        lote = await self.aplicar(await self.plano(A, B))
        self.assertFalse(lote.falhas or lote.aviso)
        self.assertEqual([len(d) for d in envios], [1, 6])
        self.assertFalse((await self.plano()).mudancas)

    async def test_nao_confia_no_patch_se_o_get_mantem_os_empates(self):
        self._empatar_com_bot(5)
        original = self.http.request
        pedidos = []

        async def simular(route, **kwargs):
            if route.method == "PATCH" and route.url.endswith("/roles"):
                pedidos.append(kwargs["json"])
                resposta = copy.deepcopy(self.b["roles"])
                resposta[1]["position"] = 6
                for i, cargo in enumerate(resposta[2:], 1):
                    cargo["position"] = i
                return resposta
            return await original(route, **kwargs)

        self.http.request = simular
        lote = await self.aplicar(await self.plano(A, B))
        self.assertEqual(len(pedidos), 2)
        self.assertFalse(lote.feitos)
        self.assertIn("manteve as posições", lote.falhas[0][1])
        self.assertIsNotNone((await self.plano()).ordem_cargos)

    async def test_50013_com_empate_real_nao_insiste_nem_manda_subir_o_bot(self):
        self._empatar_com_bot()
        envios = self._simular_desempate(lambda dados, n: self._negar_cargo(403))
        p = await self.plano(A, B)
        lote = await self.aplicar(p)
        self.assertEqual(len(envios), 1)
        self.assertFalse(lote.feitos)
        self.assertIn("50013", lote.falhas[0][1])
        self.assertNotIn("reposicione", lote.falhas[0][1].lower())
        self.assertFalse(lote.ordem_cargos.isolados)

    async def test_429_apos_desempate_retomada_com_cargo_local_renumerado(self):
        self._empatar_com_bot(6)
        local = self._cargo(self.b, int(B) + 1035, "Local", 1)

        def limitar(dados, n):
            if n == 2:
                raise discord.RateLimited(60)

        envios = self._simular_desempate(limitar)
        p = await self.plano(A, B)
        lote = await self.suspender_apos_limite(p, selecao={p.ordem_cargos})
        self.assertEqual(local["position"], 1)
        self.assertEqual(lote.ordem_cargos.passos, 1)
        self.reiniciar()
        await asyncio.wait_for(self.servico.recuperacao, 3)
        self.assertEqual(envios[1], envios[2])
        self.assertEqual(envios.count(envios[0]), 1)
        self.assertEqual(local["position"], 1)
        self.assertIsNone((await self.plano()).ordem_cargos)

    async def test_429_apos_descida_ignorada_preserva_a_tentativa_de_troca(self):
        self._empatar_com_bot(6)

        def limitar(dados, n):
            if n == 2:
                raise discord.RateLimited(60)
            return n == 1

        envios = self._simular_desempate(limitar)
        lote = await self.suspender_apos_limite(await self.plano(A, B))
        self.assertTrue(lote.ordem_cargos.tentar_troca)
        self.reiniciar()
        await asyncio.wait_for(self.servico.recuperacao, 3)
        self.assertEqual([len(d) for d in envios], [1, 2, 2, 4])
        self.assertEqual(envios[1], envios[2])
        self.assertFalse((await self.plano()).mudancas)

    async def test_ordem_usa_rota_de_cargos_mesmo_se_posicao_no_servidor_desatualizada(self):
        self._inverter_cargos(6)
        original = self.http.request

        async def posicoes_antigas(route, **kwargs):
            resposta = await original(route, **kwargs)
            if route.method == "GET" and route.url.endswith("/guilds/" + B):
                for i, cargo in enumerate(resposta["roles"][2:], 1):
                    cargo["position"] = i
            return resposta

        self.http.request = posicoes_antigas
        p = await self.plano(A, B)
        self.assertIsNotNone(p.ordem_cargos)
        self.assertFalse((await self.aplicar(p)).falhas)
        self.assertFalse((await self.plano()).mudancas)
