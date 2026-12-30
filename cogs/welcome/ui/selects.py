from __future__ import annotations

from copy import deepcopy
from typing import TYPE_CHECKING, Any

import discord

from ..config.defaults import (
    DEFAULT_DM,
    DEFAULT_PUBLIC,
    MAX_AUTO_ROLES,
    MAX_SPECIAL_RULES,
    MAX_WELCOME_VARIANTS,
    PRESETS,
    RENDER_MODE_DESCRIPTIONS,
    RENDER_MODE_LABELS,
    STYLE_LABELS,
    WEBHOOK_NAME_LABELS,
)
from ..core.helpers import _advanced_modal_supported, _make_notice_view
from .modals import (
    SpecialInviteRuleModal,
    SpecialRuleCreateModal,
    SpecialRuleTextModal,
    SpecialRuleVisualModal,
    SpecialRuleWebhookModal,
    WelcomeDecorativeEmojiModal,
    WelcomeDmModal,
    WelcomeDmOptionsModal,
    WelcomeEmbedAuthorModal,
    WelcomeEmbedContentModal,
    WelcomeEmbedFooterModal,
    WelcomeEmbedImagesModal,
    WelcomeModeModal,
    WelcomeVariantContentModal,
    WelcomeVariantCreateModal,
    WelcomeVariantSettingsModal,
    WelcomeVariantVisualModal,
    WelcomeVisualModal,
    WelcomeWebhookAppearanceModal,
    WelcomeWebhookSetupModal,
)

if TYPE_CHECKING:
    from .panels import WelcomeAdminView


class _MainSelect(discord.ui.Select):
    def __init__(self, panel: WelcomeAdminView):
        self.panel = panel
        options = [
            discord.SelectOption(label="Mensagem do canal", value="message", description="Formato, aparência, variáveis, modelos e variações"),
            discord.SelectOption(label="Mensagem privada", value="dm", description="Enviar outra mensagem no privado"),
            discord.SelectOption(label="Cargos automáticos", value="roles", description="Escolher os cargos de quem entrar"),
            discord.SelectOption(label="Regras por convite", value="special", description="Mudar as boas-vindas conforme o convite"),
            discord.SelectOption(label="Nome e foto de quem envia", value="webhook", description="Usar um webhook no lugar do bot"),
            discord.SelectOption(label="Quando alguém sair", value="leave", description="Manter ou apagar a mensagem do canal"),
        ]
        super().__init__(placeholder="Mais opções", options=options)

    async def callback(self, interaction: discord.Interaction):
        self.panel.notice = ""
        self.panel.go_to(self.values[0])
        self.panel._rebuild()
        await interaction.response.edit_message(view=self.panel)


class _MessageActionSelect(discord.ui.Select):
    def __init__(self, panel: WelcomeAdminView):
        self.panel = panel
        mode = panel.config["render_mode"]
        options = [
            discord.SelectOption(label="Mudar formato", value="change_mode", description="Cartão, embed ou só texto"),
            discord.SelectOption(label="Aparência", value="visual", description="Estilo, cor, imagem e emojis"),
        ]
        if mode == "embed":
            options.extend([
                discord.SelectOption(label="Texto acima do embed", value="embed_content"),
                discord.SelectOption(label="Autor", value="embed_author", description="Nome, ícone e link"),
                discord.SelectOption(label="Imagens", value="embed_images", description="Miniatura e imagem principal"),
                discord.SelectOption(label="Rodapé", value="embed_footer", description="Texto e ícone no final da mensagem"),
            ])
        options.extend([
            discord.SelectOption(label="Variáveis", value="variables", description="Inserir o nome da pessoa, do servidor e outros dados"),
            discord.SelectOption(label="Modelos prontos", value="presets", description="Escolher um texto para usar como base"),
            discord.SelectOption(label="Variações", value="variants", description="Sortear uma mensagem a cada entrada"),
        ])
        if mode != "embed":
            options.append(discord.SelectOption(label="Restaurar texto padrão", value="restore"))
        super().__init__(placeholder="Personalizar mensagem", options=options)

    async def callback(self, interaction: discord.Interaction):
        action = self.values[0]
        modals = {
            "change_mode": WelcomeModeModal,
            "embed_content": WelcomeEmbedContentModal,
            "embed_author": WelcomeEmbedAuthorModal,
            "embed_images": WelcomeEmbedImagesModal,
            "embed_footer": WelcomeEmbedFooterModal,
        }
        if action in modals:
            await interaction.response.send_modal(modals[action](self.panel))
            return
        if action == "restore":
            cfg = {**self.panel.config, "public": dict(DEFAULT_PUBLIC)}
            await self.panel.save_config(cfg, "Texto padrão restaurado.")
        else:
            self.panel.notice = ""
            self.panel.go_to(action)
        self.panel._rebuild()
        await interaction.response.edit_message(view=self.panel)


class _PresetSelect(discord.ui.Select):
    def __init__(self, panel: WelcomeAdminView):
        self.panel = panel
        options = []
        for key, preset in PRESETS.items():
            options.append(discord.SelectOption(
                label=str(preset["label"]),
                value=key,
                emoji=str(preset["emoji"]),
                description=str(preset["body"])[:100],
            ))
        super().__init__(placeholder="Escolha um modelo", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        key = str(self.values[0])
        preset = PRESETS.get(key)
        if preset is None:
            await interaction.response.send_message(
                view=_make_notice_view("Modelo indisponível", "Escolha uma opção da lista.", ok=False),
                ephemeral=True,
            )
            return
        cfg = deepcopy(self.panel.config)
        cfg["public"] = {
            "title": str(preset.get("title") or DEFAULT_PUBLIC["title"]),
            "body": str(preset.get("body") or DEFAULT_PUBLIC["body"]),
            "footer": str(preset.get("footer") or ""),
        }
        if cfg["render_mode"] == "embed":
            cfg["embed"].update(
                title=cfg["public"]["title"],
                description=cfg["public"]["body"],
                footer_text=cfg["public"]["footer"],
            )
        if await self.panel.save_config(cfg, ""):
            self.panel.go_back(f"Modelo **{preset['label']}** aplicado.")
        self.panel._rebuild()
        await interaction.response.edit_message(view=self.panel)


class _RenderModeSelect(discord.ui.Select):
    def __init__(self, panel: WelcomeAdminView):
        self.panel = panel
        current = str(panel.config.get("render_mode") or "components_v2")
        options = [
            discord.SelectOption(label=label, value=key, emoji=("✨" if key == "components_v2" else "🧾" if key == "embed" else "💬"), description=RENDER_MODE_DESCRIPTIONS[key], default=current == key)
            for key, label in RENDER_MODE_LABELS.items()
        ]
        super().__init__(placeholder="Escolha o modo da mensagem pública", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        mode = str(self.values[0])
        cfg = self.panel.cog._switch_public_mode(self.panel.config, mode)
        await self.panel.save_config(cfg, f"Modo ajustado para **{RENDER_MODE_LABELS.get(mode, 'Cartão')}**.")
        self.panel._rebuild(member=interaction.user if isinstance(interaction.user, discord.Member) else None)
        await interaction.response.edit_message(view=self.panel)


class _ModeActionSelect(discord.ui.Select):
    def __init__(self, panel: WelcomeAdminView):
        self.panel = panel
        options = [discord.SelectOption(label="Voltar ao início", value="home", emoji="↩️")]
        super().__init__(placeholder="Mais opções do modo", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        self.panel.screen = "home"
        self.panel._rebuild(member=interaction.user if isinstance(interaction.user, discord.Member) else None)
        await interaction.response.edit_message(view=self.panel)


class _ChannelSelect(discord.ui.ChannelSelect):
    def __init__(self, panel: WelcomeAdminView):
        self.panel = panel
        super().__init__(
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            placeholder="Escolha um canal de texto",
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction):
        selected = self.values[0] if self.values else None
        channel = await self.panel.cog._resolve_text_channel(interaction.guild, selected)
        if channel is None:
            await interaction.response.send_message(
                view=_make_notice_view("Canal inválido", "Escolha um canal de texto.", ok=False),
                ephemeral=True,
            )
            return
        missing = self.panel.cog._missing_channel_permissions(channel)
        if missing:
            await interaction.response.send_message(
                view=_make_notice_view("Não consigo usar esse canal", missing, ok=False),
                ephemeral=True,
            )
            return
        cfg = deepcopy(self.panel.config)
        cfg["channel_id"] = int(channel.id)
        if await self.panel.save_config(cfg, "") and self.panel.screen == "channel":
            self.panel.go_back()
        self.panel._rebuild()
        await interaction.response.edit_message(view=self.panel)


class _ChannelActionSelect(discord.ui.Select):
    def __init__(self, panel: WelcomeAdminView):
        self.panel = panel
        super().__init__(
            placeholder="Mais opções do canal",
            min_values=1,
            max_values=1,
            options=[discord.SelectOption(label="Remover canal e pausar as boas-vindas", value="clear")],
        )

    async def callback(self, interaction: discord.Interaction):
        cfg = deepcopy(self.panel.config)
        cfg["channel_id"] = 0
        cfg["enabled"] = False
        if await self.panel.save_config(cfg, ""):
            self.panel.go_back("Canal removido.")
        self.panel._rebuild()
        await interaction.response.edit_message(view=self.panel)


class _WebhookNameModeSelect(discord.ui.Select):
    def __init__(self, panel: WelcomeAdminView):
        self.panel = panel
        webhook = dict(panel.config.get("webhook") or {})
        current = str(webhook.get("name_mode") or "fixed")
        options = [
            discord.SelectOption(label=label, value=key, emoji=("✏️" if key == "fixed" else "🏠" if key == "server" else "👤" if key == "member" else "🎁"), default=current == key)
            for key, label in WEBHOOK_NAME_LABELS.items()
        ]
        super().__init__(placeholder="Escolha o nome usado pelo webhook", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        cfg = deepcopy(self.panel.config)
        webhook = dict(cfg.get("webhook") or {})
        webhook["name_mode"] = str(self.values[0])
        cfg["webhook"] = webhook
        await self.panel.save_config(cfg, f"Nome do webhook: **{WEBHOOK_NAME_LABELS.get(webhook['name_mode'], 'Nome personalizado')}**.")
        self.panel._rebuild(member=interaction.user if isinstance(interaction.user, discord.Member) else None)
        await interaction.response.edit_message(view=self.panel)


class _WebhookActionSelect(discord.ui.Select):
    def __init__(self, panel: WelcomeAdminView):
        self.panel = panel
        options = [
            discord.SelectOption(label="Configurar webhook", value="setup", emoji="🪝", description="Bot, webhook novo ou existente"),
            discord.SelectOption(label="Aparência do envio", value="appearance", emoji="🎭", description="Nome e avatar usados nas boas-vindas"),
            discord.SelectOption(label="Remover ou desativar", value="clear", emoji="🧹", description="Voltar para envio simples pelo bot"),
        ]
        super().__init__(placeholder="O que deseja ajustar no webhook?", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        action = str(self.values[0])
        if action == "setup":
            if not _advanced_modal_supported("Label"):
                await interaction.response.send_message(
                    view=_make_notice_view("Ainda não disponível", "Não consegui abrir o formulário do webhook. Peça a quem cuida do bot para atualizá-lo.", ok=False),
                    ephemeral=True,
                )
                return
            await interaction.response.send_modal(WelcomeWebhookSetupModal(self.panel))
            return
        if action == "appearance":
            await interaction.response.send_modal(WelcomeWebhookAppearanceModal(self.panel))
            return
        cfg = deepcopy(self.panel.config)
        cfg["webhook"] = self.panel.cog._default_webhook_config()
        await self.panel.save_config(cfg, "Envio pelo bot ativado.")
        self.panel.screen = "webhook"
        self.panel._rebuild()
        await interaction.response.edit_message(view=self.panel)


class _WebhookExistingSelect(discord.ui.Select):
    def __init__(self, panel: WelcomeAdminView):
        self.panel = panel
        options: list[discord.SelectOption] = []
        for item in panel.webhook_choices[:25]:
            wid = str(item.get("id") or "")
            name = str(item.get("name") or f"Webhook {wid}")[:100]
            options.append(discord.SelectOption(label=name, value=wid, emoji="🪝", description=f"ID {wid}"[:100]))
        if not options:
            options = [discord.SelectOption(label="Nenhum webhook encontrado", value="none", emoji="🪝", description="Crie um webhook primeiro")]
        super().__init__(placeholder="Escolha o webhook", min_values=1, max_values=1, options=options, disabled=not panel.webhook_choices)

    async def callback(self, interaction: discord.Interaction):
        wid = str(self.values[0])
        selected = next((item for item in self.panel.webhook_choices if str(item.get("id")) == wid), None)
        if selected is None:
            await interaction.response.send_message(
                view=_make_notice_view("Webhook indisponível", "Escolha uma opção válida.", ok=False),
                ephemeral=True,
            )
            return
        cfg = deepcopy(self.panel.config)
        webhook_cfg = dict(cfg.get("webhook") or {})
        webhook_cfg.update({
            "enabled": True,
            "channel_id": int(selected.get("channel_id") or cfg.get("channel_id") or 0),
            "webhook_id": int(selected.get("id") or 0),
            "webhook_token": str(selected.get("token") or webhook_cfg.get("webhook_token") or ""),
        })
        cfg["webhook"] = webhook_cfg
        if await self.panel.save_config(cfg, ""):
            self.panel.go_back("Webhook escolhido.")
        self.panel._rebuild()
        await interaction.response.edit_message(view=self.panel)


class _DmActionSelect(discord.ui.Select):
    def __init__(self, panel: WelcomeAdminView):
        self.panel = panel
        options = [
            discord.SelectOption(label="Envio e formato", value="config", description="Ativar ou pausar a mensagem privada"),
            discord.SelectOption(label="Editar texto", value="edit", emoji="✏️", description="Título, mensagem e texto final"),
            discord.SelectOption(label="Restaurar mensagem padrão", value="restore", emoji="↩️"),
        ]
        super().__init__(placeholder="Configurar mensagem privada", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        action = str(self.values[0])
        if action == "edit":
            await interaction.response.send_modal(WelcomeDmModal(self.panel))
            return
        if action == "config":
            if not _advanced_modal_supported("Label", "RadioGroup", "CheckboxGroup"):
                await interaction.response.send_message(
                    view=_make_notice_view("Ainda não disponível", "Não consegui abrir as opções de mensagem privada. Peça a quem cuida do bot para atualizá-lo.", ok=False),
                    ephemeral=True,
                )
                return
            await interaction.response.send_modal(WelcomeDmOptionsModal(self.panel))
            return
        cfg = deepcopy(self.panel.config)
        if action == "restore":
            cfg["dm"] = dict(DEFAULT_DM)
            await self.panel.save_config(cfg, "Mensagem privada restaurada.")
            self.panel.screen = "dm"
        self.panel._rebuild(member=interaction.user if isinstance(interaction.user, discord.Member) else None)
        await interaction.response.edit_message(view=self.panel)


class _DmRenderModeSelect(discord.ui.Select):
    def __init__(self, panel: WelcomeAdminView):
        self.panel = panel
        current = str(panel.config.get("dm_render_mode") or panel.config.get("render_mode") or "components_v2")
        options = [
            discord.SelectOption(label=label, value=key, emoji=("✨" if key == "components_v2" else "🧾" if key == "embed" else "💬"), description=RENDER_MODE_DESCRIPTIONS[key], default=current == key)
            for key, label in RENDER_MODE_LABELS.items()
        ]
        super().__init__(placeholder="Escolha o modo da mensagem privada", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        cfg = deepcopy(self.panel.config)
        cfg["dm_render_mode"] = str(self.values[0])
        await self.panel.save_config(cfg, f"Mensagem privada em **{RENDER_MODE_LABELS.get(cfg['dm_render_mode'], 'Cartão')}**.")
        self.panel.screen = "dm"
        self.panel._rebuild(member=interaction.user if isinstance(interaction.user, discord.Member) else None)
        await interaction.response.edit_message(view=self.panel)


class _RoleSelect(discord.ui.RoleSelect):
    def __init__(self, panel: WelcomeAdminView):
        self.panel = panel
        super().__init__(
            placeholder="Escolha os cargos automáticos",
            min_values=0,
            max_values=MAX_AUTO_ROLES,
        )

    async def callback(self, interaction: discord.Interaction):
        role_ids, skipped = self.panel.cog._safe_role_ids(interaction.guild, list(self.values or []))
        cfg = deepcopy(self.panel.config)
        cfg["auto_role_ids"] = role_ids
        if skipped:
            notice = "Salvei os cargos possíveis. Alguns precisam ficar abaixo do meu cargo."
        elif role_ids:
            notice = "Cargos salvos."
        else:
            notice = "Nenhum cargo automático ficou salvo."
        await self.panel.save_config(cfg, notice)
        self.panel._rebuild()
        await interaction.response.edit_message(view=self.panel)


class _RoleActionSelect(discord.ui.Select):
    def __init__(self, panel: WelcomeAdminView):
        self.panel = panel
        super().__init__(
            placeholder="Mais opções de cargos",
            min_values=1,
            max_values=1,
            options=[discord.SelectOption(label="Limpar cargos automáticos", value="clear", emoji="🧹")],
        )

    async def callback(self, interaction: discord.Interaction):
        cfg = deepcopy(self.panel.config)
        cfg["auto_role_ids"] = []
        await self.panel.save_config(cfg, "Cargos automáticos removidos.")
        self.panel._rebuild()
        await interaction.response.edit_message(view=self.panel)


class _VisualStyleSelect(discord.ui.Select):
    def __init__(self, panel: WelcomeAdminView):
        self.panel = panel
        current = str(panel.config.get("style") or "complete")
        options = []
        for key, label in STYLE_LABELS.items():
            options.append(discord.SelectOption(label=label, value=key, emoji="🖼️", default=current == key))
        super().__init__(placeholder="Escolha o estilo da mensagem", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        cfg = deepcopy(self.panel.config)
        cfg["style"] = str(self.values[0])
        await self.panel.save_config(cfg, f"Visual ajustado para **{STYLE_LABELS.get(cfg['style'], 'Completo')}**.")
        self.panel._rebuild(member=interaction.user if isinstance(interaction.user, discord.Member) else None)
        await interaction.response.edit_message(view=self.panel)


class _VisualActionSelect(discord.ui.Select):
    def __init__(self, panel: WelcomeAdminView):
        self.panel = panel
        options = [
            discord.SelectOption(label="Editar visual", value="edit", emoji="🎨", description="Estilo, cor e imagem"),
            discord.SelectOption(label="Emojis decorativos", value="decorative_emojis", emoji="✨", description="Colorir os emojis da mensagem"),
            discord.SelectOption(label="Remover imagem", value="clear_image", emoji="🧹"),
        ]
        super().__init__(placeholder="Ajustar aparência", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        action = str(self.values[0])
        if action == "edit":
            await interaction.response.send_modal(WelcomeVisualModal(self.panel))
            return
        if action == "decorative_emojis":
            if not _advanced_modal_supported("Label", "CheckboxGroup"):
                await interaction.response.send_message(
                    view=_make_notice_view("Ainda não disponível", "Não consegui abrir as opções de emojis. Peça a quem cuida do bot para atualizá-lo.", ok=False),
                    ephemeral=True,
                )
                return
            await interaction.response.send_modal(WelcomeDecorativeEmojiModal(self.panel))
            return
        if action == "clear_image":
            cfg = deepcopy(self.panel.config)
            cfg["media_url"] = ""
            cfg["media_mode"] = "custom"
            await self.panel.save_config(cfg, "Imagem removida.")
            self.panel.screen = "visual"
        self.panel._rebuild(member=interaction.user if isinstance(interaction.user, discord.Member) else None)
        await interaction.response.edit_message(view=self.panel)


class _SpecialMainSelect(discord.ui.Select):
    def __init__(self, panel: WelcomeAdminView):
        self.panel = panel
        rules = panel.config.get("special_rules") or []
        options = [
            discord.SelectOption(label="Criar regra especial", value="create", emoji="🎁", description="Por convite, por pessoa ou por canal"),
            discord.SelectOption(label="Editar regras existentes", value="list", emoji="✏️", description=f"Regras criadas · {len(rules)}"),
            discord.SelectOption(label="Atualizar convites agora", value="refresh", emoji="🔄", description="Ajuda a reconhecer próximos convites"),
        ]
        super().__init__(placeholder="Gerenciar regras por convite", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        action = str(self.values[0])
        if action == "create":
            if not _advanced_modal_supported("Label"):
                await interaction.response.send_modal(SpecialInviteRuleModal(self.panel))
                return
            await interaction.response.send_modal(SpecialRuleCreateModal(self.panel))
            return
        if action == "list":
            if not (self.panel.config.get("special_rules") or []):
                self.panel.notice = "Ainda não há regras especiais."
            else:
                self.panel.go_to("special_list")
                self.panel.notice = "Escolha uma regra para editar."
        elif action == "refresh":
            ok = await self.panel.cog._refresh_invite_cache_for_guild(interaction.guild, self.panel.config)
            self.panel.config = await self.panel.cog._get_config(self.panel.guild_id)
            self.panel.notice = "Convites atualizados." if ok else "Não consegui ver os convites agora."
        self.panel._rebuild()
        await interaction.response.edit_message(view=self.panel)


class _SpecialRuleListSelect(discord.ui.Select):
    def __init__(self, panel: WelcomeAdminView):
        self.panel = panel
        options: list[discord.SelectOption] = []
        for rule in (panel.config.get("special_rules") or [])[:25]:
            label = str(rule.get("name") or "Regra especial")[:100]
            match_label = panel.cog._rule_match_summary(rule)
            options.append(discord.SelectOption(label=label, value=str(rule.get("id") or ""), emoji="🎁", description=match_label[:100]))
        super().__init__(placeholder="Escolha uma regra", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        self.panel.selected_rule_id = str(self.values[0])
        self.panel.go_to("special_rule")
        self.panel.notice = ""
        self.panel._rebuild()
        await interaction.response.edit_message(view=self.panel)


class _SpecialInviterSelect(discord.ui.UserSelect):
    def __init__(self, panel: WelcomeAdminView):
        self.panel = panel
        super().__init__(placeholder="Escolha quem convidou", min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction):
        user = self.values[0] if self.values else None
        if user is None:
            await interaction.response.send_message(view=_make_notice_view("Pessoa inválida", "Escolha uma pessoa da lista.", ok=False), ephemeral=True)
            return
        cfg = deepcopy(self.panel.config)
        rules = list(cfg.get("special_rules") or [])
        if len(rules) >= MAX_SPECIAL_RULES:
            await interaction.response.send_message(view=_make_notice_view("Limite atingido", "Remova uma regra antiga antes de criar outra.", ok=False), ephemeral=True)
            return
        rule = self.panel.cog._make_rule(
            name=f"Convites de {getattr(user, 'display_name', getattr(user, 'name', 'membro'))}",
            match_type="inviter",
            match_value=str(int(getattr(user, "id", 0) or 0)),
        )
        rules.append(rule)
        cfg["special_rules"] = rules
        await self.panel.save_config(cfg, "Regra criada.")
        self.panel.selected_rule_id = rule["id"]
        self.panel.screen = "special_rule"
        self.panel._rebuild()
        await interaction.response.edit_message(view=self.panel)


class _SpecialInviteChannelSelect(discord.ui.ChannelSelect):
    def __init__(self, panel: WelcomeAdminView):
        self.panel = panel
        channel_types = [discord.ChannelType.text, discord.ChannelType.news, discord.ChannelType.voice, discord.ChannelType.stage_voice]
        super().__init__(channel_types=channel_types, placeholder="Escolha o canal do convite", min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction):
        channel = self.values[0] if self.values else None
        if channel is None:
            await interaction.response.send_message(view=_make_notice_view("Canal inválido", "Escolha um canal da lista.", ok=False), ephemeral=True)
            return
        cfg = deepcopy(self.panel.config)
        rules = list(cfg.get("special_rules") or [])
        if len(rules) >= MAX_SPECIAL_RULES:
            await interaction.response.send_message(view=_make_notice_view("Limite atingido", "Remova uma regra antiga antes de criar outra.", ok=False), ephemeral=True)
            return
        rule = self.panel.cog._make_rule(
            name=f"Convites de #{getattr(channel, 'name', 'canal')}",
            match_type="invite_channel",
            match_value=str(int(getattr(channel, "id", 0) or 0)),
        )
        rules.append(rule)
        cfg["special_rules"] = rules
        await self.panel.save_config(cfg, "Regra criada.")
        self.panel.selected_rule_id = rule["id"]
        self.panel.screen = "special_rule"
        self.panel._rebuild()
        await interaction.response.edit_message(view=self.panel)


class _SpecialRuleActionSelect(discord.ui.Select):
    def __init__(self, panel: WelcomeAdminView, rule: dict[str, Any]):
        self.panel = panel
        self.rule_id = str(rule.get("id") or "")
        options = [
            discord.SelectOption(label="Editar texto especial", value="edit_text", emoji="✏️"),
            discord.SelectOption(label="Formato da mensagem", value="mode", emoji="🎨"),
            discord.SelectOption(label="Visual especial", value="visual", emoji="🖼️"),
            discord.SelectOption(label="Canal especial", value="channel", emoji="📍"),
            discord.SelectOption(label="Cargos extras", value="roles", emoji="🎭"),
            discord.SelectOption(label="Perfil do webhook", value="webhook", emoji="🪝"),
            discord.SelectOption(label="Ligar regra" if not rule.get("enabled", True) else "Pausar regra", value="toggle", emoji="⏸️"),
            discord.SelectOption(label="Limpar ajustes da regra", value="clear", emoji="🧹"),
            discord.SelectOption(label="Remover regra", value="delete", emoji="🗑️"),
        ]
        super().__init__(placeholder="O que deseja ajustar nessa regra?", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        action = str(self.values[0])
        if action == "edit_text":
            rule = self.panel.cog._find_rule(self.panel.config, self.rule_id)
            await interaction.response.send_modal(SpecialRuleTextModal(self.panel, rule))
            return
        if action == "visual":
            rule = self.panel.cog._find_rule(self.panel.config, self.rule_id)
            await interaction.response.send_modal(SpecialRuleVisualModal(self.panel, rule))
            return
        if action == "webhook":
            rule = self.panel.cog._find_rule(self.panel.config, self.rule_id)
            await interaction.response.send_modal(SpecialRuleWebhookModal(self.panel, rule))
            return
        if action == "mode":
            self.panel.go_to("special_rule_mode")
        elif action == "channel":
            self.panel.go_to("special_rule_channel")
        elif action == "roles":
            self.panel.go_to("special_rule_roles")
        elif action in {"toggle", "clear", "delete"}:
            cfg = deepcopy(self.panel.config)
            rules = list(cfg.get("special_rules") or [])
            idx = next((i for i, item in enumerate(rules) if str(item.get("id")) == self.rule_id), -1)
            if idx < 0:
                self.panel.screen = "special"
                self.panel.notice = "Essa regra não existe mais."
            elif action == "toggle":
                rules[idx]["enabled"] = not bool(rules[idx].get("enabled", True))
                cfg["special_rules"] = rules
                await self.panel.save_config(cfg, "Regra ligada." if rules[idx]["enabled"] else "Regra pausada.")
            elif action == "clear":
                old = rules[idx]
                rules[idx] = self.panel.cog._make_rule(
                    name=str(old.get("name") or "Regra especial"),
                    match_type=str(old.get("match_type") or "invite_code"),
                    match_value=str(old.get("match_value") or ""),
                    rule_id=str(old.get("id") or self.rule_id),
                    enabled=bool(old.get("enabled", True)),
                )
                cfg["special_rules"] = rules
                await self.panel.save_config(cfg, "Ajustes da regra limpos.")
            elif action == "delete":
                del rules[idx]
                cfg["special_rules"] = rules
                await self.panel.save_config(cfg, "Regra removida.")
                self.panel.selected_rule_id = ""
                self.panel.screen = "special"
        self.panel._rebuild()
        await interaction.response.edit_message(view=self.panel)


class _SpecialRuleModeSelect(discord.ui.Select):
    def __init__(self, panel: WelcomeAdminView, rule: dict[str, Any]):
        self.panel = panel
        current = str(rule.get("render_mode") or "inherit")
        options = [discord.SelectOption(label="Usar formato padrão", value="inherit", emoji="↩️", default=current == "inherit")]
        for key, label in RENDER_MODE_LABELS.items():
            options.append(discord.SelectOption(label=label, value=key, emoji=("✨" if key == "components_v2" else "🧾" if key == "embed" else "💬"), default=current == key))
        super().__init__(placeholder="Formato da mensagem", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        await self.panel.update_selected_rule({"render_mode": str(self.values[0])}, "Modo da regra atualizado.")
        self.panel.screen = "special_rule"
        self.panel._rebuild()
        await interaction.response.edit_message(view=self.panel)


class _SpecialRuleChannelSelect(discord.ui.ChannelSelect):
    def __init__(self, panel: WelcomeAdminView):
        self.panel = panel
        super().__init__(channel_types=[discord.ChannelType.text, discord.ChannelType.news], placeholder="Canal especial de envio", min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction):
        channel = await self.panel.cog._resolve_text_channel(interaction.guild, self.values[0] if self.values else None)
        if channel is None:
            await interaction.response.send_message(view=_make_notice_view("Canal inválido", "Escolha um canal de texto.", ok=False), ephemeral=True)
            return
        missing = self.panel.cog._missing_channel_permissions(channel)
        if missing:
            await interaction.response.send_message(view=_make_notice_view("Não consigo usar esse canal", missing, ok=False), ephemeral=True)
            return
        await self.panel.update_selected_rule({"channel_id": int(channel.id)}, f"Regra vai enviar em {channel.mention}.")
        self.panel.screen = "special_rule"
        self.panel._rebuild()
        await interaction.response.edit_message(view=self.panel)


class _SpecialRuleChannelActionSelect(discord.ui.Select):
    def __init__(self, panel: WelcomeAdminView):
        self.panel = panel
        super().__init__(placeholder="Mais opções do canal especial", min_values=1, max_values=1, options=[discord.SelectOption(label="Usar canal padrão", value="clear", emoji="↩️")])

    async def callback(self, interaction: discord.Interaction):
        await self.panel.update_selected_rule({"channel_id": 0}, "A regra voltou a usar o canal padrão.")
        self.panel.screen = "special_rule"
        self.panel._rebuild()
        await interaction.response.edit_message(view=self.panel)


class _SpecialRuleRoleSelect(discord.ui.RoleSelect):
    def __init__(self, panel: WelcomeAdminView):
        self.panel = panel
        super().__init__(placeholder="Cargos extras dessa regra", min_values=0, max_values=MAX_AUTO_ROLES)

    async def callback(self, interaction: discord.Interaction):
        role_ids, skipped = self.panel.cog._safe_role_ids(interaction.guild, list(self.values or []))
        notice = "Cargos extras salvos."
        if skipped:
            notice = "Salvei os cargos possíveis. Alguns precisam ficar abaixo do meu cargo."
        elif not role_ids:
            notice = "Nenhum cargo extra ficou salvo nessa regra."
        await self.panel.update_selected_rule({"auto_role_ids": role_ids}, notice)
        self.panel.screen = "special_rule"
        self.panel._rebuild()
        await interaction.response.edit_message(view=self.panel)


class _LeaveSelect(discord.ui.Select):
    def __init__(self, panel: WelcomeAdminView):
        self.panel = panel
        delete = panel.config["delete_on_leave_enabled"]
        super().__init__(placeholder="Escolha o que fazer", options=[
            discord.SelectOption(label="Manter a mensagem", value="keep", default=not delete),
            discord.SelectOption(label="Apagar se sair em até 24 horas", value="delete", default=delete),
        ])

    async def callback(self, interaction: discord.Interaction):
        cfg = {**self.panel.config, "delete_on_leave_enabled": self.values[0] == "delete"}
        await self.panel.save_config(cfg, "Escolha salva.")
        self.panel._rebuild()
        await interaction.response.edit_message(view=self.panel)


class _VariantListSelect(discord.ui.Select):
    def __init__(self, panel: WelcomeAdminView):
        self.panel = panel
        variants = [panel.cog._normalize_variant(v) for v in panel.config.get("variants") or []]
        percentages = panel.cog._variant_percentages(variants)
        options: list[discord.SelectOption] = []
        for index, variant in enumerate(variants, start=1):
            vid = str(variant.get("id"))
            percent = percentages.get(vid, 0.0)
            status = "pausada" if not bool(variant.get("enabled", True)) else f"{percent:.0f}%"
            options.append(discord.SelectOption(
                label=str(variant.get("name") or f"Variação {index}")[:80],
                value=vid,
                emoji="🎲",
                description=f"Peso {int(variant.get('weight') or 1)} · {status}",
            ))
        if not options:
            options.append(discord.SelectOption(label="Nenhuma variação", value="none", emoji="🎲", description="Crie uma variação primeiro"))
        super().__init__(placeholder="Escolha uma variação", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        value = str(self.values[0])
        if value == "none":
            await interaction.response.send_message(view=_make_notice_view("Nenhuma variação", "Crie uma variação primeiro.", ok=False), ephemeral=True)
            return
        self.panel.selected_variant_id = value
        self.panel.go_to("variant_detail")
        self.panel.notice = ""
        self.panel._rebuild(member=interaction.user if isinstance(interaction.user, discord.Member) else None)
        await interaction.response.edit_message(view=self.panel)


class _VariantActionSelect(discord.ui.Select):
    def __init__(self, panel: WelcomeAdminView):
        self.panel = panel
        variants = list(panel.config.get("variants") or [])
        if len(variants) < MAX_WELCOME_VARIANTS:
            options = [discord.SelectOption(label="Criar variação", value="create", emoji="➕", description=f"Até {MAX_WELCOME_VARIANTS} variações")]
        else:
            options = [discord.SelectOption(label="Limite de variações atingido", value="noop", emoji="🎲", description=f"Máximo: {MAX_WELCOME_VARIANTS}")]
        super().__init__(placeholder="O que deseja fazer?", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        action = str(self.values[0])
        if action == "create":
            await interaction.response.send_modal(WelcomeVariantCreateModal(self.panel))
            return
        self.panel.notice = "Você já chegou ao limite de variações." if action == "noop" else ""
        self.panel._rebuild(member=interaction.user if isinstance(interaction.user, discord.Member) else None)
        await interaction.response.edit_message(view=self.panel)


class _VariantEditActionSelect(discord.ui.Select):
    def __init__(self, panel: WelcomeAdminView):
        self.panel = panel
        mode = str(panel.config.get("render_mode") or "components_v2")
        if mode == "embed":
            edit_label = "Editar embed da variação"
            edit_desc = "Texto acima, título, descrição e rodapé"
        elif mode == "normal":
            edit_label = "Editar texto da variação"
            edit_desc = "Mensagem simples"
        else:
            edit_label = "Editar texto da variação"
            edit_desc = "Título, texto e texto final"
        options = [
            discord.SelectOption(label=edit_label, value="content", emoji="✏️", description=edit_desc),
            discord.SelectOption(label="Nome e chance", value="settings", emoji="🎚️", description="Nome, peso e ativação"),
            discord.SelectOption(label="Visual da variação", value="visual", emoji="🖼️", description="Cor, imagem e estilo"),
            discord.SelectOption(label="Remover variação", value="remove", emoji="🧹", description="Apaga esta variação"),
        ]
        super().__init__(placeholder="O que deseja ajustar?", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        action = str(self.values[0])
        if action == "content":
            await interaction.response.send_modal(WelcomeVariantContentModal(self.panel))
            return
        if action == "settings":
            await interaction.response.send_modal(WelcomeVariantSettingsModal(self.panel))
            return
        if action == "visual":
            await interaction.response.send_modal(WelcomeVariantVisualModal(self.panel))
            return
        if action == "remove":
            cfg = deepcopy(self.panel.config)
            cfg["variants"] = [v for v in cfg.get("variants") or [] if str(v.get("id")) != str(self.panel.selected_variant_id)]
            if await self.panel.save_config(cfg, ""):
                self.panel.selected_variant_id = ""
                self.panel.go_back("Variação removida.")
        self.panel._rebuild(member=interaction.user if isinstance(interaction.user, discord.Member) else None)
        await interaction.response.edit_message(view=self.panel)

__all__ = [
    "_ChannelActionSelect",
    "_ChannelSelect",
    "_DmActionSelect",
    "_DmRenderModeSelect",
    "_LeaveSelect",
    "_MainSelect",
    "_MessageActionSelect",
    "_ModeActionSelect",
    "_PresetSelect",
    "_RenderModeSelect",
    "_RoleActionSelect",
    "_RoleSelect",
    "_SpecialInviteChannelSelect",
    "_SpecialInviterSelect",
    "_SpecialMainSelect",
    "_SpecialRuleActionSelect",
    "_SpecialRuleChannelActionSelect",
    "_SpecialRuleChannelSelect",
    "_SpecialRuleListSelect",
    "_SpecialRuleModeSelect",
    "_SpecialRuleRoleSelect",
    "_VariantActionSelect",
    "_VariantEditActionSelect",
    "_VariantListSelect",
    "_VisualActionSelect",
    "_VisualStyleSelect",
    "_WebhookActionSelect",
    "_WebhookExistingSelect",
    "_WebhookNameModeSelect",
]
