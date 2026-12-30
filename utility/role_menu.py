"""Textos compartilhados pelos menus públicos e pela prévia do painel."""

import json
import unicodedata
from pathlib import Path

_TEXTS = json.loads((Path(__file__).resolve().parents[1] / "shared/role_placeholders.json").read_text(encoding="utf-8"))
COLOR_SELECT_PLACEHOLDER = _TEXTS["cores"]


def role_select_placeholder(title: str) -> str:
    key = unicodedata.normalize("NFKC", title).strip().lower()
    return _TEXTS.get(key, _TEXTS[""])
