"""Descoberta local e registro instrumentado de cogs da referência de leitura."""
import ast
import asyncio
import hashlib
import inspect
import os
from pathlib import Path
import re
import sys
from types import SimpleNamespace
from unittest.mock import patch

import discord
from discord.ext import commands

REFERENCE = "c8a182559f5fe5c012db4bb0536e289731ae3a21"
FILES = ("bot.py", "config.py", "db.py", "cogs/**/*.py", "utility/**/*.py",
         "shared/*.json", "osaka_cd/**/*.py")
DIGEST = "b449fb27d31a3a63d72cad300fe267ec5bceb9e2552d0baebc59be645ef768f2"


def stage(reference, root):
    # A verificação ocorre sobre os mesmos bytes que serão importados em diretório privado.
    reference = reference.resolve(strict=True)
    digest = hashlib.sha256()
    files = sorted(p.relative_to(reference).as_posix() for glob in FILES for p in reference.glob(glob))
    for name in files:
        path = reference / name
        if path.resolve(strict=True) != path or not path.is_file():
            raise ValueError(f"Arquivo de referência inválido em {name}")
        data = path.read_bytes()
        digest.update(name.encode() + b"\0" + hashlib.sha256(data).digest())
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    if digest.hexdigest() != DIGEST:
        raise ValueError(f"Conjunto de fontes divergente de {REFERENCE}")
    return files


def discover(root):
    """Use somente os trechos de descoberta do bot.py já verificado, sem iniciar o bot."""
    tree = ast.parse((root / "bot.py").read_text(encoding="utf-8"))
    constants = {"SKIPPED_COG_FILES", "SKIPPED_COG_PACKAGES",
                 "COG_EXTENSION_ALIASES", "EXPLICIT_COG_EXTENSIONS"}
    definitions = [node for node in tree.body if
                   (isinstance(node, ast.Assign) and getattr(node.targets[0], "id", None) in constants)
                   or getattr(node, "name", None) == "_normalize_extension_name"]
    bot = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "BotLocal")
    definitions.extend(node for node in bot.body if getattr(node, "name", None) in
                       {"_extension_has_setup_entrypoint", "_discover_cog_extensions"})
    namespace = {"Path": Path, "re": re}
    exec(compile(ast.Module(body=definitions, type_ignores=[]), "bot.py", "exec"), namespace)
    loader = type("Loader", (), namespace)()
    loader._repo_root = root
    loader.skipped_extensions = {}
    return loader._discover_cog_extensions()


async def idle():
    pass


def allocate(cls, *args, **kwargs):
    # Cog.__new__ resolve herança, grupos e cópias por instância. __init__ e
    # cog_load abririam sessões, usariam o banco ou agendariam trabalho real.
    cog = cls.__new__(cls, *args, **kwargs)
    cog.cog_load = cog.cog_unload = idle
    if cls.__name__ == "Music":
        cog.archive = SimpleNamespace(start=lambda: None)
    return cog


def location(obj):
    return f"{Path(inspect.getfile(obj)).relative_to(Path.cwd())}:{inspect.getsourcelines(obj)[1]}"


async def register(root):
    bot = commands.Bot(command_prefix="_", intents=discord.Intents.none(), help_command=None)
    bot.settings_db = None
    bot.audio_router = object()
    registered = {}
    with patch.object(commands.CogMeta, "__call__", allocate):
        for extension in discover(root):
            before = set(bot.cogs)
            await bot.load_extension(extension)
            # A referência tem uma cog por setup. Detectar a mudança em vez de
            # atribuir comandos a um arquivo por semelhança de nome.
            name, = bot.cogs.keys() - before
            cog = bot.get_cog(name)
            prefix = {cmd.qualified_name: dict(aliases=list(cmd.aliases), hidden=cmd.hidden,
                      origin=location(cmd.callback)) for cmd in cog.walk_commands()}
            for cmd in cog.walk_commands():
                if any(bot.get_command(name) is not cmd for name in [cmd.qualified_name, *cmd.aliases]):
                    raise RuntimeError(f"Comando de prefixo fora do registro {cmd.qualified_name}")
            for event, fn in cog.get_listeners():
                if fn not in bot.extra_events[event]:
                    raise RuntimeError(f"Listener fora do registro {event}")
            listeners = [f"{event} → {fn.__name__} ({location(fn)})"
                         for event, fn in cog.get_listeners()]
            items = list(cog.walk_app_commands())
            if isinstance(cog, commands.GroupCog):
                items.append(cog.app_command)
            slash, groups = [], []
            for item in items:
                parent = item.root_parent or item
                guilds = parent._guild_ids or [None]
                for guild in guilds:
                    scope = discord.Object(id=guild) if guild else None
                    if bot.tree.get_command(parent.name, guild=scope) is not parent:
                        raise RuntimeError(f"Comando fora da árvore {item.qualified_name}")
                if isinstance(item, discord.app_commands.Group):
                    groups.append(item.qualified_name)
                else:
                    slash.append(dict(name=item.qualified_name, guild=guilds != [None],
                                      origin=location(item.callback)))
            registered[extension] = dict(name=name, origin=location(type(cog)), prefix=prefix,
                                         groups=groups, slash=slash, listeners=listeners)
    if set(registered) != set(bot.extensions):
        raise RuntimeError("Extensões carregadas fora da descoberta")
    return registered


def controls():
    from cogs.tts.aliases import get_prefixed_aliases, iter_prefix_command_kinds
    from cogs.tts.prefix import match_prefix_control_command

    result = {}
    for kind in iter_prefix_command_kinds():
        names = get_prefixed_aliases("", kind, display=False)
        for name in names:
            for prefix in ("_", "🎵"):
                found = match_prefix_control_command(prefix + name, prefix)
                if found is None or found.kind != kind:
                    raise RuntimeError(f"Alias não reconhecido {name}")
        result[kind] = names
    return result


def offline(event, _):
    if event in {"socket.connect", "socket.bind", "socket.getaddrinfo", "subprocess.Popen", "os.system"}:
        raise RuntimeError(f"Operação inesperada no registro local — {event}")


def collect(root):
    if not sys.flags.isolated or not sys.dont_write_bytecode or discord.__version__ != "2.7.1":
        raise RuntimeError("Use python -I -B com discord.py 2.7.1")
    os.environ.clear()
    os.chdir(root)
    sys.path.insert(0, str(root))
    sys.addaudithook(offline)
    registry = asyncio.run(register(root))
    from cogs.terminal_fun import ALL_SPECS
    from cogs.forms.constants import TRIGGER_WORDS_FORM, TRIGGER_WORD_CUSTOMIZE
    registry["cogs.terminal_cmd"]["subcommands"] = {s.name: s.aliases for s in ALL_SPECS}
    registry["cogs.forms"]["triggers"] = sorted({*TRIGGER_WORDS_FORM, TRIGGER_WORD_CUSTOMIZE})
    return registry, controls()
