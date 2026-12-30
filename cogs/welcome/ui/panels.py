from __future__ import annotations

import asyncio
import contextlib
import logging
from copy import deepcopy
from typing import TYPE_CHECKING, Any

import discord

from ..config.defaults import (
    MAX_SPECIAL_RULES,
    MAX_WELCOME_VARIANTS,
    MEDIA_MODE_LABELS,
    RENDER_MODE_LABELS,
    STYLE_LABELS,
    VARIABLE_HELP,
    WEBHOOK_AVATAR_LABELS,
    WEBHOOK_NAME_LABELS,
    WELCOME_RECENT_ACCOUNT_GUILD_ID,
    WELCOME_RECENT_ACCOUNT_WARNING_KEY,
)
from ..core.helpers import (
    _channel_mention,
    _color_from_hex,
    _make_notice_view,
    _role_list,
    _safe_webhook_name,
    _trim,
)
from .controls import (
    _BackButton,
    _ChannelActionSelect,
    _ChannelButton,
    _ChannelSelect,
    _CloseButton,
    _DmActionSelect,
    _DmRenderModeSelect,
    _EditTextButton,
    _LeaveSelect,
    _MainSelect,
    _MessageActionSelect,
    _PresetSelect,
    _PreviewButton,
    _RenderModeSelect,
    _RoleActionSelect,
    _RoleSelect,
    _SpecialInviteChannelSelect,
    _SpecialInviterSelect,
    _SpecialMainSelect,
    _SpecialRuleActionSelect,
    _SpecialRuleChannelActionSelect,
    _SpecialRuleChannelSelect,
    _SpecialRuleListSelect,
    _SpecialRuleModeSelect,
    _SpecialRuleRoleSelect,
    _ToggleButton,
    _VariantActionSelect,
    _VariantEditActionSelect,
    _VariantListSelect,
    _VisualActionSelect,
    _WebhookActionSelect,
    _WebhookExistingSelect,
)

if TYPE_CHECKING:
    from ..cog import WelcomeCog

log = logging.getLogger(__name__)


class WelcomeAdminView(discord.ui.LayoutView):
    def __init__(self, cog: WelcomeCog, *, owner_id: int, guild_id: int, config: dict[str, Any]):
        super().__init__(timeout=900)
        self.cog = cog
        self.owner_id = int(owner_id)
        self.guild_id = int(guild_id)
        self.config = cog._normalize_config(config)
        self.screen = "home"
        self.screen_history: list[str] = []
        self.notice = ""
        self.message: discord.Message | None = None
        self.command_message: discord.Message | None = None
        self._preview_member: discord.Member | None = None
        self.webhook_choices: list[dict[str, Any]] = []
        self.selected_rule_id = ""
        self.selected_variant_id = ""
        self._rebuild()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if int(getattr(interaction.user, "id", 0) or 0) != self.owner_id:
            try:
                await interaction.response.send_message(
                    view=_make_notice_view("Painel em uso", "Só quem abriu este painel pode usá-lo. Digite o comando para abrir o seu.", ok=False),
                    ephemeral=True,
                )
            except discord.HTTPException:
                pass
            return False
        if not self.cog._can_manage(interaction.user):
            try:
                await interaction.response.send_message(
                    view=_make_notice_view("Sem permissão", "Você precisa da permissão **Gerenciar servidor**.", ok=False),
                    ephemeral=True,
                )
            except discord.HTTPException:
                pass
            return False
        return True

    def go_to(self, screen: str, *, remember: bool = True):
        if remember and self.screen != screen:
            self.screen_history.append(self.screen)
        self.screen = screen

    def go_back(self, notice: str = ""):
        self.screen = self.screen_history.pop() if self.screen_history else "home"
        self.notice = notice

    async def save_config(self, cfg: dict[str, Any], notice: str) -> bool:
        try:
            saved = await self.cog._save_config(self.guild_id, cfg)
        except Exception:
            log.exception("falha ao salvar boas-vindas guild=%s", self.guild_id)
            saved = False
        if not saved:
            self.notice = "Não consegui salvar. Tente de novo em alguns segundos."
            return False
        self.config = await self.cog._get_config(self.guild_id)
        self.notice = notice
        return True

    async def load_webhooks(self, guild: discord.Guild | None):
        self.webhook_choices = await self.cog._list_channel_webhooks(guild, self.config)

    async def send_preview(self, interaction: discord.Interaction, *, dm: bool = False, variant_id: str = ""):
        member = interaction.user if isinstance(interaction.user, discord.Member) else None
        try:
            if not interaction.response.is_done():
                await interaction.response.defer(ephemeral=True, thinking=True)
        except discord.NotFound:
            log.warning("preview de boas-vindas ignorado: interação expirou antes do defer")
            return
        except (discord.HTTPException, discord.InteractionResponded) as exc:
            log.warning("não consegui responder ao preview de boas-vindas a tempo: %r", exc)
            return

        cfg = self.config
        if not dm:
            if variant_id:
                cfg = self.cog._apply_variant(cfg, self.cog._find_variant(cfg, variant_id))
            else:
                cfg = self.cog._apply_variant(cfg, self.cog._pick_variant(cfg))
            if self.guild_id == WELCOME_RECENT_ACCOUNT_GUILD_ID:
                cfg = dict(cfg)
                cfg[WELCOME_RECENT_ACCOUNT_WARNING_KEY] = "preview"
        cfg = await self.cog._with_dynamic_colors(cfg, member=member)
        mode = str(cfg.get("dm_render_mode") if dm else cfg.get("render_mode") or "components_v2")
        try:
            cfg = await self.cog._prepare_decorative_emojis(cfg, member=member, mode=mode, dm=dm, invite_info=None, preview=True)
        except Exception:
            log.exception("falha ao preparar emojis da prévia de boas-vindas")
        prepared_emoji_ids = self.cog._temp_emoji_ids_from_config(cfg)
        published = False
        try:
            try:
                cfg, files = await self.cog._prepare_dynamic_media(cfg, member=member, mode=mode, dm=dm)
            except Exception:
                log.exception("falha ao preparar a imagem da prévia de boas-vindas")
                cfg, files = self.cog._drop_dynamic_star_media(cfg, mode=mode), []
            allowed = discord.AllowedMentions.none()
            if mode == "embed":
                content, embed = self.cog._make_embed_payload(cfg, member=member, guild_id=self.guild_id, dm=dm)
                kwargs: dict[str, Any] = {"embed": embed, "ephemeral": True, "allowed_mentions": allowed}
                if content:
                    kwargs["content"] = content
                if files:
                    kwargs["files"] = files
                await interaction.followup.send(**kwargs)
                published = True
                return
            if mode == "normal":
                content = self.cog._make_normal_content(cfg, member=member, guild_id=self.guild_id, dm=dm)
                await interaction.followup.send(content=content, ephemeral=True, allowed_mentions=allowed)
                published = True
                return
            view = self.cog._make_components_view(cfg, member=member, guild_id=self.guild_id, dm=dm)
            kwargs: dict[str, Any] = {"view": view, "ephemeral": True, "allowed_mentions": allowed}
            if files:
                kwargs["files"] = files
            await interaction.followup.send(**kwargs)
            published = True
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("falha ao enviar preview de boas-vindas")
            with contextlib.suppress(Exception):
                await interaction.followup.send(
                    view=_make_notice_view("Não consegui mostrar a prévia", "Tente de novo em alguns segundos.", ok=False),
                    ephemeral=True,
                )
        finally:
            if not published and prepared_emoji_ids:
                with contextlib.suppress(Exception):
                    await asyncio.shield(self.cog._discard_temp_emojis(prepared_emoji_ids, reason="preview_failed"))

    async def update_rule(self, rule_id: str, updates: dict[str, Any], notice: str) -> bool:
        cfg = deepcopy(self.config)
        rules = list(cfg.get("special_rules") or [])
        for idx, rule in enumerate(rules):
            if str(rule.get("id")) == str(rule_id):
                merged = deepcopy(rule)
                for key, value in updates.items():
                    if isinstance(value, dict) and isinstance(merged.get(key), dict):
                        nested = dict(merged.get(key) or {})
                        nested.update(value)
                        merged[key] = nested
                    else:
                        merged[key] = value
                rules[idx] = self.cog._normalize_rule(merged)
                cfg["special_rules"] = rules
                ok = await self.save_config(cfg, notice)
                self.selected_rule_id = str(rule_id)
                return ok
        self.notice = "Essa regra não existe mais."
        return False

    async def update_selected_rule(self, updates: dict[str, Any], notice: str) -> bool:
        return await self.update_rule(self.selected_rule_id, updates, notice)

    async def update_variant(self, variant_id: str, updates: dict[str, Any], notice: str) -> bool:
        cfg = deepcopy(self.config)
        variants = [self.cog._normalize_variant(v) for v in cfg.get("variants") or []]
        for idx, variant in enumerate(variants):
            if str(variant.get("id")) == str(variant_id):
                merged = deepcopy(variant)
                for key, value in updates.items():
                    if isinstance(value, dict) and isinstance(merged.get(key), dict):
                        nested = dict(merged.get(key) or {})
                        nested.update(value)
                        merged[key] = nested
                    else:
                        merged[key] = value
                variants[idx] = self.cog._normalize_variant(merged)
                cfg["variants"] = variants[:MAX_WELCOME_VARIANTS]
                ok = await self.save_config(cfg, notice)
                self.selected_variant_id = str(variant_id)
                return ok
        self.notice = "Essa variação não existe mais."
        return False

    def _rebuild(self, *, member: discord.Member | None = None):
        if member is not None:
            self._preview_member = member
        self.clear_items()
        builders = {
            "home": self._build_home,
            "message": self._build_message,
            "presets": self._build_presets,
            "variants": self._build_variants,
            "variant_detail": self._build_variant_detail,
            "mode": self._build_mode,
            "channel": self._build_channel,
            "webhook": self._build_webhook,
            "webhook_existing": self._build_webhook_existing,
            "dm": self._build_dm,
            "dm_mode": self._build_dm_mode,
            "dm_preview": self._build_dm_preview,
            "roles": self._build_roles,
            "visual": self._build_visual,
            "variables": self._build_variables,
            "special": self._build_special,
            "special_list": self._build_special_list,
            "special_create_inviter": self._build_special_create_inviter,
            "special_create_channel": self._build_special_create_channel,
            "special_rule": self._build_special_rule,
            "special_rule_mode": self._build_special_rule_mode,
            "special_rule_channel": self._build_special_rule_channel,
            "special_rule_roles": self._build_special_rule_roles,
            "leave": self._build_leave,
            "preview": self._build_preview,
        }
        builder = builders.get(self.screen)
        if builder is None:
            self.screen = "home"
            builder = self._build_home
        builder()

    def _build_home(self):
        channel = self.config["channel_id"]
        enabled = self.config["enabled"]
        lines = ["## Boas-vindas"]
        if channel:
            status = "Ativas" if enabled else "Pausadas"
            lines.append(f"**{status}** em {_channel_mention(channel)}")
        elif enabled:
            lines.append("As boas-vindas estão **ativas**. Escolha o canal para enviar as mensagens.")
        else:
            lines.append("Onde você quer receber os novos membros?\n-# Você decide quando ativar o envio.")
        if channel and not enabled:
            extras = []
            if self.config["dm_enabled"]:
                extras.append("enviar a mensagem privada")
            if self.config["auto_role_ids"]:
                extras.append("entregar os cargos")
            if extras:
                lines.append("Ao ativar, também vou " + " e ".join(extras) + ".")
        if any(v["enabled"] for v in self.config["variants"]):
            lines.append("A prévia mostra uma das variações ativas.")
        if self.notice:
            lines.extend(["", self.notice])

        rows: list[discord.ui.Item[Any]] = [discord.ui.TextDisplay("\n".join(lines))]
        if channel:
            rows.append(discord.ui.ActionRow(_ToggleButton(self), _ChannelButton(self)))
        else:
            rows.append(discord.ui.ActionRow(_ChannelSelect(self)))
            if enabled:
                rows.append(discord.ui.ActionRow(_ToggleButton(self)))
        rows.append(discord.ui.ActionRow(_EditTextButton(self), _PreviewButton(self), _CloseButton(self)))
        rows.append(discord.ui.ActionRow(_MainSelect(self)))
        self.add_item(discord.ui.Container(*rows, accent_color=_color_from_hex(self.config["accent_color"])))

    def _build_message(self):
        mode = self.config["render_mode"]
        public = self.config["public"]
        title, body = public["title"], public["body"]
        footer = public["footer"] if mode == "components_v2" else ""
        color = self.config["accent_color"]
        lines = [f"## Mensagem do canal · {RENDER_MODE_LABELS[mode]}"]
        if mode == "embed":
            embed = self.config["embed"]
            title = embed["title"]
            body = embed["description"] or body
            footer = embed["footer_text"]
            color = embed["color"] or color
            if embed["content"]:
                lines.append(_trim(embed["content"], 300))
        if title:
            lines.append(f"**{title}**")
        lines.append(_trim(body, 900))
        if footer:
            lines.append(_trim(footer, 250))
        if any(v["enabled"] for v in self.config["variants"]):
            lines.extend(["", "Há variações ativas. A prévia mostra uma delas por sorteio."])
        if self.notice:
            lines.extend(["", self.notice])
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay("\n".join(lines)),
            discord.ui.ActionRow(_EditTextButton(self), _PreviewButton(self), _BackButton(self)),
            discord.ui.ActionRow(_MessageActionSelect(self)),
            accent_color=_color_from_hex(color),
        ))

    def _build_variants(self):
        variants = [self.cog._normalize_variant(v) for v in self.config.get("variants") or []]
        percentages = self.cog._variant_percentages(variants)
        lines = [
            "## Variações da mensagem",
            "Sorteio uma mensagem a cada entrada. Uma versão com peso 2 tem o dobro da chance de uma com peso 1.",
            "",
            f"Variações: {len(variants)}/{MAX_WELCOME_VARIANTS}",
        ]
        if variants:
            lines.append("")
            for idx, variant in enumerate(variants, start=1):
                vid = str(variant.get("id"))
                if bool(variant.get("enabled", True)):
                    chance = percentages.get(vid, 0.0)
                    status = f"{chance:.0f}% aprox."
                else:
                    status = "pausada"
                lines.append(f"**{idx}. {variant.get('name') or 'Variação'}** · peso {int(variant.get('weight') or 1)} · {status}")
        else:
            lines.extend(["", "Por enquanto, todos recebem a mesma mensagem."])
        if self.notice:
            lines.extend(["", self.notice])
        rows: list[discord.ui.Item[Any]] = [discord.ui.TextDisplay(_trim("\n".join(lines))), discord.ui.Separator()]
        if variants:
            rows.append(discord.ui.ActionRow(_VariantListSelect(self)))
        rows.append(discord.ui.ActionRow(_VariantActionSelect(self)))
        rows.append(discord.ui.ActionRow(_BackButton(self)))
        self.add_item(discord.ui.Container(*rows, accent_color=_color_from_hex(self.config.get("accent_color"))))

    def _build_variant_detail(self):
        variant = self.cog._find_variant(self.config, self.selected_variant_id)
        if variant is None:
            self.screen = "variants"
            self._build_variants()
            return
        lines = [f"## {variant['name']}"]
        if variant["enabled"]:
            chances = self.cog._variant_percentages(self.config["variants"])
            chance = f"{chances[variant['id']]:.1f}".removesuffix(".0").replace(".", ",")
            lines.append(f"**Ativa** · Peso {variant['weight']} · {chance}% de chance")
        else:
            lines.append("**Pausada** · Esta versão fica fora do sorteio.")
        if self.config["render_mode"] == "embed":
            embed = variant["embed"]
            body = embed["description"] or embed["content"]
        else:
            body = variant["public"]["body"]
        lines.extend(["", _trim(body, 350) if body else "Usa o texto padrão."])
        if variant["style"] != "inherit":
            lines.append(f"**Estilo**  {STYLE_LABELS[variant['style']]}")
        if variant["accent_color_mode"] == "member_avatar":
            lines.append("A cor combina com a foto de quem entra.")
        elif variant["accent_color"]:
            lines.append(f"**Cor**  `{variant['accent_color']}`")
        if variant["media_url"]:
            lines.append("Esta versão tem uma imagem própria.")
        if self.notice:
            lines.extend(["", self.notice])
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay(_trim("\n".join(lines))),
            discord.ui.Separator(),
            discord.ui.ActionRow(_VariantEditActionSelect(self)),
            discord.ui.ActionRow(_PreviewButton(self, variant_id=self.selected_variant_id), _BackButton(self)),
            accent_color=_color_from_hex(variant.get("accent_color") or self.config.get("accent_color")),
        ))

    def _build_presets(self):
        lines = ["## Modelos prontos", "O modelo escolhido substitui o texto atual. Você pode editá-lo depois."]
        if self.notice:
            lines.extend(["", self.notice])
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay("\n".join(lines)),
            discord.ui.Separator(),
            discord.ui.ActionRow(_PresetSelect(self)),
            discord.ui.ActionRow(_BackButton(self)),
            accent_color=_color_from_hex(self.config.get("accent_color")),
        ))

    def _build_mode(self):
        mode = str(self.config.get("render_mode") or "components_v2")
        lines = [
            "## Formato da mensagem",
            "Escolha como a mensagem pública deve aparecer.",
            "",
            f"**Atual**\n{RENDER_MODE_LABELS.get(mode, 'Cartão')}",
            "",
            "Cada formato guarda seus próprios ajustes.",
        ]
        if self.notice:
            lines.extend(["", self.notice])
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay(_trim("\n".join(lines))),
            discord.ui.Separator(),
            discord.ui.ActionRow(_RenderModeSelect(self)),
            discord.ui.ActionRow(_PreviewButton(self), _BackButton(self)),
            accent_color=_color_from_hex(self.config.get("accent_color")),
        ))

    def _build_channel(self):
        lines = ["## Trocar canal", f"O canal atual é {_channel_mention(self.config['channel_id'])}."]
        if self.notice:
            lines.extend(["", self.notice])
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay("\n".join(lines)),
            discord.ui.ActionRow(_ChannelSelect(self)),
            discord.ui.ActionRow(_ChannelActionSelect(self)),
            discord.ui.ActionRow(_BackButton(self)),
            accent_color=_color_from_hex(self.config["accent_color"]),
        ))

    def _build_webhook(self):
        webhook = dict(self.config.get("webhook") or {})
        lines = [
            "## Nome e foto de quem envia",
            "Use um webhook para enviar a mensagem com outro nome e outra foto.",
            "",
            "**Envio por webhook**" if webhook.get("enabled") else "**Envio pelo bot**",
            f"{WEBHOOK_NAME_LABELS.get(str(webhook.get('name_mode') or 'fixed'), 'Nome personalizado')} · {_safe_webhook_name(webhook.get('name'))}",
            f"{WEBHOOK_AVATAR_LABELS.get(str(webhook.get('avatar_mode') or 'server'), 'Avatar do servidor')}",
        ]
        if self.notice:
            lines.extend(["", self.notice])
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay(_trim("\n".join(lines))),
            discord.ui.Separator(),
            discord.ui.ActionRow(_WebhookActionSelect(self)),
            discord.ui.ActionRow(_BackButton(self)),
            accent_color=_color_from_hex(self.config.get("accent_color")),
        ))

    def _build_webhook_existing(self):
        lines = ["# 📌 Webhooks encontrados", "Escolha um webhook para usar nas boas-vindas."]
        if not self.webhook_choices:
            lines.append("\nNão encontrei webhooks no canal salvo.")
        if self.notice:
            lines.extend(["", self.notice])
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay("\n".join(lines)),
            discord.ui.Separator(),
            discord.ui.ActionRow(_WebhookExistingSelect(self)),
            discord.ui.ActionRow(_BackButton(self)),
            accent_color=_color_from_hex(self.config.get("accent_color")),
        ))

    def _build_dm(self):
        mode = self.config["dm_render_mode"]
        status = "Ativada" if self.config["dm_enabled"] else "Desativada"
        lines = ["## Mensagem privada", f"**{status}** · {RENDER_MODE_LABELS[mode]}"]
        if self.config["dm_enabled"] and not self.config["enabled"]:
            lines.append("O envio começa quando você ativar as boas-vindas.")
        lines.append("Só você vê a prévia.")
        if self.notice:
            lines.extend(["", self.notice])
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay("\n".join(lines)),
            discord.ui.ActionRow(_DmActionSelect(self)),
            discord.ui.ActionRow(_PreviewButton(self, dm=True), _BackButton(self)),
            accent_color=_color_from_hex(self.config["accent_color"]),
        ))

    def _build_dm_mode(self):
        mode = str(self.config.get("dm_render_mode") or self.config.get("render_mode") or "components_v2")
        lines = ["## Formato da mensagem privada", "Escolha como a mensagem deve aparecer.", "", f"**Atual**\n{RENDER_MODE_LABELS.get(mode, 'Cartão')}"]
        if self.notice:
            lines.extend(["", self.notice])
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay("\n".join(lines)),
            discord.ui.Separator(),
            discord.ui.ActionRow(_DmRenderModeSelect(self)),
            discord.ui.ActionRow(_BackButton(self)),
            accent_color=_color_from_hex(self.config.get("accent_color")),
        ))

    def _build_dm_preview(self):
        member = self._preview_member
        self.add_item(discord.ui.Container(discord.ui.TextDisplay("## Prévia da mensagem privada\nFicaria assim no privado."), accent_color=_color_from_hex(self.config.get("accent_color"))))
        self.cog._append_render_preview(self, self.config, member=member, guild_id=self.guild_id, dm=True)
        self.add_item(discord.ui.ActionRow(_BackButton(self)))

    def _build_roles(self):
        role_ids = [int(r) for r in self.config.get("auto_role_ids") or []]
        lines = ["## Cargos automáticos", "Com as boas-vindas ativas, quem entrar recebe estes cargos.", "", f"**Cargos atuais**\n{_role_list(self.cog.bot.get_guild(self.guild_id), role_ids)}"]
        if self.notice:
            lines.extend(["", self.notice])
        rows: list[discord.ui.Item[Any]] = [discord.ui.TextDisplay("\n".join(lines)), discord.ui.Separator(), discord.ui.ActionRow(_RoleSelect(self))]
        if role_ids:
            rows.append(discord.ui.ActionRow(_RoleActionSelect(self)))
        rows.append(discord.ui.ActionRow(_BackButton(self)))
        self.add_item(discord.ui.Container(*rows, accent_color=_color_from_hex(self.config.get("accent_color"))))

    def _build_visual(self):
        cfg = self.config
        lines = ["## Aparência da mensagem"]
        if cfg["render_mode"] == "components_v2":
            lines.append(f"**Estilo**  {STYLE_LABELS[cfg['style']]}")
            if cfg["media_mode"] != "custom":
                lines.append(MEDIA_MODE_LABELS[cfg["media_mode"]])
            elif cfg["media_url"]:
                lines.append("Imagem salva.")
        color = "Combina com a foto de quem entra" if cfg["accent_color_mode"] == "member_avatar" else f"`{cfg['accent_color']}`"
        lines.append(f"**Cor**  {color}")
        if cfg["decorative_emoji_enabled"]:
            limit = self.cog._decorative_emoji_limit_for_guild_id(self.guild_id)
            lines.append(f"Até {limit} emojis acompanham a cor da mensagem.")
        else:
            lines.append("Os emojis mantêm as cores originais.")
        if self.notice:
            lines.extend(["", self.notice])
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay("\n".join(lines)),
            discord.ui.Separator(),
            discord.ui.ActionRow(_VisualActionSelect(self)),
            discord.ui.ActionRow(_PreviewButton(self), _BackButton(self)),
            accent_color=_color_from_hex(self.config.get("accent_color")),
        ))

    def _build_variables(self):
        lines = ["## Variáveis", "Se você escrever `Oi, {membro}!`, a Ana vai ler **Oi, Ana!**", ""]
        for name, description in VARIABLE_HELP.items():
            lines.append(f"`{{{name}}}`  {description}")
        lines.extend(["", "Para descobrir o convite usado, preciso conseguir ver os convites do servidor. Se não der, a mensagem sai normal."])
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay(_trim("\n".join(lines))),
            discord.ui.Separator(),
            discord.ui.ActionRow(_BackButton(self)),
            accent_color=_color_from_hex(self.config.get("accent_color")),
        ))

    def _build_special(self):
        rules = list(self.config.get("special_rules") or [])
        lines = [
            f"## Regras por convite · {len(rules)}/{MAX_SPECIAL_RULES}",
            "",
            "Primeiro verifico o código do convite, depois quem convidou e, por último, o canal.",
        ]
        if self.notice:
            lines.extend(["", self.notice])
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay(_trim("\n".join(lines))),
            discord.ui.Separator(),
            discord.ui.ActionRow(_SpecialMainSelect(self)),
            discord.ui.ActionRow(_BackButton(self)),
            accent_color=_color_from_hex(self.config.get("accent_color")),
        ))

    def _build_special_list(self):
        rules = list(self.config.get("special_rules") or [])
        lines = ["## Regras por convite", "Escolha uma regra para editar."]
        if self.notice:
            lines.extend(["", self.notice])
        rows = [discord.ui.TextDisplay("\n".join(lines)), discord.ui.Separator()]
        if rules:
            rows.append(discord.ui.ActionRow(_SpecialRuleListSelect(self)))
        rows.append(discord.ui.ActionRow(_BackButton(self)))
        self.add_item(discord.ui.Container(*rows, accent_color=_color_from_hex(self.config.get("accent_color"))))

    def _build_special_create_inviter(self):
        lines = ["## Quem convidou", "Esta regra vale para os convites dessa pessoa."]
        if self.notice:
            lines.extend(["", self.notice])
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay("\n".join(lines)),
            discord.ui.Separator(),
            discord.ui.ActionRow(_SpecialInviterSelect(self)),
            discord.ui.ActionRow(_BackButton(self)),
            accent_color=_color_from_hex(self.config.get("accent_color")),
        ))

    def _build_special_create_channel(self):
        lines = ["## Canal do convite", "Esta regra vale para os convites desse canal."]
        if self.notice:
            lines.extend(["", self.notice])
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay("\n".join(lines)),
            discord.ui.Separator(),
            discord.ui.ActionRow(_SpecialInviteChannelSelect(self)),
            discord.ui.ActionRow(_BackButton(self)),
            accent_color=_color_from_hex(self.config.get("accent_color")),
        ))

    def _build_special_rule(self):
        rule = self.cog._find_rule(self.config, self.selected_rule_id)
        if not rule:
            self.screen = "special"
            self.notice = "Essa regra não existe mais."
            self._build_special()
            return
        mode = RENDER_MODE_LABELS.get(rule["render_mode"], "Padrão")
        channel = _channel_mention(rule["channel_id"]) if rule["channel_id"] else "Padrão"
        status = "Ativa" if rule["enabled"] else "Pausada"
        lines = [
            f"## {rule['name']}",
            f"**{status}** · {self.cog._rule_match_summary(rule)}",
            f"**Formato**  {mode}",
            f"**Canal**  {channel}",
            f"**Cargos extras**  {len(rule['auto_role_ids'])}",
            "Texto próprio" if any(rule["public"].values()) else "Usa o texto padrão",
        ]
        if self.notice:
            lines.extend(["", self.notice])
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay(_trim("\n".join(lines))),
            discord.ui.Separator(),
            discord.ui.ActionRow(_SpecialRuleActionSelect(self, rule)),
            discord.ui.ActionRow(_BackButton(self)),
            accent_color=_color_from_hex(rule.get("accent_color") or self.config.get("accent_color")),
        ))

    def _build_special_rule_mode(self):
        rule = self.cog._find_rule(self.config, self.selected_rule_id)
        if not rule:
            self.screen = "special"
            self._build_special()
            return
        lines = ["## Formato da mensagem", "Este formato vale só para esta regra."]
        if self.notice:
            lines.extend(["", self.notice])
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay("\n".join(lines)),
            discord.ui.Separator(),
            discord.ui.ActionRow(_SpecialRuleModeSelect(self, rule)),
            discord.ui.ActionRow(_BackButton(self)),
            accent_color=_color_from_hex(rule.get("accent_color") or self.config.get("accent_color")),
        ))

    def _build_special_rule_channel(self):
        rule = self.cog._find_rule(self.config, self.selected_rule_id) or {}
        lines = ["## Canal da regra", "Escolha outro canal só para essa regra.", "", f"**Atual**\n{_channel_mention(rule.get('channel_id')) if int(rule.get('channel_id') or 0) else 'usar canal padrão'}"]
        if self.notice:
            lines.extend(["", self.notice])
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay("\n".join(lines)),
            discord.ui.Separator(),
            discord.ui.ActionRow(_SpecialRuleChannelSelect(self)),
            discord.ui.ActionRow(_SpecialRuleChannelActionSelect(self)),
            discord.ui.ActionRow(_BackButton(self)),
            accent_color=_color_from_hex(rule.get("accent_color") or self.config.get("accent_color")),
        ))

    def _build_special_rule_roles(self):
        rule = self.cog._find_rule(self.config, self.selected_rule_id) or {}
        role_ids = [int(r) for r in rule.get("auto_role_ids") or []]
        lines = ["## Cargos extras", "Esses cargos entram junto com os cargos padrão.", "", f"**Atuais**\n{_role_list(self.cog.bot.get_guild(self.guild_id), role_ids)}"]
        if self.notice:
            lines.extend(["", self.notice])
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay("\n".join(lines)),
            discord.ui.Separator(),
            discord.ui.ActionRow(_SpecialRuleRoleSelect(self)),
            discord.ui.ActionRow(_BackButton(self)),
            accent_color=_color_from_hex(rule.get("accent_color") or self.config.get("accent_color")),
        ))

    def _build_leave(self):
        lines = ["## Quando alguém sair", "O que faço com a mensagem de boas-vindas no canal?"]
        if self.notice:
            lines.extend(["", self.notice])
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay("\n".join(lines)),
            discord.ui.ActionRow(_LeaveSelect(self)),
            discord.ui.ActionRow(_BackButton(self)),
            accent_color=_color_from_hex(self.config["accent_color"]),
        ))

    def _build_preview(self):
        member = self._preview_member
        lines = ["## Prévia", self.notice or "Ficaria assim quando alguém entrar."]
        self.add_item(discord.ui.Container(discord.ui.TextDisplay("\n".join(lines)), accent_color=_color_from_hex(self.config.get("accent_color"))))
        self.cog._append_render_preview(self, self.config, member=member, guild_id=self.guild_id, dm=False)
        self.add_item(discord.ui.ActionRow(_BackButton(self)))
