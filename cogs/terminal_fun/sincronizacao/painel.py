from __future__ import annotations

import contextlib
import logging
import time
from collections import Counter

import discord
from discord import ui

from . import emojis, onboarding
from . import visual as v
from .aplicacao import motivo
from .estado import Aviso

logger = logging.getLogger(__name__)
SEM_MENCOES = discord.AllowedMentions.none()
PAGINA = 4
PRIMARIO = discord.ButtonStyle.primary
PERIGO = discord.ButtonStyle.danger


class Botao(ui.Button):
    def __init__(self, acao, label=None, emoji=None, estilo=discord.ButtonStyle.secondary, desativado=False):
        super().__init__(style=estilo, label=label, emoji=emoji, disabled=desativado)
        self.acao = acao

    async def callback(self, interaction):
        await self.view.clicar(interaction, self.acao)


class Menu(ui.Select):
    def __init__(self, acao, titulo, opcoes):
        super().__init__(placeholder=titulo, options=opcoes)
        self.acao = acao

    async def callback(self, interaction):
        await self.view.clicar(interaction, self.acao, self.values[0])


class Vista(ui.LayoutView):
    def __init__(self, servico, autor, plano, modo):
        super().__init__(timeout=480)
        self.servico = servico
        self.autor = autor
        self.plano = plano
        self.modo = modo
        self.mensagem = None
        self.publica = None
        self.ocupado = False

    async def interaction_check(self, interaction):
        if (
            not self.is_finished()
            and not self.ocupado
            and interaction.user.id == self.autor
            and str(interaction.guild_id) == self.plano.origem.id
        ):
            return True
        await interaction.response.send_message(
            view=v.cartao("Painel privado", f"Abra o seu painel com `_cmd {self.modo}`.", v.NEUTRO),
            ephemeral=True,
            allowed_mentions=SEM_MENCOES,
        )
        return False

    async def on_timeout(self):
        for item in self.walk_children():
            if isinstance(item, (ui.Button, ui.Select)):
                item.disabled = True
        if self.mensagem:
            with contextlib.suppress(discord.HTTPException):
                await self.mensagem.edit(view=self, allowed_mentions=SEM_MENCOES)

    async def on_error(self, interaction, error, item):
        if not isinstance(error, Aviso):
            logger.exception("Erro no painel de sincronização", exc_info=error)
        self.stop()
        titulo = "Operação interrompida" if self.modo == "perms" else "Sincronização interrompida"
        vista = v.cartao(titulo, motivo(error), v.AMBAR)
        if interaction.response.is_done():
            await interaction.edit_original_response(view=vista, allowed_mentions=SEM_MENCOES)
        else:
            await interaction.response.send_message(view=vista, ephemeral=True, allowed_mentions=SEM_MENCOES)


class Abertura(Vista):
    """O prefixo é público. O detalhamento dos dois servidores abre somente para o autor."""

    def __init__(self, servico, autor, plano, modo, criado=False):
        super().__init__(servico, autor, plano, modo)
        if modo == "unlink":
            titulo, texto, botao = (
                "Encerrar vínculo",
                "Revise os dois servidores antes de encerrar o vínculo.",
                "Ver vínculo",
            )
        elif modo == "push":
            titulo, texto, botao = "Enviar mudanças", v.resumo(plano), "Escolher mudanças"
            if plano.so_estrutura:
                titulo = "Enviar só a estrutura"
        elif criado:
            qtd = max(0, len(plano.mapa) - 2)
            titulo, texto, botao = (
                "Servidores vinculados",
                (f"**{qtd}** pares encontrados." if qtd != 1 else "**1** par encontrado.")
                + " Nada foi copiado.",
                "Ver prévia",
            )
        else:
            titulo, texto, botao = "Diferenças entre servidores", v.resumo(plano), "Comparar"
        self.add_item(
            ui.Container(
                ui.TextDisplay(f"## {titulo}\n{texto}"),
                ui.ActionRow(Botao("abrir", botao, "🔎", PRIMARIO)),
                accent_color=v.VERDE if criado else v.AZUL,
            )
        )

    async def clicar(self, interaction, acao):
        self.ocupado = True
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.servico.validar(self.plano, self.autor)
        painel = Painel(self.servico, self.autor, self.plano, self.modo)
        painel.publica = self.mensagem
        painel.mensagem = await interaction.edit_original_response(view=painel, allowed_mentions=SEM_MENCOES)
        self.stop()
        if self.mensagem:
            with contextlib.suppress(discord.HTTPException):
                await self.mensagem.edit(
                    view=v.cartao(
                        "Painel aberto", "Os detalhes ficam visíveis só para quem abriu o painel.", v.NEUTRO
                    ),
                    allowed_mentions=SEM_MENCOES,
                )


def navegacao(pagina, total, antes, depois):
    return ui.ActionRow(
        Botao(antes, emoji="◀️", desativado=pagina == 0),
        Botao("pagina", f"{pagina + 1} / {total}", desativado=True),
        Botao(depois, emoji="▶️", desativado=pagina + 1 >= total),
    )


class Painel(Vista):
    def __init__(self, servico, autor, plano, modo):
        super().__init__(servico, autor, plano, modo)
        self.selecao = plano.selecionadas() if modo == "push" else set()
        self.retiradas = set()
        self.antes_de_limpar = set()
        self.personalizada = False
        self.filtro = "todas"
        self.pagina = 0
        self.pagina_detalhe = 0
        self.indice = None
        self.pagina_pares = None
        self.par = None
        self.confirmando = False
        self.selecao_anterior = None
        self.montar()

    def montar(self):
        self.clear_items()
        if self.modo == "unlink":
            itens = v.cabecalho(self.plano, "Desvincular servidores")
            itens.extend(
                [
                    ui.TextDisplay(
                        "O histórico e os backups de permissões deste vínculo serão apagados. Os canais e cargos serão mantidos."
                    ),
                    ui.ActionRow(
                        Botao("cancelar", "Cancelar"), Botao("desvincular", "Desvincular", estilo=PERIGO)
                    ),
                ]
            )
            cor = v.AMBAR
        elif self.confirmando:
            itens, cor = self._confirmacao()
        elif self.indice is not None:
            itens, cor = self._detalhes()
        else:
            itens, cor = self._lista()
        self.add_item(ui.Container(*itens, accent_color=cor))

    def _atalhos(self):
        p = self.plano
        acoes = []
        if p.so_estrutura:
            acoes.append(("estrutura", "Voltar ao push completo"))
        elif p.mudancas:
            acoes.append(("estrutura", "Só estrutura neste push"))
        if self.filtro != "onboarding":
            if p.ordem_cargos is not None and p.ordem_cargos not in self.selecao:
                acoes.append((str(p.ordem_cargos), "Ver ordem dos cargos"))
            if v.mudancas_de_ordem(p):
                acoes.append(("so_ordem", "Só ordenar cargos"))
            if canais := p.canais_disponiveis(self.selecao):
                acoes.append(("incluir_canais", f"Incluir canais · {len(canais)}"))
        if self.filtro == "topicos":
            if p.topicos & self.selecao:
                acoes.append(("sem_topicos", "Retirar tópicos"))
            elif self._topicos_disponiveis():
                acoes.append(("incluir_topicos", "Incluir tópicos disponíveis"))
        if self.retiradas:
            acoes.append(("restaurar", "Restaurar seleção"))
        elif self.filtro != "onboarding" and any(emojis.novo(p.mudancas[i]) for i in self.selecao):
            acoes.append(("sem_emojis", "Sem novos emojis"))
        return dict(acoes)

    def _grupo_selecao(self):
        """O grupo é o mesmo do menu, sem limitar aos quatro itens da página."""
        if (
            self.modo != "push"
            or self.filtro not in ("editar", "excluir")
            or self.confirmando
            or self.indice is not None
        ):
            return set(), set()
        p = self.plano
        grupo = {i for i, m in enumerate(p.mudancas) if m.grupo == self.filtro and m.aplicavel}
        candidatas = p.ajustar_selecao(self.selecao | grupo)
        novas = (grupo & candidatas) - self.selecao - p.categorias_com_impacto(candidatas).keys()
        return grupo, novas

    def _lista(self):
        p = self.plano
        push = self.modo == "push"
        itens = v.cabecalho(p, "Escolha o que enviar" if push else "Comparar servidores")
        if push and p.so_estrutura:
            itens[
                0
            ].content += "\n-# Só estrutura neste push · Novos canais privados e cargos sem permissões."
        contagem = Counter(m.grupo for m in p.mudancas)
        contagem["todas"] = len(p.mudancas)
        opcoes = [
            discord.SelectOption(
                label=f"{rotulo} · {contagem[k]}", emoji=emoji, value=k, default=k == self.filtro
            )
            for k, (rotulo, emoji) in v.GRUPOS.items()
            if contagem[k]
        ]
        if p.estrutura:
            opcoes.append(
                discord.SelectOption(
                    label=f"Canais e categorias · {len(p.estrutura)}",
                    value="canais",
                    default=self.filtro == "canais",
                )
            )
        for chave, rotulo, total in (
            ("acessos", "Permissões", len(p.acessos) if not p.so_estrutura else 0),
            ("topicos", "Tópicos de fórum", len(p.topicos)),
            ("sons", "Novos sons", sum(emojis.novo_som(m) for m in p.mudancas)),
            ("cargos", "Cargos", sum(m.item.tipo == "cargo" for m in p.mudancas)),
            ("onboarding", "Onboarding", len(p.onboarding)),
        ):
            if total:
                opcoes.append(
                    discord.SelectOption(
                        label=f"{rotulo} · {total}", value=chave, default=self.filtro == chave
                    )
                )
        previa = v.previa_emojis(p, self.selecao if push else None)
        if previa:
            opcoes.append(
                discord.SelectOption(label="Novos emojis", value="emojis", default=self.filtro == "emojis")
            )
        if push:
            opcoes.extend(
                discord.SelectOption(label=nome, value="acao:" + acao, description="Atalho para este push")
                for acao, nome in self._atalhos().items()
            )
        if len(opcoes) > 1 or p.so_estrutura:
            itens.append(
                ui.ActionRow(Menu("filtrar", "Filtros e atalhos" if push else "Filtrar alterações", opcoes))
            )
        if not p.mudancas and not (p.origem.foruns_incompletos or p.destino.foruns_incompletos):
            itens.append(
                ui.TextDisplay(
                    "**Estrutura em dia**"
                    if p.so_estrutura
                    else "**Tudo em dia**\nOs itens vinculados já coincidem."
                )
            )
        if (
            push
            and not p.so_estrutura
            and p.acessos
            and self.filtro in ("todas", "acessos", "revisar", "cargos", "canais")
        ):
            itens.append(ui.TextDisplay(v.resumo_acessos(p, self.selecao)))
        if (
            push
            and self.filtro in ("todas", "onboarding")
            and (resumo := v.resumo_onboarding(p, self.selecao))
        ):
            itens.append(ui.TextDisplay(resumo))
        grupo, novas = self._grupo_selecao()
        if grupo:
            total = len(grupo)
            n = len(grupo & self.selecao)
            texto = f"**{v.GRUPOS[self.filtro][0]}**  ·  **{n}/{total}** selecionadas"
            if faltam := total - n - len(novas):
                texto += f"\n-# Dependem de outros itens · {faltam}"
            itens.append(ui.TextDisplay(texto))
        if (
            not grupo
            and self.filtro not in ("onboarding", "acessos")
            and (estrutura := v.previa_estrutura(p, self.selecao if push else None))
        ):
            itens.append(estrutura)
        if (
            not grupo
            and previa
            and self.filtro not in ("canais", "topicos", "cargos", "sons", "onboarding", "acessos")
        ):
            if isinstance(itens[-1], ui.TextDisplay):
                itens[-1].content += "\n" + previa.content
            else:
                itens.append(previa)
        linhas = [
            (i, m)
            for i, m in enumerate(p.mudancas)
            if self.filtro in ("todas", m.grupo)
            or self.filtro == "acessos"
            and i in p.acessos
            or self.filtro == "emojis"
            and emojis.novo(m)
            or self.filtro == "canais"
            and i in p.estrutura
            or self.filtro == "topicos"
            and i in p.topicos
            or self.filtro == "sons"
            and emojis.novo_som(m)
            or self.filtro == "cargos"
            and m.item.tipo == "cargo"
            or self.filtro == "onboarding"
            and i in p.onboarding
        ]
        if self.filtro == "cargos":
            linhas.sort(key=lambda par: par[0] != p.ordem_cargos)
        if push and self.filtro == "canais":
            linhas.sort(key=lambda par: par[0] in self.selecao)
        assuntos = p.assuntos_pendentes(self.selecao)
        inicio = self.pagina * PAGINA
        detalhes = []
        for numero, (i, m) in enumerate(linhas[inicio : inicio + PAGINA], start=inicio + 1):
            marca = ""
            if push and m.aplicavel:
                marca = " · incluído" if i in self.selecao else " · fora da seleção"
            if m.bloqueio:
                marca = " · indisponível"
            elif m.aviso and i not in self.selecao:
                marca = " · revisar"
            elif push and (i in p.onboarding or i in p.acessos or i in p.topicos and m.acao == "criar"):
                dep = p.requisito_pendente(m, self.selecao)
                if dep is not None:
                    marca = " · " + v.motivo_dependencia(p.mudancas[dep])
                elif i in assuntos:
                    marca = " · incluído sem o assunto"
            icone = v.GRUPOS[m.grupo][1]
            descricao = f"{v.ACOES[m.acao]} · {v.rotulo(m.item)}{marca}"
            texto = ui.TextDisplay(f"-# {icone} {descricao}\n{v.linha(p, m)}")
            if len(linhas) == 1:
                itens.append(ui.Section(texto, accessory=Botao(str(i), "Ver")))
            else:
                itens.append(texto)
                campo = " · Acesso" if m.acao == "editar" and m.altera_acessos else ""
                detalhes.append(
                    discord.SelectOption(
                        label=v.curto(f"{numero} · {v.nome(m.item)}{campo}", 90),
                        value=str(i),
                        description=v.curto(descricao, 95),
                        emoji=icone,
                    )
                )
        paginas = (len(linhas) + PAGINA - 1) // PAGINA
        if detalhes:
            titulo = "Ver detalhes" + (f" · Página {self.pagina + 1} de {paginas}" if paginas > 1 else "")
            itens.append(ui.ActionRow(Menu("item", titulo, detalhes)))
        if paginas > 1:
            itens.append(
                ui.ActionRow(
                    Botao("anterior", "‹ Anterior", desativado=self.pagina == 0),
                    Botao("proxima", "Próxima ›", desativado=self.pagina + 1 == paginas),
                )
            )
        cor = v.AZUL
        acoes = [Botao("cancelar", "Cancelar" if push else "Fechar")]
        if push:
            exclusoes = sum(
                (p.mudancas[i].acao == "excluir") + len(p.mudancas[i].remocoes) for i in self.selecao
            )
            if exclusoes:
                cor = v.VERMELHO
                if self.filtro != "excluir" or exclusoes != len(grupo & self.selecao):
                    itens.append(ui.TextDisplay(f"**Exclusões na seleção · {exclusoes}**"))
            elif self.filtro in ("revisar", "pendente", "excluir"):
                cor = v.AMBAR
            if grupo:
                if novas or grupo.isdisjoint(self.selecao):
                    acoes.append(Botao("marcar_" + self.filtro, "Marcar tudo", desativado=not novas))
                else:
                    acoes.append(Botao("desmarcar_" + self.filtro, "Desmarcar filtro"))
            elif self.selecao:
                acoes.append(Botao("limpar", "Desmarcar tudo"))
            elif self.antes_de_limpar:
                acoes.append(Botao("desfazer_limpeza", "Restaurar seleção"))
            acoes.append(
                Botao("revisar", f"Revisar {len(self.selecao)}", estilo=PRIMARIO, desativado=not self.selecao)
            )
        else:
            itens.append(
                ui.TextDisplay("-# Use `_cmd push` no servidor de origem para escolher o que enviar.")
            )
        itens.append(ui.ActionRow(*acoes))
        return itens, cor

    def _detalhes(self):
        p = self.plano
        m = p.mudancas[self.indice]
        itens, paginas = v.detalhes(p, m, self.pagina_detalhe)
        if paginas > 1 and self.pagina_pares is None:
            itens.append(navegacao(self.pagina_detalhe, paginas, "recuar", "avancar"))
        cor = v.AMBAR if m.aviso or m.bloqueio else v.AZUL
        if m.dados.get("colors") and not m.bloqueio:
            cor = m.dados["colors"]["primary_color"] or cor
        if m.acao == "excluir" or m.remocoes:
            cor = v.VERMELHO
        candidatos = p.candidatos(m.item) if m.acao == "criar" and not m.alvo else []
        if self.pagina_pares is not None and candidatos:
            inicio = self.pagina_pares * 25
            opcoes = []
            livres = onboarding.perguntas_livres(p) if m.item.tipo == "pergunta" else p.destino.itens
            for chave in candidatos[inicio : inicio + 25]:
                item = livres[chave]
                pai = p.destino.itens.get(item.dados.get("parent_id"))
                local = pai.nome if pai else v.rotulo(item)
                opcoes.append(
                    discord.SelectOption(
                        label=v.curto(v.nome(item), 95),
                        value=chave,
                        description=f"{v.curto(local, 60)} · {chave}",
                        default=self.par == chave,
                    )
                )
            itens.append(ui.ActionRow(Menu("escolher", "Selecione o item correspondente no destino", opcoes)))
            if len(candidatos) > 25:
                itens.append(navegacao(self.pagina_pares, (len(candidatos) + 24) // 25, "menos", "mais"))
            itens.append(
                ui.ActionRow(
                    Botao("voltar", "Voltar"),
                    Botao("associar", "Vincular itens", estilo=PRIMARIO, desativado=not self.par),
                )
            )
            return itens, cor

        acoes = [Botao("voltar", "Voltar")]
        dep = None
        if self.modo == "push" and (
            self.indice in p.onboarding
            or self.indice in p.acessos
            or self.indice in p.topicos
            and m.acao == "criar"
        ):
            dep = p.requisito_pendente(m, self.selecao)
            if dep is not None:
                requisito = p.mudancas[dep]
                motivo = requisito.bloqueio or requisito.aviso or "Inclua este item antes de enviar."
                itens.append(ui.TextDisplay(f"**Depende de** {v.codigo(v.nome(requisito.item))}\n{motivo}"))
                acoes.append(Botao(str(dep), f"Ver {v.rotulo(requisito.item).lower()}"))
                cor = v.AMBAR
            elif faltam := p.assuntos_pendentes(self.selecao).get(self.indice):
                nomes = [v.codigo(v.nome(p.origem.itens[k]), 32) for k in sorted(faltam)[:4]]
                extra = f" e mais {len(faltam) - 4}" if len(faltam) > 4 else ""
                itens.append(
                    ui.TextDisplay(
                        "**Assunto pendente**\nO canal será criado com os acessos configurados."
                        "\n-# O assunto depende de " + ", ".join(nomes) + extra
                    )
                )
        if candidatos:
            acoes.append(Botao("pares", "Vincular", "🔗"))
        if self.modo == "push" and m.aplicavel:
            if self.indice in self.selecao:
                acoes.append(Botao("alternar", "Retirar da seleção"))
            elif m.acao == "excluir":
                acoes.append(Botao("alternar", "Incluir exclusão", estilo=PERIGO))
            elif m.remocoes and dep is None:
                acoes.append(Botao("alternar", "Incluir com remoções", estilo=PERIGO))
            elif m.acao == "ordenar":
                acoes.append(Botao("alternar", "Usar ordem da origem", estilo=PRIMARIO))
            elif dep is None:
                acoes.append(
                    Botao("alternar", "Usar origem" if m.acao == "editar" else "Incluir", estilo=PRIMARIO)
                )
        itens.append(ui.ActionRow(*acoes))
        return itens, cor

    def _confirmacao(self):
        p = self.plano
        if self.selecao_anterior is not None:
            itens = v.cabecalho(p, "Só ordenar cargos")
            linhas = v.mudancas_de_ordem(p)
            por_pagina = 8
            inicio = self.pagina_detalhe * por_pagina
            itens.append(
                ui.TextDisplay(
                    f"**{len(linhas)} posições mudam**  ·  Atual → Nova\n"
                    + "\n".join(linhas[inicio : inicio + por_pagina])
                    + "\n-# Do topo para a base. Nomes, permissões e canais ficam como estão."
                )
            )
            if resumo := v.resumo_hierarquia(p.destino):
                itens.append(ui.TextDisplay(resumo))
            if resumo := v.resumo_exclusivos(p):
                itens.append(ui.TextDisplay(resumo))
            if fixos := len(p.cargos_protegidos) + len(p.exclusivos_protegidos):
                itens.append(ui.TextDisplay(f"-# Fora do alcance da Osaka · {fixos}"))
            aviso = p.mudancas[p.ordem_cargos].aviso
            if aviso:
                itens.append(ui.TextDisplay(f"**{aviso}**"))
            if len(linhas) > por_pagina:
                itens.append(
                    navegacao(
                        self.pagina_detalhe, (len(linhas) + por_pagina - 1) // por_pagina, "recuar", "avancar"
                    )
                )
            itens.append(
                ui.ActionRow(Botao("voltar", "Voltar"), Botao("aplicar", "Aplicar ordem", estilo=PRIMARIO))
            )
            return itens, v.AMBAR if aviso else v.AZUL
        itens = v.cabecalho(p, "Revisão final")
        if p.so_estrutura:
            itens[0].content += "\n-# Só estrutura · Permissões atuais preservadas."
        escolhidas = [p.mudancas[i] for i in sorted(self.selecao)]
        excluir = [m for m in escolhidas if m.acao == "excluir"]
        faltam = p.dependencias(self.selecao)
        impactos = p.categorias_com_impacto(self.selecao)
        contagem = Counter(m.acao for m in escolhidas)
        itens.append(ui.TextDisplay("  ·  ".join(f"{v.ACOES[k]} **{n}**" for k, n in contagem.items())))
        if not p.so_estrutura and p.acessos:
            itens.append(ui.TextDisplay(v.resumo_acessos(p, self.selecao, final=True)))
        if p.completo and any(m.altera_acessos for m in escolhidas):
            itens.append(
                ui.TextDisplay("-# Antes do envio, a Osaka salva as permissões do destino em `_cmd perms`.")
            )
        so_onboarding = bool(self.selecao) and self.selecao <= p.onboarding
        if not so_onboarding and (estrutura := v.previa_estrutura(p, self.selecao)):
            itens.append(estrutura)
        if resumo := v.resumo_onboarding(p, self.selecao):
            nomes = [
                v.codigo(p.mudancas[i].item.nome, 40)
                for i in sorted(p.onboarding & self.selecao)
                if p.mudancas[i].chave != "onboarding"
            ]
            if nomes:
                resumo += (
                    "\n-# " + ", ".join(nomes[:5]) + (f" e mais {len(nomes) - 5}" if len(nomes) > 5 else "")
                )
            itens.append(ui.TextDisplay(resumo))
        cor, estilo = v.AZUL, PRIMARIO
        excedentes = p.excedentes(self.selecao)
        if excedentes:
            cor = v.AMBAR
        if self.retiradas:
            qtd = sum(emojis.novo(p.mudancas[i]) for i in self.retiradas)
            itens.append(
                ui.TextDisplay(
                    f"-# Fora da seleção · Novos emojis **{qtd}**  ·  Itens que dependem deles **{len(self.retiradas) - qtd}**"
                )
            )
        elif not so_onboarding and (previa := v.previa_emojis(p, self.selecao)):
            itens.append(previa)
        removidas = [nome for m in escolhidas for nome in m.remocoes]
        if excluir or removidas:
            cor, estilo = v.VERMELHO, PERIGO
            alvos = [v.nome(m.item) for m in excluir] + [f"Opção · {nome}" for nome in removidas]
            nomes = ", ".join(v.codigo(nome, 28) for nome in alvos[:8])
            if len(alvos) > 8:
                nomes += f" e mais {len(alvos) - 8}"
            itens.append(ui.TextDisplay(f"**Exclusão permanente**\n{nomes}"))
            if conflitos := [v.codigo(v.nome(m.item), 28) for m in excluir if m.aviso]:
                lista = ", ".join(conflitos[:3])
                if len(conflitos) > 3:
                    lista += f" e mais {len(conflitos) - 3}"
                itens.append(ui.TextDisplay(f"**Exclusões com aviso** · {lista}"))
        if faltam:
            cor = v.AMBAR
            nomes = [
                v.codigo(v.nome(p.origem.itens[k]) if k in p.origem.itens else k, 30)
                for k in sorted(faltam)[:6]
            ]
            itens.append(ui.TextDisplay("**Inclua ou vincule estes itens primeiro**\n" + ", ".join(nomes)))
        if impactos:
            cor = v.AMBAR
            i, filhos = next(iter(impactos.items()))
            nomes = ", ".join(v.codigo(v.nome(p.destino.itens[k]), 32) for k in filhos[:3])
            itens.append(
                ui.TextDisplay(
                    f"**{v.codigo(p.mudancas[i].item.nome, 40)}** também mudaria {nomes}. Inclua os canais sincronizados ou retire a categoria."
                )
            )
        acoes = [Botao("voltar", "Voltar"), Botao("cancelar", "Cancelar")]
        if not faltam and not excedentes and not impactos:
            acoes.append(Botao("aplicar", f"Aplicar {len(escolhidas)}", estilo=estilo))
        itens.append(ui.ActionRow(*acoes))
        return itens, cor

    async def clicar(self, interaction, acao, valor=None):
        self.ocupado = True
        await interaction.response.defer()
        try:
            if acao == "filtrar" and valor and valor.startswith("acao:"):
                if self.modo != "push" or valor[5:] not in self._atalhos():
                    raise Aviso("Esse atalho não está disponível nesta seleção.")
                acao = valor[5:]
            elif acao == "item":
                if not valor or not valor.isdecimal() or int(valor) >= len(self.plano.mudancas):
                    raise Aviso("O item selecionado mudou.")
                acao = valor
            if acao == "cancelar":
                self.stop()
                titulo = "Prévia fechada" if self.modo == "link" else "Operação cancelada"
                await interaction.edit_original_response(
                    view=v.cartao(titulo, "Nenhuma mudança foi enviada aos servidores.", v.NEUTRO)
                )
                return
            if acao in ("aplicar", "desvincular"):
                self.stop()
                await self._executar(interaction, acao)
                return
            if acao == "estrutura" and self.modo == "push" and not self.confirmando and self.indice is None:
                marcadas = {self.plano.mudancas[i].identidade for i in self.selecao}
                self.plano = await self.servico.alternar_estrutura(self.plano, self.autor)
                if self.personalizada:
                    self.selecao = {
                        i
                        for i, m in enumerate(self.plano.mudancas)
                        if m.aplicavel and m.identidade in marcadas
                    }
                else:
                    self.selecao = self.plano.selecionadas()
                self.antes_de_limpar.clear()
                self.retiradas.clear()
                self.filtro, self.pagina = "todas", 0
            elif acao == "associar":
                self.retiradas.clear()
                self.antes_de_limpar.clear()
                selecionadas = {self.plano.mudancas[i].identidade for i in self.selecao}
                self.plano = await self.servico.associar(self.plano, self.autor, self.indice, self.par)
                self.selecao = {
                    i
                    for i, m in enumerate(self.plano.mudancas)
                    if m.aplicavel and m.identidade in selecionadas
                }
                self.filtro, self.pagina = "todas", 0
                self.indice = self.pagina_pares = self.par = None
            else:
                self._navegar(acao, valor)
            self.montar()
            self.mensagem = await interaction.edit_original_response(view=self, allowed_mentions=SEM_MENCOES)
        finally:
            self.ocupado = False

    def _topicos_disponiveis(self):
        p = self.plano
        elegiveis = {i for i in p.topicos if p.mudancas[i].automatica}
        return p.ajustar_selecao(self.selecao | elegiveis) & elegiveis

    def _navegar(self, acao, valor):
        if acao in ("limpar", "alternar", "sem_emojis", "sem_topicos", "incluir_topicos", "incluir_canais"):
            self.personalizada = True
        if acao.isdecimal():
            self.indice = int(acao)
            self.pagina_detalhe = 0
        elif acao in ("recuar", "avancar"):
            self.pagina_detalhe += 1 if acao == "avancar" else -1
        elif acao in ("filtrar", "exclusoes"):
            self.filtro = "excluir" if acao == "exclusoes" else valor
            self.pagina = 0
        elif acao in ("anterior", "proxima"):
            self.pagina += 1 if acao == "proxima" else -1
        elif acao in ("menos", "mais"):
            self.pagina_pares += 1 if acao == "mais" else -1
            self.par = None
        elif acao == "escolher":
            self.par = valor
        elif acao == "pares":
            self.pagina_pares = 0
        elif acao in ("marcar_" + self.filtro, "desmarcar_" + self.filtro):
            grupo, novas = self._grupo_selecao()
            marcar = acao.startswith("marcar_")
            if not grupo or marcar and not novas:
                return
            if marcar:
                self.selecao.update(novas)
            else:
                self.selecao.difference_update(grupo)
            self.personalizada = True
            self.antes_de_limpar.clear()
            self.retiradas.clear()
        elif acao == "limpar" and self.modo == "push" and self.selecao:
            self.antes_de_limpar = self.selecao.copy()
            self.selecao.clear()
            self.retiradas.clear()
        elif acao == "desfazer_limpeza" and self.modo == "push" and not self.selecao:
            self.selecao, self.antes_de_limpar = self.antes_de_limpar, set()
        elif acao == "alternar":
            self.antes_de_limpar.clear()
            self.retiradas.clear()
            self.selecao.symmetric_difference_update({self.indice})
            self.indice = None
        elif acao == "sem_emojis":
            sem = {i for i in self.selecao if not emojis.novo(self.plano.mudancas[i])}
            manter = self.plano.ajustar_selecao(sem)
            self.retiradas = self.selecao - manter
            self.selecao = manter
        elif acao == "incluir_canais":
            self.antes_de_limpar.clear()
            self.selecao.update(self.plano.canais_disponiveis(self.selecao))
            self.pagina = 0
        elif acao == "sem_topicos":
            self.selecao.difference_update(self.plano.topicos)
            self.retiradas.clear()
        elif acao == "incluir_topicos":
            self.antes_de_limpar.clear()
            self.selecao.update(self._topicos_disponiveis())
        elif acao == "restaurar":
            self.selecao.update(self.retiradas)
            self.retiradas.clear()
        elif (
            acao == "so_ordem"
            and self.modo == "push"
            and not self.confirmando
            and v.mudancas_de_ordem(self.plano)
        ):
            self.selecao_anterior = self.selecao.copy()
            self.selecao = {self.plano.ordem_cargos}
            self.pagina_detalhe = 0
            self.confirmando = True
        elif acao == "revisar" and self.selecao:
            self.confirmando = True
        elif acao == "voltar":
            if self.selecao_anterior is not None:
                self.selecao = self.selecao_anterior
                self.selecao_anterior = None
            if self.pagina_pares is not None:
                self.pagina_pares = self.par = None
            else:
                self.indice = None
                self.confirmando = False

    async def _executar(self, interaction, acao):
        async def atualizar(vista):
            await interaction.edit_original_response(view=vista, allowed_mentions=SEM_MENCOES)

        if acao == "desvincular" and self.modo == "unlink":
            await self.servico.desvincular(self.plano, self.autor)
            await atualizar(v.cartao("Vínculo removido", "Os dois servidores seguem independentes.", v.VERDE))
        elif acao == "aplicar" and self.modo == "push" and self.confirmando:
            inicio = time.monotonic()
            await atualizar(
                v.cartao(
                    "Acompanhe o push", "O progresso e o botão de cancelar ficam na mensagem do comando."
                )
            )
            selecao = {self.plano.ordem_cargos} if self.selecao_anterior is not None else set(self.selecao)
            lote = await self.servico.aplicar(self.plano, self.autor, selecao, mensagem=self.publica)
            # O resultado público já foi publicado. Só complementar a prévia privada
            # quando o token original ainda estiver válido.
            if time.monotonic() - inicio < 840:
                with contextlib.suppress(discord.HTTPException, OSError):
                    await atualizar(v.resultado(lote, self.plano.destino))
