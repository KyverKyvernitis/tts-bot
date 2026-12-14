"""Push pela cópia. Testes com o transporte local do discord.py."""

from __future__ import annotations

import asyncio
import copy
import json
import sqlite3
import unittest
from unittest.mock import patch

import discord
import test_cmd_sincronizacao as base
from test_cmd_permissoes import canal, regra, toque

from cogs.terminal_fun.sincronizacao.estado import Aviso
from cogs.terminal_fun.sincronizacao.inventario import capturar_acessos
from cogs.terminal_fun.sincronizacao.lote import Lote
from cogs.terminal_fun.sincronizacao.painel import Botao, Menu, Painel
from cogs.terminal_fun.sincronizacao.painel_perms import PainelPermissoes

A, B, AUTOR = base.A, base.B, base.AUTOR


class PushCompletoTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.c = c = base.SincronizacaoTests()
        c.addCleanup = self.addCleanup
        c.setUp()
        self.a, self.b, self.http, self.s = c.a, c.b, c.http, c.servico
        self.db = self.s.banco
        for g, gid, rotulo, cargo, cat, ch in (
            (self.a, A, "Original", 31, 12, 11),
            (self.b, B, "Cópia", 41, 24, 22),
        ):
            g["name"] = rotulo
            c._cargo(g, cargo, "Membros", 1)["permissions"] = "3072"
            c._cargo(g, cargo + 1, "Integração", 2, True)["permissions"] = "1024"
            c._cargo(g, cargo + 2, "Equipe", 3)["permissions"] = "2048"
            regras = [regra(gid, negar=2048), regra(cargo, permitir=2048)]
            g["channels"] = [
                canal(cat, "Principal", 4, regras=regras),
                canal(ch, "geral", 0, cat, regras),
                canal(60 + ch, "avisos", 0, cat, [regra(cargo, negar=2048)]),
            ]
        self.a["channels"][1]["permission_overwrites"].extend(
            [regra(992, usuario=True, negar=2048), regra(32, permitir=2048)]
        )
        self.original = copy.deepcopy(self.a)

    async def asyncSetUp(self):
        self.v = (await self.c.plano(A, B)).vinculo
        self.assertEqual(self.v.pares["31"], "41")
        self.assertFalse(self.http.escritas)

    async def push(self, origem=B):
        return (await self.s.preparar(origem, AUTOR, None, push=True))[0]

    async def zerar(self):
        p = self.s.perms
        l = await p.abrir(B, AUTOR)
        t = await p.aplicar(await p.previa(l), AUTOR)
        self.assertFalse(t.aviso or t.cancelado, t.aviso)
        self.assertEqual(self.a, self.original)
        self.http.escritas.clear()

    def configurar(self):
        self.b["roles"][0]["permissions"] = "2048"
        self.b["roles"][2]["permissions"] = "1024"
        for ch in self.b["channels"][:2]:
            ch["permission_overwrites"] = [regra(B, negar=1024), regra(41, permitir=1024)]

    async def aplicar(self, p, s=None):
        lote = await self.c.aplicar(p, p.selecionadas() if s is None else s)
        self.assertFalse(lote.aviso or lote.falhas or lote.cancelado, (lote.aviso, lote.falhas))
        return lote

    def painel(self, p):
        return Painel(self.s, AUTOR, p, "push")

    def interacao(self):
        i = toque()
        i.guild_id = int(B)
        return i

    async def escolher(self, painel, acao, valor):
        menu = next(x for x in painel.walk_children() if isinstance(x, Menu) and x.acao == acao)
        self.assertIn(valor, [o.value for o in menu.options])
        with patch.object(type(menu), "values", new=property(lambda _: [valor])):
            await menu.callback(self.interacao())

    async def test_fluxo_da_copia_ao_original_sem_chaves_de_modo_e_restauracao(self):
        await self.zerar()
        self.configurar()
        antes = copy.deepcopy(self.b)
        p = await self.push()
        painel = self.painel(p)
        self.assertTrue(p.completo and not p.so_estrutura)
        self.assertEqual(len(p.acessos), 6)
        self.assertEqual(painel.selecao, p.acessos)
        self.assertFalse(self.http.escritas or self.db.backups(self.v.codigo, A))
        verificar = self.http.request

        async def pedido(route, **kwargs):
            if route.method != "GET":
                self.assertEqual(len(self.db.backups(self.v.codigo, A)), 1)
                self.assertTrue(self.db.execucoes(self.v.codigo))
            return await verificar(route, **kwargs)

        self.http.request = pedido
        i = self.interacao()
        await painel.clicar(i, "revisar")
        self.assertFalse(self.http.escritas)
        texto = str(painel.to_components())
        self.assertIn("@everyone", texto)
        self.assertIn("Original", texto)
        self.assertIn("6/6", texto)
        self.assertIn("mantidas", texto)
        await painel.clicar(i, "aplicar")
        self.http.request = verificar
        self.assertIn(
            "Push concluído", str(i.edit_original_response.await_args.kwargs["view"].to_components())
        )
        self.assertEqual([r["permissions"] for r in self.a["roles"]], ["2048", "8", "1024", "1024", "0"])
        geral = self.a["channels"][1]
        self.assertEqual(geral["id"], "11")
        self.assertCountEqual(
            geral["permission_overwrites"],
            [
                regra(A, negar=1024),
                regra(31, permitir=1024),
                regra(992, usuario=True, negar=2048),
                regra(32, permitir=2048),
            ],
        )
        self.assertFalse(self.a["channels"][2]["permission_overwrites"])
        self.assertFalse((await self.push()).acessos)
        self.assertEqual(self.b, antes)
        self.assertEqual(self.v.pares, self.db.carregar(A).pares)
        self.assertFalse(self.db.execucoes())
        lote, _, acao = self.db.backups(self.v.codigo, A)[0]
        self.assertEqual(acao, "push")
        self.assertEqual(self.db.backups(self.v.codigo, B)[0][2], "zerar")
        l = await self.s.perms.abrir(A, AUTOR)
        painel = PainelPermissoes(self.s, AUTOR, l)
        await painel.clicar(toque(), "restaurar")
        self.assertIn("Antes do push", str(painel.to_components()))
        self.assertEqual(painel.atual.backup, lote)
        r = await self.s.perms.aplicar(painel.atual, AUTOR)
        self.assertFalse(r.aviso, r.aviso)
        self.assertEqual(self.a["roles"], self.original["roles"])
        for a, b in zip(self.a["channels"], self.original["channels"]):
            self.assertCountEqual(a["permission_overwrites"], b["permission_overwrites"])
        self.assertEqual(self.b, antes)

    async def test_v10_preferencia_antiga_nao_oculta_acessos_nem_muda_link(self):
        with sqlite3.connect(self.db.caminho) as db:
            dados = json.loads(db.execute("SELECT dados FROM vinculos").fetchone()[0])
            dados["destinos_estrutura"] = [A, B]
            db.execute("UPDATE vinculos SET dados=?", (json.dumps(dados),))
        self.configurar()
        p = await self.push()
        self.assertTrue(p.acessos and p.acessos <= p.selecionadas())
        outro = await self.push(A)
        self.assertFalse(outro.so_estrutura)
        self.assertFalse(outro.acessos & outro.selecionadas())
        link = await self.c.plano(B)
        self.assertEqual(
            {(link.mudancas[i].chave, link.mudancas[i].campos) for i in link.acessos},
            {(p.mudancas[i].chave, p.mudancas[i].campos) for i in p.acessos},
        )
        self.assertFalse(link.completo or link.so_estrutura)
        self.assertFalse(self.db.backups(self.v.codigo, A) or self.http.escritas)

    async def test_painel_v2_atalhos_sem_botoes_repetidos(self):
        self.configurar()
        for k in range(20):
            self.b["channels"].append(canal(900 + k, "Texto " + str(k)))
        p = await self.push()
        painel = self.painel(p)
        self.assertLessEqual(painel.total_children_count, 40)
        self.assertLessEqual(painel.content_length(), 4000)
        controles = list(painel.walk_children())
        botoes = {x.acao for x in controles if isinstance(x, Botao)}
        self.assertEqual(botoes, {"anterior", "proxima", "cancelar", "limpar", "revisar"})
        for menu in (x for x in controles if isinstance(x, Menu)):
            self.assertLessEqual(len(menu.options), 25)
            self.assertEqual(len({o.value for o in menu.options}), len(menu.options))
        await self.escolher(painel, "filtrar", "acessos")
        await self.escolher(painel, "item", str(min(p.acessos)))
        self.assertEqual(painel.indice, min(p.acessos))
        await painel.clicar(self.interacao(), "voltar")
        await self.escolher(painel, "filtrar", "acao:estrutura")
        self.assertTrue(painel.plano.so_estrutura)
        self.assertFalse((await self.push()).so_estrutura)
        await self.escolher(painel, "filtrar", "acao:estrutura")
        self.assertFalse(painel.plano.so_estrutura)
        self.assertEqual(painel.selecao, p.selecionadas())
        self.assertFalse(self.http.escritas)

    async def test_zerado_sem_reconfigurar_nao_envia_silenciosamente(self):
        await self.zerar()
        p = await self.push()
        self.assertTrue(p.acessos)
        self.assertFalse(p.acessos & p.selecionadas())
        self.assertIn("sem acessos configurados", str(self.painel(p).to_components()))

    async def test_edicao_concorrente_admin_e_exclusao_separados_da_mudanca_de_nome(self):
        self.a["roles"][2]["permissions"] = "4096"
        self.b["roles"][2].update(name="Visitante", permissions="2048")
        self.b["roles"][4]["permissions"] = "8"
        self.b["channels"].pop()
        self.b["channels"][1]["name"] = "recepcao"
        self.b["channels"][1]["permission_overwrites"] = [regra(44, usuario=True, negar=1024)]
        p = await self.push()
        self.assertTrue(p.acessos)
        self.assertFalse(p.acessos & p.selecionadas())
        self.assertFalse([i for i in p.selecionadas() if p.mudancas[i].acao == "excluir"])
        await self.aplicar(p)
        self.assertEqual(self.a["roles"][2]["name"], "Visitante")
        self.assertEqual(self.a["roles"][2]["permissions"], "4096")
        self.assertEqual(self.a["roles"][4]["permissions"], "2048")
        self.assertEqual(len(self.a["channels"]), 3)
        self.assertEqual(self.a["channels"][1]["name"], "recepcao")
        self.assertFalse(self.db.backups(self.v.codigo, A))

    async def test_backup_falha_nao_envia_e_libera_vinculo(self):
        self.configurar()
        p = await self.push()
        with patch.object(self.db, "backup", return_value={}), self.assertRaises(Aviso):
            await self.c.aplicar(p)
        self.assertFalse(self.http.escritas or self.db.execucoes() or self.s.ativos)
        self.assertEqual(self.a, self.original)
        self.assertFalse((await self.aplicar(await self.push())).falhas)

    async def test_limite_apos_parte_do_push_nao_substitui_o_backup(self):
        self.configurar()
        p = await self.push()
        anterior = capturar_acessos(p.destino)
        original = self.http.request

        async def limitar(route, **kw):
            if route.method == "PATCH" and "/channels/" in route.url:
                raise discord.RateLimited(3600)
            return await original(route, **kw)

        self.http.request = limitar
        lote = await self.c.suspender_apos_limite(p)
        self.assertTrue(lote.feitos and lote.backup_acessos)
        self.assertEqual(len(self.db.backups(self.v.codigo, A)), 1)
        self.http.request = original
        self.c.reiniciar()
        await asyncio.wait_for(self.c.servico.recuperacao, 4)
        self.assertFalse(self.db.execucoes())
        self.assertEqual(len(self.db.backups(self.v.codigo, A)), 1)
        self.assertEqual(self.db.backup(self.v.codigo, A, lote.lote), anterior)
        self.assertFalse((await self.push()).acessos)
        self.assertEqual(sum(rota[-1] == "31" for _, rota, _ in self.http.escritas), 1)

    async def test_lote_v10_pausado_mantem_sua_selecao(self):
        self.b["channels"][1]["name"] = "mudou"
        p = await self.c.plano(B)
        lote = Lote.criar(p, AUTOR, p.selecionadas())
        dados = json.loads(lote.serializar())
        for k in ("backup_acessos", "completo"):
            del dados[k]
        antigo = Lote.ler(json.dumps(dados))
        self.assertEqual(len(antigo.revalidar(p)), 1)
        with self.assertRaises(Aviso):
            antigo.revalidar(await self.push())

    async def test_limpar_tudo_e_selecionar_um_acesso_preserva_os_outros(self):
        self.configurar()
        p = await self.push()
        painel = self.painel(p)
        i = self.interacao()
        await painel.clicar(i, "limpar")
        await self.escolher(painel, "filtrar", "acessos")
        indice = next(k for k in p.acessos if p.mudancas[k].alvo == "31")
        await self.escolher(painel, "item", str(indice))
        await painel.clicar(i, "alternar")
        self.assertEqual(painel.selecao, {indice})
        await self.aplicar(p, painel.selecao)
        self.assertEqual(self.a["roles"][2]["permissions"], "1024")
        self.assertEqual(self.a["channels"], self.original["channels"])
        self.assertEqual(len(self.http.escritas), 1)

    async def test_revalida_acesso_e_permissoes_antes_do_backup(self):
        self.configurar()
        p = await self.push()
        self.a["channels"][0]["permission_overwrites"] = []
        with self.assertRaises(Aviso):
            await self.c.aplicar(p)
        self.assertFalse(self.db.backups(self.v.codigo, A) or self.http.escritas)
        self.a["owner_id"] = "0"
        with self.assertRaises(Aviso):
            await self.c.aplicar(p)
        self.assertFalse(self.db.backups(self.v.codigo, A) or self.http.escritas)

    async def test_previa_so_com_permissoes_retorna_do_atalho_sem_ficar_presa(self):
        self.b["name"] = self.a["name"]
        self.configurar()
        painel = self.painel(await self.push())
        await self.escolher(painel, "filtrar", "acao:estrutura")
        self.assertFalse(painel.plano.mudancas)
        await self.escolher(painel, "filtrar", "acao:estrutura")
        self.assertEqual(painel.selecao, painel.plano.acessos)
        self.assertTrue(painel.selecao)

    async def test_criacao_de_cargo_alimenta_regra_sem_botoes_extras(self):
        self.c._cargo(self.b, 89, "Novato", 4)["permissions"] = "3072"
        self.b["channels"][1]["permission_overwrites"] = [regra(89, permitir=1024)]
        p = await self.push()
        self.assertEqual(len(p.acessos & p.selecionadas()), 2)
        await self.aplicar(p)
        par = self.db.carregar(A).mapa(B)["89"]
        self.assertIn(regra(par, permitir=1024), self.a["channels"][1]["permission_overwrites"])
        self.assertEqual(self.db.backups(self.v.codigo, A)[0][2], "push")

    def sincronizar_filho(self):
        self.a["channels"][1]["permission_overwrites"] = copy.deepcopy(
            self.a["channels"][0]["permission_overwrites"]
        )
        self.configurar()

    async def test_categoria_nao_altera_filho_desmarcado_e_confere_antes_de_aplicar(self):
        self.sincronizar_filho()
        p = await self.push()
        painel = self.painel(p)
        pai = next(i for i in p.acessos if p.mudancas[i].alvo == "12")
        filho = next(i for i in p.acessos if p.mudancas[i].alvo == "11")
        self.assertTrue({pai, filho} <= painel.selecao)
        painel.selecao.remove(filho)
        await painel.clicar(self.interacao(), "revisar")
        self.assertIn("também mudaria", str(painel.to_components()))
        self.assertNotIn("aplicar", [x.acao for x in painel.walk_children() if isinstance(x, Botao)])
        with self.assertRaises(Aviso):
            await self.c.aplicar(p, painel.selecao)
        self.assertFalse(self.http.escritas or self.db.backups(self.v.codigo, A))
        await self.aplicar(p)
        canais = [r[-1] for _, r, _ in self.http.escritas if r[0] == "channels"]
        self.assertLess(canais.index("11"), canais.index("12"))
        self.assertEqual(
            self.a["channels"][0]["permission_overwrites"], self.a["channels"][1]["permission_overwrites"]
        )

    async def test_canal_local_sincronizado_impede_mudar_a_categoria_por_engano(self):
        self.sincronizar_filho()
        self.a["channels"].append(
            canal(881, "exclusivo", 0, 12, self.a["channels"][0]["permission_overwrites"])
        )
        p = await self.push()
        pai = next(i for i in p.acessos if p.mudancas[i].alvo == "12")
        self.assertNotIn(pai, p.selecionadas())
        await self.aplicar(p)
        self.assertEqual(self.a["channels"][0], self.original["channels"][0])
        self.assertEqual(
            self.a["channels"][-1]["permission_overwrites"], self.a["channels"][0]["permission_overwrites"]
        )

    async def test_falha_em_canal_sincronizado_impede_propagacao_pela_categoria(self):
        self.sincronizar_filho()
        p = await self.push()
        original = self.http.request

        async def rejeitar(route, **kw):
            if route.method == "PATCH" and route.url.endswith("/channels/11"):
                raise Aviso("sem acesso")
            return await original(route, **kw)

        self.http.request = rejeitar
        lote = await self.c.aplicar(p)
        self.assertEqual(len(lote.falhas), 2)
        self.assertEqual(self.a["channels"][0], self.original["channels"][0])
        self.assertNotIn(["channels", "12"], [r for _, r, _ in self.http.escritas])
