"""Auxiliar de laboratório da #59. Uma ação local por operação admitida."""

import argparse
import asyncio
import fcntl
import json
import os
import re
import signal
import socket
import stat
import sys
import tempfile
import unicodedata
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace

import discord

# -I exclui o diretório do script e PYTHONPATH. Carregue a cog desta mesma árvore.
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from cogs.feedback.cog import FeedbackCog
from cogs.feedback.constants import OPEN_STATUSES, STATUS_IN_REVIEW, STATUS_OPEN, STATUS_RESOLVED
from cogs.feedback.views import ResolveConfirmationView


MAX_BYTES = 64 * 1024  # inclui o LF
MAX_CLIENTS = 16
MAX_MS = 3000
REFUSAL_MS = 50
IDS = ("event_id", "guild_id", "channel_id", "actor_id")
BASE = {*IDS, "v", "op", "remaining_ms"}
FEEDBACK_FIELDS = BASE | {"message_id", "protocol", "can_manage"}
HELP_FIELDS = BASE | {"bot_prefix", "source", "subject"}


def decimal(value, width=1):
    if not (isinstance(value, str) and width <= len(value) <= 20
            and value.isascii() and value.isdecimal()):
        return False
    number = int(value)
    return 0 < number < 2**64 and value == str(number).zfill(width)


def envelope(request, fields, operation):
    if not (
        isinstance(request, dict) and request.keys() == fields
        and request["op"] == operation
        and type(request["v"]) is int and request["v"] == 1
        and all(decimal(request[key]) for key in IDS)
        and type(request["remaining_ms"]) is int
        and 0 <= request["remaining_ms"] <= MAX_MS
    ):
        raise ValueError


def validate(request):
    envelope(request, FEEDBACK_FIELDS, "feedback.resolve_prompt")
    protocol = request["protocol"]
    if not (
        decimal(request["message_id"])
        and (decimal(protocol) or (
            isinstance(protocol, str) and protocol.startswith("FDB-")
            and decimal(protocol[4:], 6)
        ))
        and type(request["can_manage"]) is bool
    ):
        raise ValueError


class InvalidHelpArgument(ValueError):
    """O envelope é válido e o núcleo já reservou este evento."""


def validate_help(request):
    envelope(request, HELP_FIELDS, "help.open")
    prefix, subject = request["bot_prefix"], request["subject"]
    if not (
        request["source"] in ("prefix", "slash")
        and isinstance(prefix, str) and 1 <= len(prefix) <= 32
        and not any(char.isspace() for char in prefix)
        and (subject is None or isinstance(subject, str) and len(subject) <= 100)
        and not any(unicodedata.category(c) in ("Cc", "Cs") for c in prefix + (subject or ""))
    ):
        raise InvalidHelpArgument


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def utility_enabled():
    # O pacote v1 podia conter somente este script e cogs/feedback. Um
    # manifesto ausente ou inválido nunca habilita a segunda família.
    path = ROOT / "modules.json"
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_BYTES:
            return False
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)
    except (OSError, ValueError, RecursionError):
        return False
    if not isinstance(data, dict) or data.keys() != {"modules"}:
        return False
    modules = data["modules"]
    return isinstance(modules, dict) and {"feedback", "utility"} <= modules.keys() and all(
        re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name) and isinstance(deps, list)
        and all(isinstance(dep, str) and dep in modules for dep in deps)
        for name, deps in modules.items()
    )


class ModuleUnavailable(Exception):
    pass


# Na cog, guild_id identifica a origem do feedback. O clique pertence ao
# servidor que hospeda o fórum, identificado nesta fonte por forum_guild_id.
RECORDS = (
    dict(protocol="42", guild_id=1, forum_guild_id=1, thread_id=11,
         starter_message_id=50, status=STATUS_OPEN),
    dict(protocol="43", guild_id=1, forum_guild_id=1, thread_id=11,
         starter_message_id=51, status=STATUS_RESOLVED),
    dict(protocol="44", guild_id=1, forum_guild_id=2, thread_id=21,
         starter_message_id=60, status=STATUS_IN_REVIEW),
    dict(protocol="FDB-000045", guild_id=1, forum_guild_id=1, thread_id=11,
         starter_message_id=52, status=STATUS_OPEN),
)
current = ContextVar("feedback_interaction")


class Documents:
    async def find(self, query):
        for doc in RECORDS:
            if (doc["status"] in query["status"]["$in"]
                    and doc["starter_message_id"] > query["starter_message_id"]["$gt"]):
                yield doc.copy()

    async def find_one(self, query):
        response = current.get()
        response.queried = True
        doc = response.record
        if doc and query == {"protocol": doc["protocol"]}:
            return doc.copy()
        return None


class Response:
    """Captura a única resposta privada da cog, sem publicar ou registrar botões."""

    def __init__(self, request):
        self.binding = (
            request["protocol"], int(request["guild_id"]),
            int(request["channel_id"]), int(request["message_id"]),
        )
        self.queried = False
        self.callback = False
        self.view = None

    @property
    def record(self):
        for doc in RECORDS:
            if self.binding == (doc["protocol"], doc["forum_guild_id"],
                                doc["thread_id"], doc["starter_message_id"]):
                return doc
        return None

    def is_done(self):
        return self.view is not None

    async def send_message(self, *, view, ephemeral):
        if self.is_done() or ephemeral is not True or not isinstance(view, discord.ui.LayoutView):
            raise RuntimeError
        self.view = view

    def action(self, request):
        if not self.is_done():
            raise RuntimeError
        if isinstance(self.view, ResolveConfirmationView):
            if not (self.callback and self.queried and request["can_manage"]
                    and self.view.protocol == request["protocol"]
                    and self.view.actor_id == int(request["actor_id"])):
                raise RuntimeError
            return "resolve_confirmation"
        # A cog recusa antes de consultar a coleção se faltar permissão.
        return "unavailable" if self.queried else "denied"


def member(request):
    # A decisão autenticada do receptor vira uma permissão aceita pela cog.
    role = SimpleNamespace(permissions=discord.Permissions(manage_threads=request["can_manage"]))
    return discord.Member(
        data={"user": {"id": request["actor_id"]}, "roles": [], "flags": 0},
        guild=SimpleNamespace(id=int(request["guild_id"]), owner_id=None, default_role=role),
        state=SimpleNamespace(store_user=lambda data: discord.Object(id=data["id"])),
    )


class FeedbackService:
    def __init__(self):
        self.settings_db = SimpleNamespace(
            coll=SimpleNamespace(name="settings"), db={"settings_feedbacks": Documents()}
        )
        self.views = {}
        self.callbacks = 0
        self.cog = FeedbackCog(self)

    @classmethod
    async def create(cls):
        service = cls()
        await service.cog._restore_persistent_views()
        expected = {(doc["protocol"], doc["starter_message_id"]) for doc in RECORDS
                    if doc["status"] in OPEN_STATUSES}
        if {(v.protocol, key) for key, v in service.views.items()} != expected:
            raise RuntimeError("falha na restauração das views de feedback")
        return service

    def add_view(self, view, *, message_id):
        if not view.is_persistent():
            raise RuntimeError
        self.views[message_id] = view

    async def is_owner(self, user):
        return False

    async def prompt(self, request):
        validate(request)
        if request["remaining_ms"] == 0:
            raise TimeoutError
        return (await self._interact(request)).view

    async def respond(self, request):
        response = await self._interact(request)
        payload = dict(action=response.action(request), ephemeral=True, protocol=request["protocol"])
        return payload, response.view, response.callback

    async def _interact(self, request):
        response = Response(request)
        interaction = SimpleNamespace(user=member(request), response=response)
        protocol = request["protocol"]
        view = self.views.get(int(request["message_id"]))
        token = current.set(response)
        try:
            if response.record and view and view.protocol == protocol:
                button = next(item for item in view.walk_children()
                              if isinstance(item, discord.ui.Button)
                              and item.custom_id == f"feedback:resolve:{protocol}")
                if (button.disabled or not await button.interaction_check(interaction)
                        or not await view.interaction_check(interaction)):
                    raise RuntimeError
                self.callbacks += 1
                response.callback = True
                await button.callback(interaction)
            else:
                # Cliques antigos não têm uma view ativa. A mesma cog determina
                # a recusa, com a coleção limitada à identidade desta interação.
                await self.cog.ask_resolve_confirmation(interaction, protocol)
        finally:
            current.reset(token)
        return response


def private(path):
    info = path.parent.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError("use um diretório próprio com modo 0700")


def lock_path(path):
    return path.with_name(f".{path.name}.lock")


def bind(sock, path):
    private(path)
    # Serializa somente a abertura. Outra inicialização não pode confundir
    # um socket entre bind e listen com um abandonado após SIGKILL. O
    # supervisor já trava a pasta. Preserve o arquivo de trava entre usos.
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    lock = os.open(lock_path(path), flags, 0o600)
    try:
        info = os.fstat(lock)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1 or info.st_size):
            raise ValueError("arquivo de trava inválido")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if path.exists():
            info = path.lstat()
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                raise FileExistsError
            with socket.socket(socket.AF_UNIX) as probe:
                probe.settimeout(0.2)
                try:
                    probe.connect(str(path))
                except ConnectionRefusedError:
                    path.unlink()
                else:
                    raise FileExistsError("auxiliar já ativo")
        sock.bind(str(path))
        path.chmod(0o600)
        sock.listen(MAX_CLIENTS)
    finally:
        os.close(lock)


def error(event_id, code):
    return dict(v=1, event_id=event_id, status="error", code=code)


def encode(result):
    try:
        line = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
        if len(line) < MAX_BYTES:
            return line + b"\n"
    except (ValueError, TypeError, RecursionError):
        pass
    return json.dumps(error(result["event_id"], "internal"), separators=(",", ":")).encode() + b"\n"


async def read_line(reader):
    # O núcleo pode manter a escrita aberta enquanto aguarda a resposta.
    # O primeiro LF encerra o pedido. Rejeite qualquer sobra já recebida.
    line = bytearray()
    while len(line) < MAX_BYTES:
        chunk = await reader.read(MAX_BYTES + 1 - len(line))
        if not chunk:
            break
        line.extend(chunk)
        if b"\n" in chunk:
            if len(line) > MAX_BYTES or chunk.index(b"\n") != len(chunk) - 1:
                raise ValueError
            return line
    if line:
        raise ValueError
    return None


def check_stats(path):
    private(path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    # Aceitar a observação anterior ao reinício, sem substituir outro arquivo.
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_size > MAX_BYTES):
        raise ValueError("arquivo de observação inválido")
    previous = json.loads(path.read_bytes())
    if not isinstance(previous, dict) or previous.keys() != {
        "pid", "calls", "callbacks", "restored", "last"
    }:
        raise ValueError("arquivo de observação desconhecido")


class Server:
    def __init__(self, service, stats):
        self.service = service
        self.stats = stats
        self.active = self.calls = 0
        self.can_load_help = utility_enabled()
        self.help = None
        self.operations = {
            "feedback.resolve_prompt": (validate, lambda: service.respond),
            "help.open": (validate_help, self.load_help),
        }

    def load_help(self):
        if self.help is None:
            if not self.can_load_help:
                raise ModuleUnavailable
            # Uma tentativa por geração. O manifesto não fornece caminhos,
            # nomes de classes ou de funções para importação.
            self.can_load_help = False
            try:
                from hybrid.python.help_service import HelpService
                self.help = HelpService()
            except Exception as exc:
                raise ModuleUnavailable from exc
        return self.help.respond

    def snapshot(self, last=None):
        if self.stats is None:
            return
        check_stats(self.stats)
        data = dict(pid=os.getpid(), calls=self.calls, restored=len(self.service.views),
                    callbacks=self.service.callbacks, last=last)
        with tempfile.NamedTemporaryFile("w", dir=self.stats.parent, delete=False) as out:
            json.dump(data, out)
        os.replace(out.name, self.stats)

    async def receive(self, reader, *, busy=False):
        now = asyncio.get_running_loop().time
        start = now()
        limit = REFUSAL_MS if busy else MAX_MS
        event_id = last = None
        try:
            async with asyncio.timeout(limit / 1000):
                line = await read_line(reader)
                if not line:
                    return None
                self.calls += 1
                request = json.loads(line.decode("utf-8"), object_pairs_hook=unique)
                op = request.get("op") if isinstance(request, dict) else None
                if not isinstance(op, str) or op not in self.operations:
                    raise ValueError
                check, load = self.operations[op]
                check(request)
                event_id = request["event_id"]
                deadline = start + min(request["remaining_ms"], limit) / 1000
                if now() >= deadline:
                    raise TimeoutError
        except TimeoutError:
            result = error(event_id, "expired")
        except InvalidHelpArgument:
            # A recusa precisa corresponder ao pedido. Um ID nulo aqui
            # faria o supervisor tratar o auxiliar saudável como perdido.
            result = error(request["event_id"], "invalid_request")
        except (ValueError, RecursionError):
            result = error(event_id, "invalid_request")
        else:
            if busy:
                self.snapshot()
                return error(event_id, "busy")
            try:
                # A primeira importação é síncrona e pode consumir o prazo.
                # Não iniciar o listener se a autorização já venceu.
                respond = load()
                if now() >= deadline:
                    raise TimeoutError
                async with asyncio.timeout_at(deadline):
                    payload, view, callback = await respond(request)
                if now() >= deadline:
                    raise TimeoutError
                result = dict(v=1, event_id=event_id, status="ok", **payload)
                if self.stats is not None:
                    last = dict(action=result["action"], ephemeral=result["ephemeral"],
                                callback=callback, actor_id=getattr(view, "actor_id", None),
                                components=view.to_components())
                    if "actor_id" in payload:
                        last["actor_id"] = int(payload["actor_id"])
            except ModuleUnavailable:
                result = error(event_id, "module_unavailable")
            except TimeoutError:
                result = error(event_id, "expired")
            except Exception:
                result = error(event_id, "internal")
        self.snapshot(last)
        if result["status"] == "ok" and now() >= deadline:
            return error(event_id, "expired")
        return result

    async def connection(self, reader, writer):
        self.active += 1
        try:
            result = await self.receive(reader, busy=self.active > MAX_CLIENTS)
            if result is not None:
                writer.write(encode(result))
                await writer.drain()
        except (OSError, ValueError):
            pass
        finally:
            self.active -= 1
            writer.close()

    async def serve(self, sock):
        # Reservar a vaga ANTES do accept. Ao retomar um filho com a fila
        # cheia, fechar o 18º cliente sem ler causaria ECONNRESET no núcleo.
        # Há 16 leitores normais e uma vaga curta para busy com o ID correto.
        slots = asyncio.BoundedSemaphore(MAX_CLIENTS + 1)
        loop = asyncio.get_running_loop()
        sock.setblocking(False)

        async def handle(peer):
            try:
                reader, writer = await asyncio.open_connection(sock=peer, limit=MAX_BYTES - 1)
                await self.connection(reader, writer)
            except OSError:
                peer.close()
            finally:
                slots.release()

        async with asyncio.TaskGroup() as clients:
            while True:
                await slots.acquire()
                peer, _ = await loop.sock_accept(sock)
                clients.create_task(handle(peer))


async def run(path, stats):
    if stats is not None:
        check_stats(stats)
        if stats.resolve() in (path.resolve(), lock_path(path).resolve()):
            raise ValueError("arquivo de observação inválido")
    server = Server(await FeedbackService.create(), stats)
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    with socket.socket(socket.AF_UNIX) as sock:
        bind(sock, path)
        identity = path.stat()
        try:
            server.snapshot()
            async with asyncio.TaskGroup() as tasks:
                listener = tasks.create_task(server.serve(sock))
                await stop.wait()
                listener.cancel()
        finally:
            if path.exists() and os.path.samestat(path.lstat(), identity):
                path.unlink()


async def run_stdio():
    """Par Unix do supervisor de laboratório. Um pedido por vez, com a mesma cog."""
    server = Server(await FeedbackService.create(), None)
    while line := await asyncio.to_thread(sys.stdin.buffer.readline, MAX_BYTES + 1):
        # Uma linha truncada não pode virar o início de outro clique.
        if len(line) > MAX_BYTES or not line.endswith(b"\n"):
            return
        reader = asyncio.StreamReader(limit=MAX_BYTES)
        reader.feed_data(line)
        reader.feed_eof()
        result = await server.receive(reader)
        if result is not None:
            sys.stdout.buffer.write(encode(result))
            sys.stdout.buffer.flush()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    transport = parser.add_mutually_exclusive_group(required=True)
    transport.add_argument("--socket", type=Path)
    transport.add_argument("--stdio", action="store_true")
    parser.add_argument("--stats", type=Path)
    args = parser.parse_args()
    if args.stdio and args.stats:
        parser.error("--stats requer --socket")
    os.umask(0o177)
    asyncio.run(run_stdio() if args.stdio else run(args.socket, args.stats))
