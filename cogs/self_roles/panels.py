from __future__ import annotations

import json
import re
from pathlib import Path

import discord

PRESETS = json.loads((Path(__file__).resolve().parents[2] / "shared/self_roles.json").read_text(encoding="utf-8"))
MAX_PANELS = 25
MAX_OPTIONS = 25
MAX_MESSAGE = 180
_QUESTIONS = {(p["id"], p["title"]): p["message"] for p in PRESETS}


class PanelError(ValueError):
    pass


def _text(value: str, limit: int) -> str:
    text = str(value or "").strip()
    if not text or len(text) > limit or "\n" in text:
        raise PanelError(f"Use um nome de 1 a {limit} caracteres")
    return text


def _id(raw) -> str:
    value = str(raw or "")
    if value and not re.fullmatch(r"[1-9][0-9]{0,19}", value):
        raise PanelError("ID de cargo ou canal inválido")
    return value


def panel_message(panel: dict) -> str:
    # Só os modelos originais recebem perguntas automáticas na migração.
    if "message" not in panel:
        return _QUESTIONS.get((panel["id"], panel["title"]), "")
    text = str(panel["message"] or "").strip()
    if len(text) > MAX_MESSAGE or "\n" in text or "\r" in text:
        raise PanelError(f"Use uma linha de até {MAX_MESSAGE} caracteres na mensagem")
    return text


def panels_from(raw: list[dict]) -> list[dict]:
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_PANELS:
        raise PanelError("Use de 1 a 25 mensagens")
    result = []
    ids = set()
    linked = set()
    for entry in raw:
        key = entry["id"]
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", key) or key in ids:
            raise PanelError("Identificador de mensagem inválido ou repetido")
        ids.add(key)
        emoji = str(entry.get("emoji") or "").strip()
        if len(emoji) > 24 or "\n" in emoji:
            raise PanelError("Use um emoji curto")
        options = []
        labels = set()
        for raw_option in entry["options"]:
            option = {"label": raw_option} if isinstance(raw_option, str) else raw_option
            label = _text(option["label"], 100)
            role_id = _id(option.get("role_id"))
            if label.casefold() in labels or (role_id and role_id in linked):
                raise PanelError(f"Opção ou cargo repetido: {label}")
            labels.add(label.casefold())
            if role_id:
                linked.add(role_id)
            options.append({"label": label, "role_id": role_id})
        if not 1 <= len(options) <= MAX_OPTIONS:
            raise PanelError("Use de 1 a 25 opções por mensagem")
        result.append({
            "id": key, "title": _text(entry["title"], 75), "emoji": emoji, "message": panel_message(entry),
            "channel_id": _id(entry.get("channel_id")), "multiple": entry.get("multiple") is True,
            "options": options,
        })
    return result


def caption(panel: dict) -> str:
    return f"{panel['emoji']} {panel['title']}".strip()


def heading(panel: dict) -> str:
    return f"{panel['emoji']} {panel_message(panel) or panel['title']}".strip()


def editable_options(text: str, previous: list[dict]) -> list[dict]:
    """Uma linha por opção. Reordenar não desfaz vínculos."""
    by_label = {item["label"].casefold(): item["role_id"] for item in previous}
    options = []
    for line in text.splitlines():
        if not line.strip():
            continue
        label, separator, rid = line.partition("|")
        name = label.strip()
        role_id = rid.strip() if separator else by_label.get(name.casefold(), "")
        options.append({"label": name, "role_id": _id(role_id)})
    return options


def check_role(guild: discord.Guild, role: discord.Role | None, reserved: set[int]):
    me = guild.me
    if not me or not me.guild_permissions.manage_roles:
        raise PanelError("Preciso da permissão Gerenciar cargos")
    if role is None:
        raise PanelError("Um cargo foi apagado. Revise as opções")
    if (role.guild.id != guild.id or role.is_default() or role.managed or role >= me.top_role
            or role.id in reserved or role.permissions.value):
        raise PanelError(f"Use um cargo de perfil sem permissões, abaixo da Osaka: {role.name}")


def changes(panel: dict, values: list[str], current: set[int]) -> tuple[set[int], set[int]]:
    allowed = {item["role_id"] for item in panel["options"]}
    if not values or len(values) != len(set(values)) or (not panel["multiple"] and len(values) != 1):
        raise PanelError("Seleção inválida")
    if "" in allowed or not set(values) <= allowed:
        raise PanelError("Opção indisponível")
    picked = set(map(int, values))
    owned = set(map(int, allowed)) & current
    # O select público é compartilhado. Só as opções tocadas mudam no modo múltiplo.
    after = owned ^ picked if panel["multiple"] else (picked - owned)
    return after - owned, owned - after
