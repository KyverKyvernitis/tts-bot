"""Exercita os payloads reais do discord.py com o transporte substituído."""

from __future__ import annotations

import asyncio
import copy
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
from discord.http import HTTPClient

from cogs.terminal_cmd import TerminalCommandCog
from cogs.terminal_fun.sincronizacao import Sincronizacao, visual
from cogs.terminal_fun.sincronizacao.estado import Aviso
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

    async def get_from_cdn(self, url):
        if "soundboard-sounds" in url:
            return b"OggS-audio"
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
                for canal in guild["channels"]:
                    if canal["id"] == chave:
                        if route.method == "DELETE":
                            guild["channels"].remove(canal)
                        elif route.method == "PATCH":
                            canal.update(kwargs["json"])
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
            novo = {identificador: str(self.proximo), "position": 1, **kwargs["json"]}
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
            http=self.http, user=SimpleNamespace(id=BOT), get_guild=lambda gid: self.http.guilds.get(str(gid))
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
            user=SimpleNamespace(id=BOT), guild_id=int(A), response=resposta, edit_original_response=AsyncMock()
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
