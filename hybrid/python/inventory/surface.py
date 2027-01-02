"""Indícios estáticos por domínio. Não importam módulos adicionais da aplicação."""
import ast
from collections import defaultdict
from pathlib import PurePosixPath
import sys


def owner(name):
    """Inclui auxiliares no domínio consumidor, nunca como uma cog independente."""
    path = PurePosixPath(name)
    if path.suffix != ".py" or path.stem.startswith("test_") or any(
            part in {"testes", "tests", "runtime_telefone"} for part in path.parts):
        return None
    if name.startswith(("utility/commands/", "utility/status/", "utility/help_")):
        return "cogs.utility"
    if path.parts[0] != "cogs" or name == "cogs/__init__.py":
        return None
    key = path.parts[1].removesuffix(".py")
    if key == "tts":
        return "cogs.tts.toggle" if name == "cogs/tts/toggle.py" else "cogs.tts.cog"
    return "cogs.terminal_cmd" if key == "terminal_fun" else "cogs." + key


def label(node):
    if isinstance(node, ast.Subscript):
        return label(node.value)
    return getattr(node, "attr", getattr(node, "id", ""))


def qualified(node):
    return label(node.value) + "." + node.attr if isinstance(node, ast.Attribute) else label(node)


UI = {"LayoutView", "View", "Modal", "Button", "Select", "ChannelSelect", "RoleSelect",
      "MentionableSelect", "UserSelect", "DynamicItem", "TextInput", "CheckboxGroup",
      "RadioGroup", "FileUpload"}
DIRECT = {"ui." + key for key in UI} | {"ui.button", "ui.select"}


def scan(tree, file, evidence):
    kinds = {name: name for name in UI}
    kinds["ControlCard"] = "LayoutView"  # utility/role_menu.py
    for node in sorted(ast.walk(tree), key=lambda item: getattr(item, "lineno", 0)):
        if isinstance(node, ast.Import):
            evidence["imports"].update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.level:
            evidence["imports"].add(node.module.split(".")[0])
        elif isinstance(node, ast.ClassDef):
            for base in node.bases:
                kind = kinds.get(label(base))
                if kind:
                    kinds[node.name] = kind
                    evidence["ui"][file].append(f"{node.name} ({kind}, L{node.lineno})")
                    break
        elif isinstance(node, ast.Call):
            name = label(node.func)
            target = qualified(node.func)
            if name == "add_view":
                evidence["views"].append(f"{file}:{node.lineno}")
            elif name == "get_cog" and node.args and isinstance(node.args[0], ast.Constant):
                evidence["lookups"].add(node.args[0].value)
            elif target in DIRECT:
                evidence["inline"].add(name)
            elif target == "tasks.loop":
                evidence["loops"].append(f"{file}:{node.lineno}")
            elif name in {"create_task", "ensure_future", "_schedule_tts_background"} or target == "_supervisor.create":
                task = node.args[0] if node.args else None
                called = label(task.func) if isinstance(task, ast.Call) else ""
                evidence["tasks"][file].append(f"{called or name} (L{node.lineno})")
        elif isinstance(node, ast.keyword) and node.arg == "custom_id":
            evidence["ids"][file].append(f"{ast.unparse(node.value)} (L{node.lineno})")


def surfaces(root, files, extensions):
    result = {key: dict(imports=set(), lookups=set(), inline=set(), ui=defaultdict(list), ids=defaultdict(list),
                        views=[], loops=[], tasks=defaultdict(list)) for key in extensions}
    for name in files:
        key = owner(name)
        if key:
            tree = ast.parse((root / name).read_text(encoding="utf-8"), filename=name)
            scan(tree, name, result[key])
    for row in result.values():
        row["imports"] -= sys.stdlib_module_names | {"__future__"}
        for field in ("imports", "lookups", "inline"):
            row[field] = sorted(row[field])
    return result
