"""Sincronização manual dos cargos de registro do servidor atual."""

from __future__ import annotations

import logging
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, field

import discord

from .names import AGE_NAMES, RoleIndex, name_key, styled_name
from .panels import MAX_PANELS, PanelError, check_role, panels_from
from .public import public_view, reserved_roles
from .publish import fetch_owned

log = logging.getLogger(__name__)
REASON = "Sincronização do registro por _cmd syncroles"
AGE = {
    "id": "age", "title": "Idade", "message": "Qual é a sua faixa etária?",
    "emoji": "🎂", "multiple": False, "options": AGE_NAMES,
}


@dataclass
class Result:
    reused: int = 0
    renamed: int = 0
    created: int = 0
    edited: int = 0
    age_draft: bool = False
    issues: list[str] = field(default_factory=list)

    def summary(self):
        lines = [
            f"Reutilizados **{self.reused}** · Renomeados **{self.renamed}** · Criados **{self.created}**",
            f"Menus atualizados **{self.edited}**",
        ]
        if self.age_draft:
            lines.append("Idade ficou em rascunho no `_cargos`")
        if self.issues:
            lines.append(f"Confira em `_cargos` · Pendências **{len(self.issues)}**")
            lines.extend(discord.utils.escape_markdown(item)[:180] for item in self.issues[:6])
        return "\n".join(lines)


def _add_age_draft(guild, state, index, reserved):
    """Só sugere a categoria se o servidor já usa os dois cargos."""
    panels = state["panels"]
    if len(panels) >= MAX_PANELS or "age" in state["posts"]:
        return
    for panel in [*panels, *(p["panel"] for p in state["posts"].values())]:
        if panel["id"] == "age" or any(name_key(o["label"]) in {"-18", "+18"} for o in panel["options"]):
            return
    linked = {o["role_id"] for p in panels for o in p["options"]}
    for key in ("-18", "+18"):
        roles = index.by_name.get(key, [])
        if len(roles) != 1 or str(roles[0].id) in linked:
            return
        try:
            check_role(guild, roles[0], reserved)
        except PanelError:
            return
    panels.extend(panels_from([AGE]))


def _mirror(draft, old, new):
    """Altera só os vínculos correspondentes, sem publicar edições pendentes."""
    if not draft:
        return
    for item in draft["options"]:
        if name_key(item["label"]) == name_key(old["label"]) and item["role_id"] in ("", old["role_id"]):
            item.update(new)
            return


async def _role(guild, index, panel, option, reserved, bindings, result):
    label = option["label"]
    role = index.match(label, option["role_id"])
    if role is not None:
        check_role(guild, role, reserved)
        if bindings.get(role.id, name_key(label)) != name_key(label):
            raise PanelError(f"{label} · o cargo já está em outra opção")
        if name_key(role.name) != name_key(label):
            raise PanelError(f"{label} · o cargo vinculado tem outro nome")
    name = styled_name(label, panel["emoji"])
    if role is None:
        role = await guild.create_role(name=name, permissions=discord.Permissions.none(), reason=REASON)
        result.created += 1
    elif role.name != name:
        role = await role.edit(name=name, reason=REASON)
        result.renamed += 1
    else:
        result.reused += 1
    return {"label": role.name, "role_id": str(role.id)}


async def _published_menu(cog, guild, post):
    message = await fetch_owned(cog, guild, post)
    if message:
        expected = public_view(cog, guild.id, post).children[0].custom_id
        for row in message.components:
            for child in getattr(row, "children", ()):
                if getattr(child, "custom_id", None) == expected:
                    return message, child
    raise PanelError("Mensagem ausente ou substituída")


async def synchronize(cog, guild):
    if not guild.me or not guild.me.guild_permissions.manage_roles:
        return "Preciso da permissão Gerenciar cargos"
    await cog.db.reload_guild_cache(guild.id)
    state = cog.config(guild.id)
    previous = deepcopy(state["panels"])
    index = RoleIndex(await guild.fetch_roles())
    reserved = reserved_roles(cog.db, guild.id)
    # Mesmo sem permissões globais, um cargo pode abrir acesso a canais privados.
    for channel in guild.channels:
        reserved.update(target.id for target in channel.overwrites)
    _add_age_draft(guild, state, index, reserved)

    drafts = {p["id"]: p for p in state["panels"]}
    posts = state["posts"]
    # A publicação é a fonte das opções ativas. Um rascunho não pode alterar
    # seleções, canais ou textos que já estejam no Discord.
    sources = {**drafts, **{key: post["panel"] for key, post in posts.items()}}
    counts = Counter(name_key(o["label"]) for p in sources.values() for o in p["options"])
    bindings = {
        int(o["role_id"]): name_key(o["label"])
        for panel in sources.values() for o in panel["options"] if o["role_id"]
    }
    result = Result()

    for key, source in sources.items():
        post = posts.get(key)
        panel = deepcopy(source)
        if post:
            try:
                message, menu = await _published_menu(cog, guild, post)
            except (PanelError, discord.HTTPException) as exc:
                log.warning("Registro %s/%s indisponível: %s", guild.id, key, exc)
                result.issues.append(f"{panel['title']} · confira o canal e a mensagem")
                continue
        for option in panel["options"]:
            label = option["label"]
            if not name_key(label) or counts[name_key(label)] > 1:
                result.issues.append(f"{label} · opção inválida ou repetida")
                continue
            try:
                option.update(await _role(guild, index, panel, option, reserved, bindings, result))
            except PanelError as exc:
                result.issues.append(str(exc))
            except discord.HTTPException as exc:
                log.warning("Registro %s/%s, cargo %s: %s", guild.id, key, label, exc)
                result.issues.append(f"{label} · falha ao atualizar o cargo")

        if post:
            updated = {**post, "panel": panel}
            expected = [(o["label"], o["role_id"]) for o in panel["options"]]
            if [(o.label, o.value) for o in menu.options] != expected:
                try:
                    await message.edit(view=public_view(cog, guild.id, updated))
                    result.edited += 1
                except discord.HTTPException:
                    result.issues.append(f"{panel['title']} · não consegui editar a mensagem")
                    continue
            if post != updated:
                posts[key] = updated
                await cog.save(guild.id, state, field="posts")
            for old, new in zip(source["options"], panel["options"], strict=True):
                if old != new:
                    _mirror(drafts.get(key), old, new)
        else:
            source.update(panel)

    if previous != state["panels"]:
        await cog.db.reload_guild_cache(guild.id)
        if cog.config(guild.id)["panels"] != previous:
            result.issues.append("O rascunho foi editado durante a sincronização e foi preservado")
        else:
            try:
                panels_from(state["panels"])
            except PanelError as exc:
                result.issues.append(str(exc))
            else:
                await cog.save(guild.id, state)
                result.age_draft = len(state["panels"]) > len(previous)
    return result.summary()
