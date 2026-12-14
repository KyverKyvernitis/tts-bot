"""v10. Simulações locais da API do Discord, sem acesso a servidores reais."""

from __future__ import annotations

import asyncio
import copy
import json
import sqlite3
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
import test_cmd_sincronizacao as base

from cogs.terminal_cmd import TerminalCommandCog
from cogs.terminal_fun.sincronizacao import Sincronizacao
from cogs.terminal_fun.sincronizacao.estado import Aviso
from cogs.terminal_fun.sincronizacao.painel import Botao, Painel
from cogs.terminal_fun.sincronizacao.painel_perms import (
    AbrirPermissoes,
    PainelPermissoes,
)
from cogs.terminal_fun.sincronizacao.permissoes import Trabalho

A, B, AUTOR = base.A, base.B, base.AUTOR


def regra(chave, *, usuario=False, permitir=0, negar=0):
    return {"id": str(chave), "type": int(usuario), "allow": str(permitir), "deny": str(negar)}


def canal(chave, nome, tipo=0, pai=None, regras=()):
    return {
        "id": str(chave),
        "name": nome,
        "type": tipo,
        "parent_id": str(pai) if pai else None,
        "permission_overwrites": copy.deepcopy(list(regras)),
    }


def toque():
    return SimpleNamespace(
        user=SimpleNamespace(id=AUTOR),
        guild_id=int(A),
        response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
        edit_original_response=AsyncMock(),
    )


class PermissoesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        c = self.c = base.SincronizacaoTests()
        c.addCleanup = self.addCleanup
        c.setUp()
        self.a, self.b, self.bot, self.srv, self.http = c.a, c.b, c.bot, c.servico, c.http
        self.perms = self.srv.perms
        self.db = self.srv.banco
        for lado in (self.a, self.b):
            lado["features"] = ["COMMUNITY"]
        self.c._cargo(self.a, 31, "Leitor", 1)["permissions"] = "3072"
        self.c._cargo(self.a, 32, "Equipe", 2)["permissions"] = "8192"
        self.c._cargo(self.a, 33, "Integração", 3, True)["permissions"] = "2048"
        self.c._cargo(self.a, 34, "Acima", 13)["permissions"] = "16"
        regras = [regra(A, negar=1024), regra(32, permitir=1024)]
        self.a["channels"] = [
            canal(11, "geral"),
            canal(12, "Equipe", 4, regras=regras),
            canal(13, "logs", pai=12, regras=regras),
            canal(14, "individual", 2, 12, [regra(992, usuario=True, permitir=1024), regra(33, negar=1024)]),
            canal(15, "anúncios", 5, 12),
            canal(16, "palco", 13, regras=[regra(A, negar=1024)]),
            canal(17, "fórum", 15, regras=[regra(A, negar=1024)]),
        ]
        self.outra = copy.deepcopy(self.b)
        self.inicial = copy.deepcopy(self.a)
        self.original = self.http.request

    async def asyncSetUp(self):
        self.vinculo = (await self.c.plano(A, B)).vinculo
        self.assertFalse(self.http.escritas)

    async def plano(self, backup=None):
        return await self.perms.previa(await self.perms.abrir(A, AUTOR), backup)

    def conferir_restauracao(self):
        esperado, obtido = copy.deepcopy(self.inicial), copy.deepcopy(self.a)
        for anterior, atual in zip(esperado["channels"], obtido["channels"]):
            self.assertCountEqual(anterior.pop("permission_overwrites"), atual.pop("permission_overwrites"))
        self.assertEqual(esperado, obtido)

    async def executar(self, plano, **kw):
        t = await asyncio.wait_for(self.perms.aplicar(plano, AUTOR, **kw), 4)
        self.assertFalse(t.aviso or t.cancelado or t.suspenso, t.aviso)
        self.assertEqual(t.passo, len(t.ordem))
        return t

    async def test_ciclo_completo_backup_antecede_primeira_escrita_e_restaura_conteudo(self):
        p = await self.plano()
        self.assertFalse(self.http.escritas or self.db.backups(self.vinculo.codigo, A))
        self.assertEqual(p.contagem, {"cargo": 3, "categoria": 1, "canal": 4})

        async def verificar(route, **kw):
            if route.method != "GET":
                lote = self.db.backups(self.vinculo.codigo, A)[0][0]
                self.assertTrue(self.db.execucoes(self.vinculo.codigo))
                self.assertEqual(self.db.backup(self.vinculo.codigo, A, lote), p.leitura.dados)
            return await self.original(route, **kw)

        self.http.request = verificar
        t = await self.executar(p)
        self.http.request = self.original
        self.assertEqual(self.http.escritas[0][1][-1], A)
        self.assertEqual([x["permissions"] for x in self.a["roles"]], ["0", "8", "0", "0", "2048", "16"])
        self.assertTrue(all(not x["permission_overwrites"] for x in self.a["channels"]))
        self.assertTrue(
            all(
                m == "PATCH" and set(val) in ({"permissions"}, {"permission_overwrites"})
                for m, _, val in self.http.escritas
            )
        )
        self.assertFalse(self.db.execucoes())
        self.assertEqual(self.b, self.outra)
        self.assertEqual((await self.plano()).ordem, [])
        self.http.escritas.clear()
        restaurar = await self.plano(t.lote)
        volta = await self.executar(restaurar)
        self.assertEqual(self.http.escritas[-1][1][-1], A)
        self.conferir_restauracao()
        self.assertEqual(self.db.carregar(A).pares, self.vinculo.pares)
        self.assertEqual(self.b, self.outra)
        self.assertEqual(len(self.db.backups(self.vinculo.codigo, A)), 2)
        self.assertEqual(self.db.backup(self.vinculo.codigo, A, volta.lote), restaurar.leitura.dados)
        with self.assertRaises(Aviso):
            await self.perms.previa(await self.perms.abrir(B, AUTOR), t.lote)

    async def test_sincronia_automatica_da_categoria_inclui_filho_que_era_vazio(self):
        async def propagar(route, **kw):
            if route.method == "PATCH" and route.url.endswith("/channels/12"):
                antiga = self.a["channels"][1]["permission_overwrites"]
                for ch in self.a["channels"]:
                    if ch["parent_id"] == "12" and ch["permission_overwrites"] == antiga:
                        ch["permission_overwrites"] = copy.deepcopy(kw["json"]["permission_overwrites"])
            return await self.original(route, **kw)

        self.http.request = propagar
        t = await self.executar(await self.plano())
        await self.executar(await self.plano(t.lote))
        self.conferir_restauracao()
        self.assertFalse(any(rota == ["channels", "13"] for _, rota, _ in self.http.escritas))
        self.assertIn(("PATCH", ["channels", "15"], {"permission_overwrites": []}), self.http.escritas)

    async def test_administrador_nao_dono_mantem_um_cargo_ja_atribuido(self):
        self.a.update(owner_id="90", cargos_autor=["31", "32"])
        self.a["roles"][2]["permissions"] = "8"
        self.a["roles"][3]["permissions"] = "8"
        p = await self.plano()
        self.assertEqual(p.leitura.recuperacao, "32")
        self.assertNotIn("32", p.ordem)
        t = await self.executar(p)
        self.assertEqual(self.a["roles"][2]["permissions"], "0")
        self.assertEqual(self.a["roles"][3]["permissions"], "8")
        await self.executar(await self.plano(t.lote))
        self.assertEqual(self.a["roles"][2]["permissions"], "8")

    async def test_sem_administrador_ou_sem_acesso_do_bot(self):
        self.b["owner_id"] = "0"
        with self.assertRaises(Aviso):
            await self.plano()
        self.b["owner_id"] = str(AUTOR)
        self.a["owner_id"] = "1"
        self.a["roles"][0]["permissions"] = "8"
        with self.assertRaises(Aviso):
            await self.plano()
        self.a["owner_id"] = str(AUTOR)
        self.a["roles"][1]["permissions"] = "0"
        with self.assertRaises(Aviso):
            await self.plano()
        self.assertFalse(self.http.escritas or self.db.execucoes())

    async def test_conferencia_na_confirmacao_e_concorrencia(self):
        p = await self.plano()
        with self.assertRaises(Aviso):
            await self.perms.aplicar(p, 9)
        self.a["channels"][1]["permission_overwrites"].clear()
        with self.assertRaises(Aviso):
            await self.perms.aplicar(p, AUTOR)
        self.a["channels"] = copy.deepcopy(self.inicial["channels"])
        self.b["owner_id"] = "1"
        with self.assertRaises(Aviso):
            await self.perms.aplicar(p, AUTOR)
        self.b["owner_id"] = str(AUTOR)
        async with self.srv._reservar(p.leitura):
            with self.assertRaises(Aviso):
                await self.perms.aplicar(p, AUTOR)
        self.assertFalse(self.db.backups(self.vinculo.codigo, A) or self.http.escritas)

    async def test_backup_gravacao_falha_nao_envia(self):
        p = await self.plano()
        with (
            patch.object(self.db, "salvar", side_effect=sqlite3.OperationalError("ocupado")),
            self.assertRaises(sqlite3.OperationalError),
        ):
            await self.perms.aplicar(p, AUTOR)
        self.assertFalse(self.http.escritas or self.db.execucoes() or self.perms.ativos)

    async def test_recusa_de_cargo_interrompe_antes_de_tirar_restricoes(self):
        async def recusar(route, **kw):
            if route.method == "PATCH" and route.url.endswith("/roles/31"):
                raise discord.Forbidden(SimpleNamespace(status=403, reason=""), {"code": 50013})
            return await self.original(route, **kw)

        self.http.request = recusar
        t = await self.perms.aplicar(await self.plano(), AUTOR)
        self.assertTrue(t.aviso)
        self.assertEqual(t.passo, 1)
        self.assertEqual(self.a["channels"], self.inicial["channels"])
        self.http.request = self.original
        await self.executar(await self.plano(t.lote))
        self.conferir_restauracao()

    async def test_timeout_depois_da_escrita_nao_repete(self):
        async def timeout(route, **kw):
            r = await self.original(route, **kw)
            if route.method == "PATCH" and route.url.endswith("/roles/31"):
                raise TimeoutError
            return r

        self.http.request = timeout
        await self.executar(await self.plano())
        self.assertEqual(sum(rota[-1] == "31" for _, rota, _ in self.http.escritas), 1)

    async def test_cancelar_preserva_backup_e_nao_derruba_canais(self):
        async def cancelar(op):
            if op.t.passo == 1:
                await op.cancelar()

        t = await self.perms.aplicar(await self.plano(), AUTOR, progresso=cancelar)
        self.assertTrue(t.cancelado)
        self.assertEqual(len(self.http.escritas), 1)
        self.assertFalse(self.db.execucoes())
        await self.executar(await self.plano(t.lote))
        self.conferir_restauracao()

    async def suspender(self):
        async def ultimo(route, **kw):
            if route.method == "PATCH" and route.url.endswith("/roles/31"):
                raise discord.RateLimited(200)
            return await self.original(route, **kw)

        async def parar(op):
            if op.t.esperas:
                op.suspender()

        self.http.request = ultimo
        t = await asyncio.wait_for(self.perms.aplicar(await self.plano(), AUTOR, progresso=parar), 3)
        self.http.request = self.original
        self.assertTrue(t.suspenso)
        self.assertEqual(t.passo, 1)
        self.assertEqual(set(t.esperas), {"perms"})
        self.assertTrue(self.db.limites(A))
        self.assertFalse(self.db.limites(B))
        return t

    async def retomar(self):
        codigo, dados, cancelado = self.db.execucoes()[0]
        t = Trabalho.ler(dados, cancelado)
        t.esperas = {"perms": time.time() - 1}
        self.db.salvar(self.db.carregar(A), execucao=t)
        novo = Sincronizacao(self.bot, self.db.caminho)
        self.bot.wait_until_ready = AsyncMock()
        novo.iniciar()
        await asyncio.wait_for(novo.recuperacao, 3)
        self.assertFalse(self.db.execucoes(codigo))

    async def test_reiniciar_apos_429(self):
        await self.suspender()
        await self.retomar()
        self.assertEqual(sum(rota[-1] == A for _, rota, _ in self.http.escritas), 1)
        self.assertTrue(all(not ch["permission_overwrites"] for ch in self.a["channels"]))

    async def test_retomada_nao_pisa_na_edicao_de_outro_admin(self):
        await self.suspender()
        self.a["channels"][1]["permission_overwrites"].clear()
        await self.retomar()
        self.assertEqual(len(self.http.escritas), 1)
        self.assertEqual(self.a["roles"][2]["permissions"], "3072")

    async def test_comando_painel_privado_confirmacao_e_restauracao(self):
        cog = TerminalCommandCog(self.bot)
        cog._sincronizacao = self.srv
        cog._run_shell = AsyncMock()
        cog._is_owner = AsyncMock(return_value=False)
        msg = SimpleNamespace(id=901, channel=SimpleNamespace(id=11), edit=AsyncMock())
        ctx = SimpleNamespace(
            guild=SimpleNamespace(id=int(A)),
            reply=AsyncMock(return_value=msg),
            author=SimpleNamespace(id=AUTOR, guild_permissions=discord.Permissions(administrator=True)),
        )
        for comando in ("perms " + B, "perms"):
            await cog.terminal_command.callback(cog, ctx, command=comando)
        self.assertEqual(ctx.reply.await_count, 2)
        cog._run_shell.assert_not_called()
        cog._is_owner.assert_not_called()
        publico = msg.edit.await_args.kwargs["view"]
        self.assertIsInstance(publico, AbrirPermissoes)
        i = toque()
        await publico.clicar(i, "abrir")
        self.assertTrue(i.response.defer.await_args.kwargs["ephemeral"])
        painel = i.edit_original_response.await_args.kwargs["view"]
        self.assertIsInstance(painel, PainelPermissoes)
        outro, fora = toque(), toque()
        outro.user.id = 99
        fora.guild_id = int(B)
        for errado in (outro, fora):
            self.assertFalse(await painel.interaction_check(errado))
        self.assertTrue(await painel.interaction_check(i))
        for acao in ("protegidos", "voltar", "zerar", "voltar", "zerar"):
            await painel.clicar(i, acao)
            self.assertLessEqual(painel.total_children_count, 40)
            self.assertLessEqual(painel.content_length(), 4000)
        self.assertFalse(self.http.escritas)
        self.assertIn("Confirmar limpeza", [b.label for b in painel.walk_children() if isinstance(b, Botao)])
        await painel.clicar(i, "aplicar")
        self.assertTrue(self.http.escritas)
        self.assertNotIn("Integração", str(msg.edit.await_args.kwargs["view"].to_components()))
        painel = PainelPermissoes(self.srv, AUTOR, await self.perms.abrir(A, AUTOR))
        await painel.clicar(i, "restaurar")
        anterior = painel.atual.backup
        self.assertTrue(anterior)
        await painel.clicar(i, "aplicar")
        self.conferir_restauracao()
        painel = PainelPermissoes(self.srv, AUTOR, await self.perms.abrir(A, AUTOR))
        await painel.clicar(i, "restaurar")
        self.assertNotEqual(painel.atual.backup, anterior)
        await painel.clicar(i, "escolher", anterior)
        self.assertEqual(painel.atual.ordem, [])
        self.assertEqual(self.b, self.outra)

    async def test_estrutura_cria_privado_preserva_regras_e_vinculos(self):
        self.a["name"] = "Mudou"
        self.a["emojis"].append({"id": "730", "name": "vermelho"})
        self.a["channels"][0].update(
            name="recepcao", parent_id="12", permission_overwrites=[regra(32, permitir=1024)]
        )
        regras = [regra(B, negar=2048), regra(777, usuario=True, permitir=1024)]
        self.b["channels"][0]["permission_overwrites"] = copy.deepcopy(regras)
        painel = Painel(self.srv, AUTOR, await self.c.plano(), "push")
        await painel.clicar(toque(), "estrutura")
        self.assertLessEqual(painel.total_children_count, 40)
        self.assertTrue(painel.plano.so_estrutura)
        self.assertTrue(painel.selecao)
        for lado, push, esperado in ((A, True, False), (B, True, False), (A, False, False)):
            p, _ = await self.srv.preparar(lado, AUTOR, None, push=push)
            self.assertEqual(p.so_estrutura, esperado)
        lote = await self.c.aplicar(painel.plano, painel.selecao)
        self.assertFalse(lote.falhas, lote.falhas)
        self.assertEqual(self.b["name"], self.outra["name"])
        self.assertFalse(self.b["emojis"])
        existentes = self.b["channels"][0]
        self.assertEqual(existentes["id"], "22")
        self.assertEqual(existentes["name"], "recepcao")
        self.assertEqual(existentes["permission_overwrites"], regras)
        self.assertEqual(existentes["parent_id"], self.db.carregar(A).pares["12"])
        self.assertGreater(len(self.b["roles"]), 2)
        for cargo in self.b["roles"][2:]:
            self.assertEqual(int(cargo["permissions"]), 0)
        self.assertEqual(len(self.b["channels"]), len(self.a["channels"]))
        for ch in self.b["channels"][1:]:
            self.assertEqual(ch["permission_overwrites"], [regra(B, negar=1024)])

    async def test_preferencia_respeita_desmarcar_tudo(self):
        painel = Painel(self.srv, AUTOR, await self.c.plano(), "push")
        self.assertTrue(painel.selecao)
        await painel.clicar(toque(), "limpar")
        for esperado in (True, False):
            await painel.clicar(toque(), "estrutura")
            self.assertEqual(painel.plano.so_estrutura, esperado)
            self.assertFalse(painel.selecao)
            self.assertFalse((await self.srv.preparar(A, AUTOR, None, push=True))[0].so_estrutura)
            self.assertEqual(self.db.carregar(A).versao, self.vinculo.versao)
        self.assertFalse(self.http.escritas)

    async def test_estrutura_persistida_apos_429(self):
        p = await self.srv.alternar_estrutura(await self.c.plano(), AUTOR)
        self.c.limitar("channels")
        lote = await self.c.suspender_apos_limite(p, selecao={p.criacoes["12"]})
        self.assertTrue(lote.so_estrutura)
        self.c.reiniciar()
        await asyncio.wait_for(self.c.servico.recuperacao, 3)
        self.assertEqual(len(self.b["channels"]), 2)
        self.assertEqual(self.b["channels"][1]["permission_overwrites"], [regra(B, negar=1024)])
        self.assertFalse(self.db.execucoes())

    async def test_registro_em_voo_apos_queda(self):
        await self.suspender()
        self.a["roles"][2]["permissions"] = "0"
        await self.retomar()
        self.assertFalse(any(rota[-1] == "31" for _, rota, _ in self.http.escritas))
        self.assertTrue(all(not ch["permission_overwrites"] for ch in self.a["channels"]))

    async def test_cargo_protegido_nao_pode_expor_canais(self):
        self.a["roles"][-1]["permissions"] = "1024"
        p = await self.plano()
        self.assertTrue(p.motivo)
        with self.assertRaises(Aviso):
            await self.perms.aplicar(p, AUTOR)
        self.assertFalse(self.http.escritas or self.db.backups(self.vinculo.codigo, A))

    async def test_backup_invalido_aborta_sem_escrever_nem_deixar_trava(self):
        p = await self.plano()
        with patch.object(self.db, "backup", return_value={}), self.assertRaises(Aviso):
            await self.perms.aplicar(p, AUTOR)
        self.assertFalse(self.http.escritas or self.db.execucoes() or self.perms.ativos)
        await self.executar(await self.plano())

    async def test_backup_danificado_bloqueia_retomada_e_restauracao(self):
        t = await self.suspender()
        with sqlite3.connect(self.db.caminho) as conexao:
            conexao.execute("UPDATE backups_permissoes SET dados='{}' WHERE lote=?", (t.lote,))
        await self.retomar()
        with self.assertRaises(Aviso):
            await self.plano(t.lote)
        self.assertEqual(len(self.http.escritas), 1)

    async def test_resposta_incompleta_do_discord_relida_antes_de_avancar(self):
        async def parcial(route, **kw):
            retorno = await self.original(route, **kw)
            if route.method == "PATCH":
                return {"id": retorno["id"]}
            return retorno

        self.http.request = parcial
        t = await self.executar(await self.plano())
        await self.executar(await self.plano(t.lote))
        self.conferir_restauracao()

    async def test_cargo_comum_tambem_atribuido_ao_bot_nao_fica_com_acesso(self):
        async def cargo_extra(route, **kw):
            retorno = await self.original(route, **kw)
            if route.url.endswith(f"/{A}/members/{base.BOT}"):
                retorno["roles"].append("31")
            return retorno

        self.http.request = cargo_extra
        p = await self.plano()
        self.assertIn("31", p.ordem)
        await self.executar(p)
        self.assertEqual(self.a["roles"][2]["permissions"], "0")

    async def test_outro_servidor_isolado_e_fim_do_vinculo(self):
        leitura = await self.perms.abrir(B, AUTOR)
        t = await self.executar(await self.perms.previa(leitura))
        self.assertEqual(self.b["roles"][0]["permissions"], "0")
        self.conferir_restauracao()
        self.assertFalse(self.db.backups(self.vinculo.codigo, A))
        self.assertTrue(self.db.backups(self.vinculo.codigo, B))
        await self.executar(await self.perms.previa(await self.perms.abrir(B, AUTOR), t.lote))
        self.assertEqual(self.b, self.outra)
        await self.srv.desvincular(await self.c.plano(), AUTOR)
        self.assertFalse(self.db.backups(self.vinculo.codigo, B))
        with self.assertRaises(Aviso):
            await self.perms.abrir(B, AUTOR)

    async def test_fluxo_copia_push_zerar_refazer_e_push_futuro(self):
        self.a["channels"][0]["name"] = "recepcao"
        p = await self.srv.alternar_estrutura(await self.c.plano(), AUTOR)
        self.assertFalse((await self.c.aplicar(p)).falhas)
        pares = copy.deepcopy(self.db.carregar(B).pares)
        self.assertEqual(pares["11"], "22")
        self.assertIn("12", pares)
        self.assertIn("31", pares)
        fonte = copy.deepcopy(self.a)
        t = await self.executar(await self.perms.previa(await self.perms.abrir(B, AUTOR)))
        self.assertEqual(self.a, fonte)
        self.assertTrue(self.db.backup(self.vinculo.codigo, B, t.lote))
        self.assertEqual(self.b["roles"][0]["permissions"], "0")
        self.assertTrue(all(not ch.get("permission_overwrites") for ch in self.b["channels"]))
        cargo = next(x for x in self.b["roles"] if x["id"] == pares["31"])
        cargo["permissions"] = "2048"
        regras = [
            regra(B, negar=1024),
            regra(pares["31"], permitir=1024),
            regra(998, usuario=True, negar=2048),
        ]
        self.b["channels"][0]["permission_overwrites"] = copy.deepcopy(regras)
        self.a["channels"][0].update(
            name="boas-vindas", parent_id="12", permission_overwrites=[regra(A, permitir=1024)]
        )
        self.a["roles"][2].update(name="Visitante", permissions="8")
        self.http.escritas.clear()
        novo = Sincronizacao(self.bot, self.db.caminho)
        p, _ = await novo.preparar(A, AUTOR, None, push=True)
        self.assertFalse(p.so_estrutura)
        p = await novo.alternar_estrutura(p, AUTOR)
        self.assertTrue(p.so_estrutura)
        lote = await novo.aplicar(p, AUTOR, p.selecionadas(), AsyncMock())
        self.assertFalse(lote.falhas, lote.falhas)
        self.assertEqual(self.b["channels"][0]["name"], "boas-vindas")
        self.assertEqual(self.b["channels"][0]["parent_id"], pares["12"])
        self.assertEqual(self.b["channels"][0]["permission_overwrites"], regras)
        self.assertEqual((cargo["name"], cargo["permissions"]), ("Visitante", "2048"))
        self.assertFalse(
            any(
                isinstance(d, dict) and ("permission_overwrites" in d or "permissions" in d)
                for _, _, d in self.http.escritas
            )
        )
        self.assertEqual(self.db.carregar(B).pares, pares)
        self.assertTrue(any("permissions" in m.campos for m in (await self.c.plano()).mudancas))

    async def test_reset_nao_oculta_canal_ausente_ou_sem_acesso(self):
        self.bot.get_guild = lambda gid: SimpleNamespace(channels=[SimpleNamespace(id=16)])
        self.http.invisiveis.add("16")
        with self.assertRaises(Aviso):
            await self.plano()
        self.assertFalse(self.http.escritas)

    async def test_saida_do_administrador_impede_continuar_apos_pausa(self):
        await self.suspender()
        self.b["owner_id"] = "0"
        await self.retomar()
        self.assertEqual(len(self.http.escritas), 1)
        self.assertEqual(self.a["channels"], self.inicial["channels"])

    async def test_nao_restaura_cargo_removido_por_nome(self):
        t = await self.executar(await self.plano())
        self.a["roles"][3]["id"] = "599"
        p = await self.plano(t.lote)
        self.assertGreater(p.ausentes, 0)
        self.assertTrue(p.motivo)
        self.http.escritas.clear()
        with self.assertRaises(Aviso):
            await self.perms.aplicar(p, AUTOR)
        self.assertFalse(self.http.escritas)

    async def test_atualiza_banco_v9_sem_refazer_vinculo_e_invalida_plano_antigo(self):
        with sqlite3.connect(self.db.caminho) as con:
            con.execute("DROP TABLE backups_permissoes")
            dados = json.loads(con.execute("SELECT dados FROM vinculos").fetchone()[0])
            dados.pop("destinos_estrutura", None)
            con.execute("UPDATE vinculos SET dados=?", (json.dumps(dados),))
        anterior = await self.c.plano()
        self.assertFalse(anterior.so_estrutura)
        self.assertEqual(anterior.vinculo.codigo, self.vinculo.codigo)
        self.assertEqual(anterior.mapa["11"], "22")
        await self.executar(await self.plano())
        with self.assertRaises(Aviso):
            await self.c.aplicar(anterior)
        self.assertFalse(self.db.execucoes())
        self.assertEqual(self.b, self.outra)
        self.assertFalse((await self.srv.preparar(A, AUTOR, None, push=True))[0].so_estrutura)
        self.assertEqual(len(self.db.backups(self.vinculo.codigo, A)), 1)
