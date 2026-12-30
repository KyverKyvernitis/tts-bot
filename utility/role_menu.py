"""Textos compartilhados pelos menus públicos e pela prévia do painel."""

import json
import unicodedata
from pathlib import Path

import discord

_TEXTS = json.loads((Path(__file__).resolve().parents[1] / "shared/role_placeholders.json").read_text(encoding="utf-8"))
COLOR_SELECT_PLACEHOLDER = _TEXTS["cores"]


def role_select_placeholder(title: str) -> str:
    key = unicodedata.normalize("NFKC", title).strip().lower()
    return _TEXTS.get(key, _TEXTS[""])


def walk_components(components):
    """Percorre tanto as linhas antigas quanto as linhas dentro de cards V2."""
    for component in components:
        yield component
        yield from walk_components(getattr(component, "children", ()))


def notice(text: str) -> dict:
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(discord.ui.Container(discord.ui.TextDisplay(text)))
    return {"view": view, "allowed_mentions": discord.AllowedMentions.none()}


class ControlCard(discord.ui.LayoutView):
    """Mantém as linhas e seus callbacks no mesmo card da mensagem."""

    def __init__(self, text: str, *, timeout: float):
        super().__init__(timeout=timeout)
        rows = self.children
        self.clear_items()
        self.description = discord.ui.TextDisplay(text)
        self.add_item(discord.ui.Container(self.description, *rows))
