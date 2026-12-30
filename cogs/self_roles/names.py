"""Nomes do registro. A normalização serve só para comparar, nunca para exibir."""

from __future__ import annotations

import re
import string
import unicodedata
from collections import defaultdict

from .panels import PRESETS, PanelError

_PREFIX = re.compile(r"^˗ˏˋ(.+?)´ˎ˗\s*")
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
    name = _PREFIX.sub("", name.strip(), count=1)
    normalized = unicodedata.normalize("NFKD", name).casefold()
    text = "".join(c for c in normalized if not unicodedata.combining(c))
    # Os sinais de +18, -18 e LGBTQIA+ fazem parte do nome.
    text = " ".join(text.replace("−", "-").split())
    text = re.sub(r"\s*/\s*", "/", text)
    text = re.sub(r"\s*\(a\)$", "(a)", text)
    return _ALIASES.get(text, text)


AGE_NAMES = ("˗ˏˋ🍼´ˎ˗ -18", "˗ˏˋ🥃´ˎ˗ +18")
_DEFAULT_NAMES = {name_key(label): label for panel in PRESETS for label in panel["options"]}
_DEFAULT_NAMES.update({name_key(label): label for label in AGE_NAMES})


def styled_name(label: str, emoji: str) -> str:
    preset = _DEFAULT_NAMES.get(name_key(label))
    if preset:
        return preset
    prefix = _PREFIX.match(label)
    if prefix:
        emoji, label = prefix[1], label[prefix.end():]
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

    def match(self, label: str, linked_id: str = ""):
        key = name_key(label)
        linked = self.by_id.get(int(linked_id)) if linked_id else None
        if linked and name_key(linked.name) != key:
            return linked
        matches = self.by_name.get(key, [])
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
