"""Nomes do registro. A normalização serve só para comparar, nunca para exibir."""

from __future__ import annotations

import re
import string
import unicodedata
from collections import defaultdict

from .panels import MAX_PANELS, PRESETS, PanelError, panels_from

_PREFIX = re.compile(r"^˗ˏˋ(.+?)´ˎ˗\s*")
# Os dois sinais entre ⊱ e ✧ são marcas combinantes. Reconheça-os antes de normalizar.
_GAME_PREFIX = re.compile(r"^⊱\s*\u06eb\s*\u05c5\s*✧\s*")
_FONT = str.maketrans({
    letter: chr(start + index)
    for letters, start in ((string.ascii_uppercase, 0x1D5A0), (string.ascii_lowercase, 0x1D5BA))
    for index, letter in enumerate(letters)
})
_ALIASES = {
    "hetero": "heterossexual",
    "solteiro(a)": "solteiro",
    "casado": "casado(a)",
    "nao-binario": "nao binario",
}


def name_key(name: str) -> str:
    name = _GAME_PREFIX.sub("", name.strip(), count=1)
    name = _PREFIX.sub("", name, count=1)
    normalized = unicodedata.normalize("NFKD", name).casefold()
    text = "".join(c for c in normalized if not unicodedata.combining(c))
    # Os sinais de +18, -18 e LGBTQIA+ fazem parte do nome.
    text = " ".join(text.replace("−", "-").split())
    text = re.sub(r"\s*/\s*", "/", text)
    text = re.sub(r"\s*\(a\)$", "(a)", text)
    return _ALIASES.get(text, text)


_DEFAULT_NAMES = {name_key(label): label for panel in PRESETS for label in panel["options"]}
_PRONOUN_NAMES = {
    name_key(label): label for panel in PRESETS if panel["id"] == "pronouns" for label in panel["options"]
}


def update_pronouns(panel: dict) -> dict:
    """Retira a opção antiga pelo nome, preservando a ordem, os vínculos e as opções personalizadas."""
    if panel["id"] != "pronouns":
        return panel
    options = []
    for item in panel["options"]:
        key = name_key(item["label"])
        if key == "qualquer pronome":
            continue
        if key in _PRONOUN_NAMES and not item["role_id"]:
            item = {**item, "label": _PRONOUN_NAMES[key]}
        options.append(item)
    if not options or options == panel["options"]:
        return panel
    return {**panel, "options": options}


def is_games_panel(panel: dict) -> bool:
    return panel["id"] == "games" or name_key(panel["title"]) == "jogos"


def registration_drafts(stored: dict) -> list[dict]:
    """Completa o registro antigo uma vez, sem alterar publicações ou recriar categorias excluídas."""
    panels = [update_pronouns(p) for p in panels_from(stored.get("panels", PRESETS))]
    if "panels" not in stored or stored.get("preset_version", 1) >= 2:
        return panels
    original = {"pronouns", "games", "relationship", "gender", "community"}
    if not original.issubset(p["id"] for p in panels):
        return panels
    existing = [*panels, *(post["panel"] for post in stored.get("posts", {}).values())]
    ids = {p["id"] for p in existing}
    titles = {name_key(p["title"]) for p in existing}
    labels = {name_key(o["label"]) for p in existing for o in p["options"]}
    for preset in PRESETS:
        if len(panels) >= MAX_PANELS:
            break
        if preset["id"] not in {"age", "pings"} or preset["id"] in ids:
            continue
        if name_key(preset["title"]) in titles or any(name_key(o) in labels for o in preset["options"]):
            continue
        panels.extend(panels_from([preset]))
    return panels


def styled_name(label: str, emoji: str, *, game: bool = False) -> str:
    if _GAME_PREFIX.match(label):
        return label
    preset = _DEFAULT_NAMES.get(name_key(label))
    if preset and (not game or _GAME_PREFIX.match(preset)):
        return preset
    prefix = _PREFIX.match(label)
    if prefix:
        emoji, label = prefix[1], label[prefix.end():]
    if game:
        result = "⊱  ۫ ׅ ✧ " + unicodedata.normalize("NFKC", label)
    else:
        text = unicodedata.normalize("NFD", label).translate(_FONT)
        result = f"˗ˏˋ{emoji or '✨'}´ˎ˗ {text}"
    if len(result.encode("utf-16-le")) > 200:
        raise PanelError("Nome decorado acima de 100 caracteres")
    return result


class RoleIndex:
    """Resolve nomes completos e mantém vínculos explícitos de categorias personalizadas."""

    def __init__(self, roles):
        self.by_id = {role.id: role for role in roles}
        self.by_name = defaultdict(list)
        for role in self.by_id.values():
            self.by_name[name_key(role.name)].append(role)

    def match(self, label: str, linked_id: str = "", *, game: bool = False):
        key = name_key(label)
        linked = self.by_id.get(int(linked_id)) if linked_id else None
        if linked and name_key(linked.name) != key:
            return linked
        matches = self.by_name.get(key, [])
        # Uma publicação antiga pode apontar para uma cópia com 🎮 ou 💬.
        if game or _GAME_PREFIX.match(label):
            originals = [r for r in matches if _GAME_PREFIX.match(r.name)]
        elif key in _PRONOUN_NAMES:
            prefix = _PRONOUN_NAMES[key].split(" ", 1)[0]
            originals = [r for r in matches if r.name.startswith(prefix)]
        else:
            originals = []
        if originals:
            if linked in originals:
                return linked
            if len(originals) > 1:
                raise PanelError(f"Há cargos repetidos para {label}. Confira o vínculo pelo ID")
            return originals[0]
        if linked and (game or key in _PRONOUN_NAMES):
            return linked
        # A primeira publicação pode ter criado o cargo simples mesmo quando
        # já havia um decorado com membros. Reutilize o decorado sem apagar o outro.
        decorated = [r for r in matches if _PREFIX.match(r.name)]
        if not decorated and linked:
            return linked
        candidates = decorated or matches
        if len(candidates) > 1:
            target = _DEFAULT_NAMES.get(key, label)
            if linked in candidates and linked.name == target:
                return linked
            raise PanelError(f"Há cargos repetidos para {label}. Confira o vínculo pelo ID")
        return candidates[0] if candidates else None
