from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from datetime import datetime, timezone, timedelta
from copy import deepcopy
from weakref import WeakValueDictionary
from zoneinfo import ZoneInfo
from typing import Any, Dict, Optional

import time
import uuid

from motor.motor_asyncio import AsyncIOMotorClient

import config
from cogs.tts.prefix import validate_prefix_values
from cogs.tts.ttv import inherit_server_preferences, normalize_language, normalize_pitch, normalize_speech_rate, normalize_voice_id, normalize_voice_language, resolve_preferences


_PREFIX_FIELDS = ("bot_prefix", "atts_prefix", "teto_prefix", "edge_prefix", "gtts_prefix", "tts_prefix")


def _edits_guild_prefixes(changes, removals, migrate_gtts_from):
    return migrate_gtts_from is not None or any(k in changes or k in removals for k in _PREFIX_FIELDS)


def _guild_prefixes(guild):
    """Os cinco prefixos efetivos usados tanto na leitura como na gravação."""
    return {
        "bot_prefix": str(guild.get("bot_prefix") or "_"),
        "atts_prefix": str(guild.get("atts_prefix") or getattr(config, "TTS_ATTS_PREFIX", "%")),
        "teto_prefix": str(guild.get("teto_prefix") or getattr(config, "TTS_TETO_PREFIX", "'")),
        "edge_prefix": str(guild.get("edge_prefix") or ","),
        # Só a ausência herda o legado. Um nulo explícito usa o padrão.
        "gtts_prefix": str(guild.get("gtts_prefix", guild.get("tts_prefix")) or "."),
    }


def _tts_effect_level(value: object) -> int:
    try:
        return max(0, min(3, int(value or 0)))
    except (TypeError, ValueError):
        return 0


class _GuildEdit(dict):
    """Os chamadores antigos de música e jogos editam uma cópia como dicionário."""

    def __init__(self, source):
        super().__init__(deepcopy(dict(source)))
        self.touched = set()

    def __setitem__(self, key, value):
        self.touched.add(key)
        super().__setitem__(key, value)

    def update(self, *args, **kwargs):
        for key, value in dict(*args, **kwargs).items():
            self[key] = value

    def __delitem__(self, key):
        self.touched.add(key)
        super().__delitem__(key)

    def pop(self, key, *default):
        # Mesmo uma chave ausente no cache pode estar presente no banco.
        self.touched.add(key)
        return super().pop(key, *default)


def _tts_transition(typed, legacy, requested):
    """Calcular o corte somente na origem dos carimbos, nunca no cache local."""
    if "dashboard_revision" not in typed and "dashboard_revision" in legacy:
        # Uma condição sobre a guild tipada não protege a revisão em outro documento.
        raise ValueError("A revisão legada de TTS precisa ser reconciliada antes da escrita")

    revision = typed.get("dashboard_revision", 0)
    stamps = typed.get("dashboard_section_revisions", {})
    cut = typed.get("tts_last_disabled_revision", 0)

    def valid_number(n):
        return isinstance(n, int) and not isinstance(n, bool) and n >= 0

    if (not valid_number(revision) or not isinstance(stamps, dict)
            or any(not valid_number(n) or n > revision for n in stamps.values())):
        raise ValueError("Revisão de guild inválida")
    changed = typed.get("dashboard_changed_sections", [])
    if stamps and (
        revision not in stamps.values()
        or any(not name.strip() for name in stamps)
        or not isinstance(changed, list)
        or any(not isinstance(name, str) or stamps.get(name) != revision for name in changed)
    ):
        raise ValueError("Mapa de revisões da guild incompleto")
    tts = stamps.get("tts", 0)
    if tts and ("tts_enabled" not in typed or "tts_last_disabled_revision" not in typed):
        raise ValueError("Estado de TTS versionado incompleto")
    current = typed.get("tts_enabled", legacy.get("tts_enabled", True))
    if (not isinstance(current, bool) or not valid_number(cut) or cut > tts
            or (cut and cut == tts and current)):
        raise ValueError("Estado de TTS incompatível com a revisão")

    if requested == current:
        return {}
    next_revision = revision + 1
    return {
        "tts_enabled": requested,
        "tts_last_disabled_revision": cut if requested else next_revision,
        "dashboard_revision": next_revision,
        "dashboard_section_revisions.tts": next_revision,
        "dashboard_changed_sections": ["tts"],
        "dashboard_updated_at": int(time.time()),
    }


def _inherit_guild_section(root, original, values, unsets):
    """Materializar uma seção ausente sem enviar o pai e as folhas no mesmo update."""
    section = deepcopy(original)
    for path in (*values, *unsets):
        if not path.startswith(root + "."):
            continue
        _, *parents, field = path.split(".")
        target = section
        for parent in parents:
            target = target.setdefault(parent, {})
        if path in values:
            target[field] = values.pop(path)
        else:
            del unsets[path]
            target.pop(field, None)
    values[root] = section


class _UserProfile(dict):
    """Remember the source so concurrent edits to different fields can be merged."""

    def __init__(self, source):
        super().__init__(source)
        self.source = source

    def __getitem__(self, key):
        value = super().__getitem__(key)
        if isinstance(value, (list, dict)) and self.source.get(key) is value:
            value = deepcopy(value)
            self[key] = value
        return value

    def get(self, key, default=None):
        return self[key] if key in self else default


_VOICE_CHANNEL = "tts_voice_channel_id"
_VOICE_SESSION = "tts_voice_session_id"
_UNSPECIFIED = object()


def _gtts_key(guild):
    return "gtts_prefix" if "gtts_prefix" in guild else "tts_prefix"


class _GttsMigration:
    """Identidade compartilhada pelos modais abertos sobre a mesma escolha."""

    def __init__(self, guild, inherited):
        # Tornar explícito o mesmo símbolo herdado ou nulo já é outra escolha.
        self.key = _gtts_key(guild)
        self.value = guild.get(self.key, _UNSPECIFIED)
        self.inherited = inherited

    def matches(self, guild, inherited):
        return (self.key == _gtts_key(guild) and self.value == guild.get(self.key, _UNSPECIFIED)
                and self.inherited == inherited)


def _voice_session(doc):
    try:
        channel = int(doc.get(_VOICE_CHANNEL) or 0)
    except (TypeError, ValueError, OverflowError):
        return None
    return (channel, doc.get(_VOICE_SESSION)) if channel > 0 else None


class SettingsDB:
    class GuildPrefixError(ValueError):
        """Recusa de validação que pode ser exibida ao usuário do modal."""

    def __init__(self, uri: str, db_name: str, coll_name: str):
        self.client = AsyncIOMotorClient(uri)
        self.db = self.client[db_name]
        self.coll = self.db[coll_name]
        self.buckshot_rounds = self.db[f"{coll_name}_buckshot"]
        self.truco_history_coll = self.db[f"{coll_name}_truco_history"]
        self.guild_cache: Dict[int, Dict[str, Any]] = {}
        self.user_cache: Dict[tuple[int, int], Dict[str, Any]] = {}
        self._resolved_tts_cache: Dict[tuple[int, int], Dict[str, Any]] = {}
        self._user_tts_locks: Dict[tuple[int, int], asyncio.Lock] = {}
        self._user_tts_lock_users: Dict[tuple[int, int], int] = {}
        self._guild_write_locks = WeakValueDictionary()
        self._gtts_migrations = WeakValueDictionary()
        self._inherited_gtts: set[int] = set()
        self._tts_access_lock = asyncio.Lock()
        self._truco_history_lock = asyncio.Lock()
        self._chip_change_listeners: list[Any] = []

    def add_chip_change_listener(self, callback) -> None:
        if callable(callback) and callback not in self._chip_change_listeners:
            self._chip_change_listeners.append(callback)

    def remove_chip_change_listener(self, callback) -> None:
        self._chip_change_listeners = [item for item in self._chip_change_listeners if item != callback]

    @staticmethod
    def _chip_rank_doc_signature(doc: Dict[str, Any] | None) -> tuple[int, int, bool, str, int]:
        data = doc or {}
        try:
            chips = int(data.get("chips", 100) if data.get("chips", None) is not None else 100)
        except (TypeError, ValueError):
            chips = 100
        try:
            bonus = max(0, int(data.get("bonus_chips", 0) or 0))
        except (TypeError, ValueError):
            bonus = 0
        try:
            weekly_delta = int(data.get("chip_week_delta", 0) or 0)
        except (TypeError, ValueError):
            weekly_delta = 0
        return (
            chips,
            bonus,
            bool(data.get("has_chip_activity", False)),
            str(data.get("chip_week_key", "") or ""),
            weekly_delta,
        )

    def _notify_chip_change(self, guild_id: int, user_id: int) -> None:
        for callback in tuple(self._chip_change_listeners):
            try:
                callback(int(guild_id), int(user_id))
            except Exception as exc:
                print(f"[db] Falha ao notificar mudança de fichas: {exc}")

    async def init(self):
        await self._ensure_indexes()
        await self._cleanup_removed_tts_panel_history()
        await self._cleanup_removed_game_races()
        await self.load_cache()

    async def _cleanup_removed_tts_panel_history(self):
        """Remove o histórico legado dos painéis TTS antes de popular os caches."""
        try:
            result = await self.coll.update_many(
                {"panel_history": {"$exists": True}},
                {"$unset": {"panel_history": ""}},
            )
            modified = int(getattr(result, "modified_count", 0) or 0)
            if modified:
                print(f"[db] Histórico legado dos painéis TTS removido de {modified} documento(s).")
        except Exception as e:
            # A limpeza de compatibilidade não deve impedir o bot de iniciar.
            print(f"[db] Falha ao remover histórico legado dos painéis TTS: {e}")

    async def _cleanup_removed_game_races(self):
        """Aposenta raças removidas sem alterar saldo, estatísticas ou histórico."""
        if not config.GAMES_RACES_ENABLED:
            return
        race_fields = (
            "race_key",
            "race_active",
            "race_free_roleta_spins",
            "race_free_carta_spins",
            "race_sortudo_blessing_charges",
            "race_sortudo_blessing_started_at",
            "race_robbery_window_started_at",
            "race_robbery_uses",
            "race_mendigar_window_started_at",
            "race_mendigar_uses",
            "race_state",
        )
        try:
            result = await self.coll.update_many(
                {
                    "user_id": {"$exists": True},
                    "race_key": "vampiro",
                },
                {"$unset": {field: "" for field in race_fields}},
            )
            modified = int(getattr(result, "modified_count", 0) or 0)
            if modified:
                print(f"[db] Raça Vampiro aposentada de {modified} perfil(is).")
        except Exception as e:
            # O catálogo também rejeita a raça removida, então uma falha nesta
            # limpeza não reativa seus efeitos nem impede o bot de iniciar.
            print(f"[db] Falha ao limpar a raça Vampiro removida: {e}")

    async def _ensure_indexes(self):
        try:
            indexes = await self.coll.index_information()

            old_index = indexes.get("guild_id_1")
            if old_index and old_index.get("unique"):
                key = old_index.get("key", [])
                if key == [("guild_id", 1)]:
                    try:
                        await self.coll.drop_index("guild_id_1")
                        print("[db] Índice antigo guild_id_1 removido.")
                    except Exception as e:
                        print(f"[db] Falha ao remover índice guild_id_1: {e}")

            idx = indexes.get("guild_id_1_type_1")
            if idx:
                try:
                    await self.coll.drop_index("guild_id_1_type_1")
                    print("[db] Índice antigo guild_id_1_type_1 removido.")
                except Exception as e:
                    print(f"[db] Falha ao remover índice guild_id_1_type_1: {e}")

            await self.coll.create_index("type")
            await self.coll.create_index(
                [("guild_id", 1), ("type", 1)],
                unique=True,
                name="guild_id_1_type_1",
                partialFilterExpression={"type": "guild"},
            )
            await self.coll.create_index([("guild_id", 1), ("user_id", 1), ("type", 1)], unique=True, name="guild_id_1_user_id_1_type_1")

            # Índices do sistema de aniversários. Eles ficam no SettingsDB para
            # não depender de sincronização slash nem de estado local do cog, e
            # são compatíveis com o índice único legado (guild_id, user_id, type).
            await self.coll.create_index([("type", 1), ("guild_id", 1)], name="birthday_type_guild")
            await self.coll.create_index([("type", 1), ("guild_id", 1), ("user_id", 1)], name="birthday_entry_user")
            await self.coll.create_index([("type", 1), ("guild_id", 1), ("month", 1), ("day", 1)], name="birthday_entry_date")

            await self.coll.create_index("buckshot_receipt.round_id", sparse=True, name="buckshot_entries")
            await self.truco_history_coll.create_index(
                [("guild_id", 1), ("player_low_id", 1), ("player_high_id", 1)],
                unique=True,
                name="truco_history_guild_pair",
            )
            await self.truco_history_coll.create_index(
                [("guild_id", 1), ("updated_at", -1)],
                name="truco_history_guild_updated",
            )
        except Exception as e:
            print(f"[db] Erro ao garantir índices: {e}")

    async def load_cache(self):
        self.guild_cache.clear()
        self._inherited_gtts = set()
        if not hasattr(self, "_gtts_migrations"):
            self._gtts_migrations = WeakValueDictionary()
        self.user_cache.clear()
        if not hasattr(self, "_resolved_tts_cache"):
            self._resolved_tts_cache = {}
        self._resolved_tts_cache.clear()
        cursor = self.coll.find({}, {"_id": 0, "buckshot_receipt": 0})
        async for doc in cursor:
            doc_type = doc.get("type")
            gid = int(doc.get("guild_id", 0) or 0)
            has_user_id = doc.get("user_id") is not None

            if (doc_type == "guild" or (not doc_type and gid and not has_user_id)) and gid:
                normalized = dict(doc)
                normalized["type"] = "guild"
                existing = self.guild_cache.get(gid)
                if existing:
                    # Bases antigas podem ter um documento legado sem `type` e um
                    # documento novo `type=guild` para a mesma guild. O Mongo não
                    # garante qual vem primeiro no cursor; o merge preserva os
                    # campos do documento tipado sem perder configurações legadas.
                    if doc_type == "guild":
                        merged = {**existing, **normalized}
                    else:
                        merged = {**normalized, **existing}
                    merged["type"] = "guild"
                    self.guild_cache[gid] = merged
                else:
                    self.guild_cache[gid] = normalized
                # Guardar a origem à parte, sem acrescentar campos ao cache.
                # O tipado prevalece nas duas ordens de leitura.
                key = _gtts_key(self.guild_cache[gid])
                if key in doc:
                    if doc_type == "guild":
                        self._inherited_gtts.discard(gid)
                    elif not existing or key not in existing:
                        self._inherited_gtts.add(gid)
            elif (doc_type == "user" or (not doc_type and gid and has_user_id)) and gid and has_user_id:
                uid = int(doc["user_id"])
                doc.setdefault("type", "user")
                self.user_cache[(gid, uid)] = doc
        # Observar o resultado final, depois de combinar tipado e legado.
        for gid in list(self._gtts_migrations):
            self._current_gtts_migration(gid, self.guild_cache.get(gid, {}))

    def _current_gtts_migration(self, gid, guild, *, typed=None):
        current = self._gtts_migrations.get(gid)
        if current is None:
            return None
        key = _gtts_key(guild)
        inherited = gid in self._inherited_gtts if typed is None else key in guild and key not in typed
        if not current.matches(guild, inherited):
            # Mesmo se o símbolo voltar depois, os formulários anteriores
            # já perderam a autorização. Edições em outros campos não afetam.
            del self._gtts_migrations[gid]
            return None
        return current

    def capture_gtts_migration(self, guild_id: int) -> _GttsMigration:
        """Só os modais mantêm a referência viva, sem estado novo no Mongo."""
        guild = self.guild_cache.get(guild_id, {})
        current = self._current_gtts_migration(guild_id, guild)
        if current is None:
            current = _GttsMigration(guild, guild_id in self._inherited_gtts)
            self._gtts_migrations[guild_id] = current
        return current

    def _get_guild_doc(self, guild_id: int) -> Dict[str, Any]:
        return _GuildEdit(self.guild_cache.get(guild_id, {"type": "guild", "guild_id": guild_id}))

    async def _guild_sources(self, gid: int):
        query = {
            "guild_id": gid,
            "$or": [
                {"type": "guild"},
                # Como em load_cache, campos ausentes ou nulos não indicam
                # perfil de usuário. Bases antigas também podem ter tipo vazio.
                {"type": None, "user_id": None},
                {"type": "", "user_id": None},
            ],
        }
        typed = None
        legacy = {}
        async for doc in self.coll.find(query, {"_id": 0}):
            if doc.get("type") == "guild":
                typed = doc
            elif not doc.get("type") and doc.get("user_id") is None:
                legacy = {**doc, **legacy}
        return typed, legacy

    async def reload_guild_cache(self, guild_id: int) -> Dict[str, Any]:
        gid = int(guild_id or 0)
        if gid <= 0:
            return {}
        while True:
            before = self._gtts_migrations.get(gid)
            typed, legacy = await self._guild_sources(gid)
            active = self._gtts_migrations.get(gid)
            if active is None or active is before:
                break
            # Outra recarga pode ter terminado e servido de base para um
            # novo modal. Confirmar a leitura antes de substituir essa imagem.
        if typed is None and not legacy:
            self.guild_cache.pop(gid, None)
            merged = {}
        else:
            merged = {**legacy, **(typed or {}), "type": "guild"}
            self.guild_cache[gid] = merged
        key = _gtts_key(merged)
        if key in merged and key not in (typed or {}):
            self._inherited_gtts.add(gid)
        else:
            self._inherited_gtts.discard(gid)
        self._current_gtts_migration(gid, merged)
        self._invalidate_resolved_tts_cache(guild_id=gid)
        return merged

    async def _save_guild_doc(self, guild_id: int, updates: Dict[str, Any], *, unset=(), migrate_gtts_from=None):
        """Aplicar a intenção do chamador e publicar somente a releitura confirmada."""
        gid = int(guild_id)
        if isinstance(updates, _GuildEdit):
            if updates.get("guild_id") != gid:
                raise ValueError("Edição de outra guild")
            unset = updates.touched.difference(updates)
            updates = {k: updates[k] for k in updates.touched if k in updates}
        if not updates and not unset and migrate_gtts_from is None:
            return
        # Identidade e acesso têm escritores próprios. Só a transição abaixo
        # pode publicar os carimbos do painel a partir de uma leitura atual.
        protected = {"_id", "type", "guild_id", "user_id", "tts_access", "tts_last_disabled_revision",
                     _VOICE_CHANNEL, _VOICE_SESSION}
        for path in (*updates, *unset):
            root = path.split(".", 1)[0]
            if (root in protected or root.startswith("dashboard_")
                    or (root in _PREFIX_FIELDS and root != path)
                    or (root == "tts_enabled" and (path != root or path in unset))):
                raise ValueError(f"Campo protegido na edição da guild: {root}")

        changes = deepcopy(updates)
        removals = set(unset)
        # Serializar apenas as escritas locais desta guild. O filtro no banco
        # também precisa cobrir alterações de outros processos.
        lock = self._guild_write_locks.setdefault(gid, asyncio.Lock())
        async with lock:
            try:
                expected = await self._write_guild_changes(gid, changes, removals, migrate_gtts_from=migrate_gtts_from)
            except Exception:
                if _edits_guild_prefixes(changes, removals, migrate_gtts_from):
                    # Em recusa ou resposta perdida, reconciliar o cache sem
                    # reenviar a escrita nem atribuir o estado lido a este pedido.
                    try:
                        await self.reload_guild_cache(gid)
                    except Exception:
                        # Manter a última imagem confirmada e a exceção original.
                        pass
                raise
            confirmed = await self.reload_guild_cache(gid)
            if expected is not None:
                if any(confirmed.get(k, _UNSPECIFIED) != v for k, v in expected.items()):
                    raise RuntimeError("A releitura não confirmou a mudança de prefixos")
                self._validate_guild_prefixes(confirmed)
                if migrate_gtts_from is not None and not updates and not unset:
                    return bool(expected)

    def _validate_guild_prefixes(self, proposed, *, migrate_gtts=False):
        if any(proposed.get(k) is not None and not isinstance(proposed[k], str) for k in _PREFIX_FIELDS):
            raise self.GuildPrefixError("Um dos prefixos salvos não é texto. Confira os prefixos do servidor.")
        effective = _guild_prefixes(proposed)
        migration = {}
        if migrate_gtts:
            # O modal de um campo conserva a migração antiga. Calcular a
            # substituição nesta tentativa, nunca a partir do cache do modal.
            occupied = {v for k, v in effective.items() if k != "gtts_prefix"}
            if effective["gtts_prefix"] in occupied:
                replacement = next(p for p in (".", "!", ";", "~", "?") if p not in occupied)
                effective["gtts_prefix"] = replacement
                migration = {"gtts_prefix": replacement, "tts_prefix": replacement}
        valid, reason = validate_prefix_values(**effective)
        if not valid:
            raise self.GuildPrefixError(reason)
        return migration

    def _plan_guild_prefixes(self, typed, legacy, values, unsets, query, migrate_gtts_from):
        # O filtro protege o documento tipado. Outro documento legado entra
        # apenas como fonte de leitura e precisa permanecer estável.
        proposed = dict(legacy)
        for key in _PREFIX_FIELDS:
            if key not in typed:
                query[key] = {"$exists": False}
            else:
                # Igualdade simples com null também aceitaria um campo removido.
                raw = typed[key]
                query[key] = raw if isinstance(raw, str) else {"$exists": True, "$eq": raw}
                if raw is None or isinstance(raw, str):
                    # A igualdade do Mongo também casa um elemento de array.
                    # Um escalar nunca tem o primeiro elemento dessa lista.
                    query[f"{key}.0"] = {"$exists": False}
                if key not in unsets:
                    proposed[key] = raw
        migrate = False
        explicit_gtts = any(k in values or k in unsets for k in ("tts_prefix", "gtts_prefix"))
        if isinstance(migrate_gtts_from, _GttsMigration) and not explicit_gtts:
            # Uma leitura iniciada pelo modal antigo não pode revogar a
            # autorização de um formulário aberto enquanto ela aguardava.
            gid = query["guild_id"]
            if self._gtts_migrations.get(gid) is migrate_gtts_from:
                migrate = self._current_gtts_migration(gid, proposed, typed=typed) is migrate_gtts_from
        elif migrate_gtts_from is not None and not explicit_gtts:
            # O modal pode realocar o gTTS que mostrou ou reparar uma
            # colisão já existente, sem tomar uma escolha nova do painel.
            current = _guild_prefixes(proposed)
            gtts = current.pop("gtts_prefix")
            migrate = gtts == migrate_gtts_from or gtts in current.values()
        migration = self._validate_guild_prefixes({**proposed, **values}, migrate_gtts=migrate)
        if migration and isinstance(migrate_gtts_from, _GttsMigration):
            # Se o painel publicou entre o plano e o update, reavaliar até
            # quando o símbolo já voltou. Uma revisão alheia apenas repete o plano.
            query["dashboard_revision"] = typed.get("dashboard_revision", {"$exists": False})
        values.update(migration)
        # Confirmar inclusive a migração e o valor herdado após um $unset.
        return {k: values.get(k, legacy.get(k, _UNSPECIFIED))
                for k in _PREFIX_FIELDS if k in values or k in unsets}

    async def _write_guild_changes(self, gid, changes, removals, *, migrate_gtts_from=None):
        """Devolver os prefixos a confirmar na releitura, ou None nas demais edições."""
        identity = {"type": "guild", "guild_id": gid}
        prefixes = _edits_guild_prefixes(changes, removals, migrate_gtts_from)
        enabled = changes.pop("tts_enabled", None)
        nested = {path.split(".", 1)[0] for path in (*changes, *removals) if "." in path}
        needs_source = enabled is not None or bool(nested) or prefixes

        # Repetir apenas em conflito confirmado. Uma exceção pode ser uma
        # resposta perdida após o efeito e deve chegar ao chamador.
        for _ in range(5):
            expected = None
            values = dict(changes)
            unsets = dict.fromkeys(removals, "")
            query = dict(identity)
            if needs_source:
                source, legacy = await self._guild_sources(gid)
                typed = source or {}
                if prefixes:
                    expected = self._plan_guild_prefixes(typed, legacy, values, unsets, query, migrate_gtts_from)
                if enabled is not None:
                    values.update(_tts_transition(typed, legacy, enabled))
                    for key in ("dashboard_revision", "dashboard_section_revisions", "dashboard_changed_sections",
                                "tts_enabled", "tts_last_disabled_revision"):
                        query[key] = typed.get(key, {"$exists": False})

                # Se o objeto só existe no legado, o primeiro campo tipado
                # ocultaria seus irmãos. Inicializar só enquanto ele faltar.
                for root in nested:
                    if root not in typed and isinstance(legacy.get(root), dict):
                        query[root] = {"$exists": False}
                        _inherit_guild_section(root, legacy[root], values, unsets)
                    elif root in typed and typed[root] is None:
                        # O Mongo não cria subcampos dentro de um valor nulo.
                        query[root] = None
                        _inherit_guild_section(root, {}, values, unsets)

                if source is None and prefixes and not values:
                    # Remover um campo ausente não precisa criar a guild.
                    return expected
                if source is None and values:
                    # O índice único protege a primeira materialização. Se
                    # alguém chegou antes, refazer o plano em vez de sobrescrever.
                    if prefixes:
                        # Usar a mesma identidade de criação que o painel.
                        values["_id"] = f"guild:{gid}"
                    try:
                        result = await self.coll.update_one(identity, {"$setOnInsert": values}, upsert=True)
                    except Exception as exc:
                        if prefixes and getattr(exc, "code", None) == 11000:
                            continue  # Chave duplicada na criação concorrente.
                        raise
                    if prefixes and not getattr(result, "acknowledged", True):
                        raise RuntimeError("Criação da guild sem confirmação")
                    if result.upserted_id is not None:
                        return expected
                    if prefixes and result.matched_count != 1:
                        raise RuntimeError("Criação da guild sem confirmação")
                    continue

            update = {}
            if values:
                update["$set"] = values
            if unsets:
                update["$unset"] = unsets
            if not update:
                return expected
            conditional = query != identity
            result = await self.coll.update_one(query, update, upsert=bool(values) and not conditional)
            if prefixes and (not getattr(result, "acknowledged", True) or result.matched_count not in (0, 1)):
                raise RuntimeError("Gravação de prefixos sem confirmação")
            if not conditional or result.matched_count:
                return expected
        raise RuntimeError("Conflito persistente na edição da guild")

    def get_tts_voice_session(self, guild_id: int) -> tuple[int, str | None] | None:
        """Capturar sem esperar. Registros sem identidade continuam legíveis como (canal, None)."""
        return _voice_session(self.guild_cache.get(guild_id, {}))

    def get_tts_voice_channel_id(self, guild_id: int) -> int:
        session = self.get_tts_voice_session(guild_id)
        return session[0] if session else 0

    def iter_tts_voice_channel_ids(self) -> Dict[int, int]:
        result: Dict[int, int] = {}
        for guild_id in list(self.guild_cache.keys()):
            channel_id = self.get_tts_voice_channel_id(guild_id)
            if channel_id > 0:
                result[int(guild_id)] = channel_id
        return result

    async def set_tts_voice_channel_id(
        self, guild_id: int, channel_id: int | None, *,
        session_id: str | None = None, expected_session=_UNSPECIFIED,
    ) -> bool:
        """Registrar uma conexão ou encerrar apenas a sessão que motivou a saída.

        Uma conexão nova sem identidade recebe uma aqui. Notificações da mesma
        conexão reutilizam session_id. Reentregas de saída e restaurações devem
        passar o par original, inclusive quando a decisão foi tomada sem canal.
        """
        gid = int(guild_id)
        channel = max(0, int(channel_id or 0))
        if channel:
            if session_id is None:
                session_id = uuid.uuid4().hex
            if not isinstance(session_id, str) or not session_id.strip():
                raise ValueError("Identidade de sessão de voz inválida")
            update = {"$set": {_VOICE_CHANNEL: channel, _VOICE_SESSION: session_id}}
        else:
            # O zero tem precedência até sobre um legado inserido depois da saída.
            update = {"$set": {_VOICE_CHANNEL: 0}, "$unset": {_VOICE_SESSION: ""}}
            if expected_session is _UNSPECIFIED and gid in self.guild_cache:
                expected_session = self.get_tts_voice_session(gid)

        lock = self._guild_write_locks.setdefault(gid, asyncio.Lock())
        async with lock:
            applied = await self._write_voice_session(gid, channel, update, expected_session)
            await self.reload_guild_cache(gid)
            return applied

    async def _write_voice_session(self, gid, channel, update, expected):
        identity = {"type": "guild", "guild_id": gid}
        if channel and expected is _UNSPECIFIED:
            await self.coll.update_one(identity, update, upsert=True)
            return True

        # O filtro da voz é independente das revisões do painel. Nunca repetir
        # um conflito trocando a sessão esperada pela que acabou de entrar.
        if expected is not _UNSPECIFIED and expected is not None and expected[1] is not None:
            if not isinstance(expected[1], str) or not expected[1]:
                raise ValueError("Identidade de sessão de voz inválida")
            query = {**identity, _VOICE_CHANNEL: int(expected[0]), _VOICE_SESSION: expected[1]}
        else:
            # Na primeira escrita, o canal pode vir de um documento sem tipo.
            # Uma inserção simultânea da guild tipada nunca pode ser sobrescrita.
            typed, legacy = await self._guild_sources(gid)
            current = _voice_session({**legacy, **(typed or {})})
            if expected is _UNSPECIFIED:
                # A chamada antiga sem cache só pode remover um registro sem
                # identidade. Nunca adotar uma sessão nova para apagá-la.
                if current and current[1] is not None:
                    return False
                expected = current
            if current != expected or (not channel and current is None):
                return False
            if typed is None:
                result = await self.coll.update_one(
                    identity, {"$setOnInsert": update["$set"]}, upsert=True,
                )
                if result.upserted_id is not None:
                    return True
                # Outra configuração pode ter criado a guild sem alterar a
                # sessão herdada. Manter a condição original na guild recém-criada.
                typed, legacy = await self._guild_sources(gid)
                if typed is None or _voice_session({**legacy, **typed}) != expected:
                    return False
            query = dict(identity)
            for key in (_VOICE_CHANNEL, _VOICE_SESSION):
                query[key] = typed.get(key, {"$exists": False})
        result = await self.coll.update_one(query, update)
        return bool(result.matched_count)

    def _invalidate_resolved_tts_cache(self, *, guild_id: int | None = None, user_id: int | None = None):
        if guild_id is None and user_id is None:
            self._resolved_tts_cache.clear()
            return

        if guild_id is not None and user_id is not None:
            self._resolved_tts_cache.pop((guild_id, user_id), None)
            return

        if guild_id is not None:
            stale = [key for key in self._resolved_tts_cache if key[0] == guild_id]
            for key in stale:
                self._resolved_tts_cache.pop(key, None)


    def gincana_enabled(self, guild_id: int) -> bool:
        # A economia não possui mais uma chave geral de liga/desliga. O método
        # continua existindo para compatibilidade com os handlers antigos.
        return True

    async def set_gincana_enabled(self, guild_id: int, value: bool):
        enabled = bool(value)
        await self._save_guild_doc(guild_id, {"gincana_enabled": enabled, "anti_mzk_enabled": enabled})

    def get_gincana_input_mode(self, guild_id: int) -> str:
        g = self.guild_cache.get(int(guild_id), {}) or {}
        value = str(g.get("gincana_input_mode", "triggers") or "triggers").strip().casefold()
        return "commands" if value == "commands" else "triggers"

    async def set_gincana_input_mode(self, guild_id: int, value: str):
        mode = str(value or "triggers").strip().casefold()
        if mode not in {"triggers", "commands"}:
            mode = "triggers"
        await self._save_guild_doc(int(guild_id), {"gincana_input_mode": mode})

    def get_gincana_channel_id(self, guild_id: int) -> int:
        g = self.guild_cache.get(int(guild_id), {}) or {}
        try:
            return max(0, int(g.get("gincana_channel_id", 0) or 0))
        except (TypeError, ValueError):
            return 0

    async def set_gincana_channel_id(self, guild_id: int, channel_id: int | None):
        try:
            parsed = max(0, int(channel_id or 0))
        except (TypeError, ValueError):
            parsed = 0
        if parsed:
            await self._save_guild_doc(int(guild_id), {"gincana_channel_id": parsed})
        else:
            await self._save_guild_doc(int(guild_id), {}, unset=("gincana_channel_id",))

    def get_gincana_role_ids(self, guild_id: int) -> list[int]:
        g = self.guild_cache.get(guild_id, {})
        raw = g.get("gincana_role_ids")
        if raw is None:
            raw = g.get("anti_mzk_role_ids", []) or []
        result: list[int] = []
        for value in raw or []:
            try:
                result.append(int(value))
            except (TypeError, ValueError):
                pass
        return result

    async def add_gincana_role_id(self, guild_id: int, role_id: int) -> bool:
        role_ids = self.get_gincana_role_ids(guild_id)
        role_id = int(role_id)
        if role_id in role_ids:
            return False
        role_ids.append(role_id)
        await self._save_guild_doc(guild_id, {"gincana_role_ids": role_ids, "anti_mzk_role_ids": role_ids})
        return True

    async def remove_gincana_role_id(self, guild_id: int, role_id: int) -> bool:
        role_ids = self.get_gincana_role_ids(guild_id)
        role_id = int(role_id)
        if role_id not in role_ids:
            return False
        new_role_ids = [rid for rid in role_ids if rid != role_id]
        await self._save_guild_doc(guild_id, {"gincana_role_ids": new_role_ids, "anti_mzk_role_ids": new_role_ids})
        return True

    def get_gincana_staff_role_id(self, guild_id: int) -> int:
        g = self.guild_cache.get(guild_id, {})
        try:
            return max(0, int(g.get("gincana_staff_role_id", g.get("anti_mzk_staff_role_id", 0)) or 0))
        except Exception:
            return 0

    async def set_gincana_staff_role_id(self, guild_id: int, role_id: int | None):
        try:
            parsed = max(0, int(role_id or 0))
        except Exception:
            parsed = 0
        await self._save_guild_doc(guild_id, {"gincana_staff_role_id": parsed, "anti_mzk_staff_role_id": parsed})

    def get_gincana_focus_map(self, guild_id: int) -> Dict[int, int]:
        return dict(self._get_modo_censura_focus_map(guild_id))

    async def toggle_gincana_focus_users(self, guild_id: int, user_ids: list[int]) -> tuple[list[int], list[int], Dict[int, int]]:
        added, removed, current = await self.toggle_modo_censura_focus_users(guild_id, user_ids)
        return added, removed, current

    async def clear_gincana_focus_users(self, guild_id: int) -> Dict[int, int]:
        return await self.clear_modo_censura_focus_users(guild_id)

    async def set_gincana_focus_users(self, guild_id: int, user_ids: list[int]) -> Dict[int, int]:
        return await self.set_modo_censura_focus_users(guild_id, user_ids)

    def get_gincana_focus_sync_groups(self, guild_id: int) -> list[list[int]]:
        return self.get_modo_censura_focus_sync_groups(guild_id)

    async def sync_gincana_focus_users(self, guild_id: int, user_ids: list[int]) -> list[int]:
        return await self.sync_modo_censura_focus_users(guild_id, user_ids)

    def get_gincana_timed_effects(self, guild_id: int) -> Dict[str, Dict[str, Dict[str, Any]]]:
        g = self.guild_cache.get(int(guild_id), {}) or {}
        raw = g.get("gincana_timed_effects", {}) or {}
        result: Dict[str, Dict[str, Dict[str, Any]]] = {"pica": {}, "dj": {}, "rola": {}}
        if not isinstance(raw, dict):
            return result

        for effect_name in ("pica", "dj", "rola"):
            effect_map = raw.get(effect_name, {}) or {}
            if not isinstance(effect_map, dict):
                continue
            for key, record in effect_map.items():
                if not isinstance(record, dict):
                    continue
                cleaned = dict(record)
                try:
                    expires_at = float(cleaned.get("expires_at", 0.0) or 0.0)
                except Exception:
                    expires_at = 0.0
                if expires_at <= 0:
                    continue

                try:
                    user_id = int(cleaned.get("user_id") or 0)
                except Exception:
                    user_id = 0
                if user_id <= 0 and effect_name in {"pica", "rola"}:
                    try:
                        user_id = int(key)
                    except Exception:
                        user_id = 0
                if user_id <= 0:
                    continue

                if effect_name == "dj":
                    try:
                        channel_id = int(cleaned.get("channel_id") or 0)
                    except Exception:
                        channel_id = 0
                    if channel_id <= 0:
                        continue
                    cleaned["channel_id"] = channel_id
                    cleaned["user_id"] = user_id
                    cleaned["expires_at"] = expires_at
                    result[effect_name][str(key)] = cleaned
                else:
                    cleaned["user_id"] = user_id
                    cleaned["expires_at"] = expires_at
                    result[effect_name][str(user_id)] = cleaned
        return result

    @staticmethod
    def _gincana_effect_path(effect_name: str, key: str) -> str | None:
        effect_name = str(effect_name or "").strip()
        key = str(key)
        if effect_name not in {"pica", "dj", "rola"} or not key or "." in key or key.startswith("$") or "\x00" in key:
            return None
        return f"gincana_timed_effects.{effect_name}.{key}"

    async def set_gincana_timed_effect(self, guild_id: int, effect_name: str, key: str, record: Dict[str, Any]):
        path = self._gincana_effect_path(effect_name, key)
        if path:
            await self._save_guild_doc(int(guild_id), {path: dict(record or {})})

    async def remove_gincana_timed_effect(self, guild_id: int, effect_name: str, key: str):
        path = self._gincana_effect_path(effect_name, key)
        if path:
            await self._save_guild_doc(int(guild_id), {}, unset=(path,))

    def anti_mzk_enabled(self, guild_id: int) -> bool:
        g = self.guild_cache.get(guild_id, {})
        return bool(g.get("anti_mzk_enabled", True))

    async def set_anti_mzk_enabled(self, guild_id: int, value: bool):
        await self._save_guild_doc(guild_id, {"anti_mzk_enabled": bool(value)})

    def get_anti_mzk_role_ids(self, guild_id: int) -> list[int]:
        g = self.guild_cache.get(guild_id, {})
        raw = g.get("anti_mzk_role_ids", []) or []
        result: list[int] = []
        for value in raw:
            try:
                result.append(int(value))
            except (TypeError, ValueError):
                pass
        return result

    async def add_anti_mzk_role_id(self, guild_id: int, role_id: int) -> bool:
        role_ids = self.get_anti_mzk_role_ids(guild_id)

        role_id = int(role_id)
        if role_id in role_ids:
            return False

        role_ids.append(role_id)
        await self._save_guild_doc(guild_id, {"anti_mzk_role_ids": role_ids})
        return True

    async def remove_anti_mzk_role_id(self, guild_id: int, role_id: int) -> bool:
        role_ids = self.get_anti_mzk_role_ids(guild_id)

        role_id = int(role_id)
        if role_id not in role_ids:
            return False

        await self._save_guild_doc(guild_id, {"anti_mzk_role_ids": [rid for rid in role_ids if rid != role_id]})
        return True

    def get_anti_mzk_staff_role_id(self, guild_id: int) -> int:
        g = self.guild_cache.get(guild_id, {})
        try:
            return max(0, int(g.get("anti_mzk_staff_role_id", 0) or 0))
        except Exception:
            return 0

    async def set_anti_mzk_staff_role_id(self, guild_id: int, role_id: int | None):
        try:
            parsed = max(0, int(role_id or 0))
        except Exception:
            parsed = 0
        await self._save_guild_doc(guild_id, {"anti_mzk_staff_role_id": parsed})


    def _get_modo_censura_focus_map(self, guild_id: int) -> Dict[int, int]:
        g = self.guild_cache.get(guild_id, {})
        raw = g.get("modo_censura_focus_users", {}) or {}
        cleaned: Dict[int, int] = {}

        for key, value in raw.items():
            try:
                uid = int(key)
            except (TypeError, ValueError):
                continue

            try:
                stored_value = int(value)
            except (TypeError, ValueError):
                stored_value = 1

            cleaned[uid] = max(1, stored_value)

        return cleaned

    def get_modo_censura_focus_map(self, guild_id: int) -> Dict[int, int]:
        return dict(self._get_modo_censura_focus_map(guild_id))

    async def toggle_modo_censura_focus_users(self, guild_id: int, user_ids: list[int]) -> tuple[list[int], list[int], Dict[int, int]]:
        current = self._get_modo_censura_focus_map(guild_id)
        added: list[int] = []
        removed: list[int] = []

        for raw_uid in user_ids:
            try:
                uid = int(raw_uid)
            except (TypeError, ValueError):
                continue

            if uid in current:
                current.pop(uid, None)
                removed.append(uid)
            else:
                current[uid] = 1
                added.append(uid)

        if added or removed:
            updates = {f"modo_censura_focus_users.{uid}": current[uid] for uid in added if uid in current}
            unset = tuple(f"modo_censura_focus_users.{uid}" for uid in dict.fromkeys(removed) if uid not in current)
            await self._save_guild_doc(guild_id, updates, unset=unset)
        return added, removed, dict(current)

    async def clear_modo_censura_focus_users(self, guild_id: int) -> Dict[int, int]:
        await self._save_guild_doc(guild_id, {"modo_censura_focus_users": {}})
        return {}

    async def set_modo_censura_focus_users(self, guild_id: int, user_ids: list[int]) -> Dict[int, int]:
        cleaned: Dict[int, int] = {}
        for raw_uid in user_ids or []:
            try:
                uid = int(raw_uid)
            except (TypeError, ValueError):
                continue
            if uid <= 0:
                continue
            cleaned[uid] = 1
        await self._save_guild_doc(guild_id, {"modo_censura_focus_users": {str(uid): stored for uid, stored in cleaned.items()}})
        return dict(cleaned)

    def get_modo_censura_focus_sync_groups(self, guild_id: int) -> list[list[int]]:
        g = self.guild_cache.get(guild_id, {})
        raw = g.get("modo_censura_focus_sync_groups", []) or []
        groups: list[set[int]] = []

        if isinstance(raw, dict):
            iterable = raw.values()
        else:
            iterable = raw

        for item in iterable:
            if isinstance(item, dict):
                values = item.get("members") or item.get("user_ids") or []
            else:
                values = item
            if not isinstance(values, (list, tuple, set)):
                continue

            group: set[int] = set()
            for raw_uid in values:
                try:
                    uid = int(raw_uid)
                except (TypeError, ValueError):
                    continue
                if uid > 0:
                    group.add(uid)
            if len(group) >= 2:
                groups.append(group)

        merged: list[set[int]] = []
        for group in groups:
            overlaps = [existing for existing in merged if existing & group]
            if not overlaps:
                merged.append(set(group))
                continue
            combined = set(group)
            for existing in overlaps:
                combined.update(existing)
                merged.remove(existing)
            merged.append(combined)

        cleaned = [sorted(group) for group in merged if len(group) >= 2]
        cleaned.sort(key=lambda group: (group[0], len(group), group))
        return cleaned

    async def sync_modo_censura_focus_users(self, guild_id: int, user_ids: list[int]) -> list[int]:
        new_ids: set[int] = set()
        for raw_uid in user_ids or []:
            try:
                uid = int(raw_uid)
            except (TypeError, ValueError):
                continue
            if uid > 0:
                new_ids.add(uid)

        if len(new_ids) < 2:
            return sorted(new_ids)

        groups = [set(group) for group in self.get_modo_censura_focus_sync_groups(guild_id)]
        merged = set(new_ids)
        remaining: list[set[int]] = []
        for group in groups:
            if group & merged:
                merged.update(group)
            else:
                remaining.append(group)
        remaining.append(merged)

        cleaned = [sorted(group) for group in remaining if len(group) >= 2]
        cleaned.sort(key=lambda group: (group[0], len(group), group))
        await self._save_guild_doc(guild_id, {"modo_censura_focus_sync_groups": cleaned})
        return sorted(merged)

    def _tts_access_rules(self, guild_id: int) -> dict[str, Any]:
        stored = self.guild_cache.get(guild_id, {}).get("tts_access")
        stored = stored if isinstance(stored, dict) else {}
        raw_ids = stored.get("ignored_ids")
        ignored_ids = set()
        if isinstance(raw_ids, list):
            for value in raw_ids:
                if not isinstance(value, (str, int)):
                    continue
                text = str(value)
                if 1 <= len(text) <= 20 and text.isdecimal() and 0 < int(text) < 2**64:
                    ignored_ids.add(int(text))
        return {"voice_required": stored.get("voice_required") is not False, "ignored_ids": ignored_ids}

    async def _save_tts_access_rules(self, guild_id: int, rules: dict[str, Any], *, legacy_enabled: bool | None = None):
        updates: dict[str, Any] = {"tts_access": {
            "voice_required": rules["voice_required"],
            "ignored_ids": [str(value) for value in sorted(rules["ignored_ids"])],
        }}
        if legacy_enabled is not None:
            updates["ignored_tts_role_enabled"] = legacy_enabled
        await self.coll.update_one({"type": "guild", "guild_id": guild_id}, {"$set": updates}, upsert=True)
        doc = self._get_guild_doc(guild_id)
        doc.update(updates)
        self.guild_cache[guild_id] = dict(doc)

    async def set_tts_voice_required(self, guild_id: int, required: bool) -> None:
        async with self._tts_access_lock:
            rules = self._tts_access_rules(guild_id)
            rules["voice_required"] = required
            await self._save_tts_access_rules(guild_id, rules)

    async def toggle_tts_ignored_target(self, guild_id: int, target_id: int) -> bool:
        async with self._tts_access_lock:
            rules = self._tts_access_rules(guild_id)
            ignored = rules["ignored_ids"]
            legacy_role = target_id == self.get_ignored_tts_role_id(guild_id)
            enabled = not (target_id in ignored or (legacy_role and self.get_ignored_tts_role_enabled(guild_id)))
            if enabled and not legacy_role:
                ignored.add(target_id)
            else:
                ignored.discard(target_id)
            await self._save_tts_access_rules(guild_id, rules, legacy_enabled=enabled if legacy_role else None)
            return enabled

    def get_guild_tts_defaults(self, guild_id: int) -> Dict[str, Any]:
        g = self.guild_cache.get(guild_id, {})
        tts = g.get("tts_defaults", {}) or {}
        access = self._tts_access_rules(guild_id)
        return {
            "enabled": bool(g.get("tts_enabled", True)),
            "voice_required": access["voice_required"],
            "ignored_tts_target_ids": sorted(access["ignored_ids"]),
            "engine": str(tts.get("engine", "") or ""),
            "voice": str(tts.get("voice", "") or ""),
            "language": str(tts.get("language", "") or ""),
            "rate": str(tts.get("rate", "") or ""),
            "pitch": str(tts.get("pitch", "") or ""),
            "android_voice": str(tts.get("android_voice", "") or ""),
            "android_language": str(tts.get("android_language", "") or ""),
            "android_rate": str(tts.get("android_rate", "") or ""),
            "android_pitch": str(tts.get("android_pitch", "") or ""),
            "piper_voice": config.TTS_PIPER_MODEL_NAME if tts.get("piper_voice") else "",
            "piper_speed": str(tts.get("piper_speed", "") or ""),
            "piper_pitch": str(tts.get("piper_pitch", "") or ""),
            "ttv_voice_id": str(tts.get("ttv_voice_id", "") or ""),
            "ttv_language": str(tts.get("ttv_language", "") or ""),
            "ttv_pitch_semitones": str(tts.get("ttv_pitch_semitones", "") if tts.get("ttv_pitch_semitones") is not None else ""),
            "ttv_speech_rate": str(tts.get("ttv_speech_rate", "") if tts.get("ttv_speech_rate") is not None else ""),
            "teto_pitch_semitones": str(tts.get("teto_pitch_semitones", "") if tts.get("teto_pitch_semitones") is not None else ""),
            **_guild_prefixes(g),
            "tts_prefix": str(g.get("tts_prefix", ",") or ","),
            "speech_limit_seconds": int(g.get("speech_limit_seconds", 30) or 30),
            "announce_author": bool(g.get("announce_author_enabled", False)),
            "auto_leave": True,
            "ignored_tts_role_id": int(g.get("ignored_tts_role_id", 0) or 0),
            # Migração suave: servidores antigos tinham apenas o ID.
            # Se já havia cargo salvo e não existe flag explícita, mantemos ativo
            # para preservar o comportamento anterior.
            "ignored_tts_role_enabled": bool(g.get("ignored_tts_role_enabled", bool(int(g.get("ignored_tts_role_id", 0) or 0)))),
        }

    async def set_guild_tts_defaults(
        self,
        guild_id: int,
        *,
        enabled: Optional[bool] = None,
        engine: Optional[str] = None,
        voice: Optional[str] = None,
        language: Optional[str] = None,
        rate: Optional[str] = None,
        pitch: Optional[str] = None,
        android_voice: Optional[str] = None,
        android_language: Optional[str] = None,
        android_rate: Optional[str] = None,
        android_pitch: Optional[str] = None,
        piper_voice: Optional[str] = None,
        piper_speed: Optional[str] = None,
        piper_pitch: Optional[str] = None,
        bot_prefix: Optional[str] = None,
        tts_prefix: Optional[str] = None,
        atts_prefix: Optional[str] = None,
        teto_prefix: Optional[str] = None,
        gtts_prefix: Optional[str] = None,
        edge_prefix: Optional[str] = None,
        speech_limit_seconds: Optional[int] = None,
        announce_author: Optional[bool] = None,
        auto_leave: Optional[bool] = None,
        ignored_tts_role_id: Optional[int] = None,
        ignored_tts_role_enabled: Optional[bool] = None,
        migrate_gtts_from: str | _GttsMigration | None = None,
    ):
        """Aplicar só os ajustes informados.

        migrate_gtts_from identifica a escolha da abertura do modal simples
        ou o símbolo a migrar nas chamadas legadas.
        Ao pedir somente a migração, retorna se houve mudança confirmada.
        """
        doc = {}
        tts = {}

        if enabled is not None:
            doc["tts_enabled"] = bool(enabled)
        if engine is not None:
            tts["engine"] = engine
        if voice is not None:
            tts["voice"] = voice
        if language is not None:
            tts["language"] = language
        if rate is not None:
            tts["rate"] = rate
        if pitch is not None:
            tts["pitch"] = pitch
        if android_voice is not None:
            tts["android_voice"] = android_voice
        if android_language is not None:
            tts["android_language"] = android_language
        if android_rate is not None:
            tts["android_rate"] = android_rate
        if android_pitch is not None:
            tts["android_pitch"] = android_pitch
        if piper_voice is not None:
            tts["piper_voice"] = config.TTS_PIPER_MODEL_NAME if piper_voice else ""
        if piper_speed is not None:
            tts["piper_speed"] = piper_speed
        if piper_pitch is not None:
            tts["piper_pitch"] = piper_pitch
        if bot_prefix is not None:
            doc["bot_prefix"] = str(bot_prefix or "_")[:8]
        if tts_prefix is not None:
            doc["tts_prefix"] = str(tts_prefix or ",")[:8]
        if atts_prefix is not None:
            doc["atts_prefix"] = str(atts_prefix or getattr(config, "TTS_ATTS_PREFIX", "%"))[:8]
        if teto_prefix is not None:
            doc["teto_prefix"] = str(teto_prefix or getattr(config, "TTS_TETO_PREFIX", "'"))[:8]
        if gtts_prefix is not None:
            doc["gtts_prefix"] = str(gtts_prefix or ".")[:8]
        if edge_prefix is not None:
            doc["edge_prefix"] = str(edge_prefix or ",")[:8]
        if speech_limit_seconds is not None:
            try:
                doc["speech_limit_seconds"] = max(1, min(600, int(speech_limit_seconds)))
            except Exception:
                doc["speech_limit_seconds"] = 30
        if announce_author is not None:
            doc["announce_author_enabled"] = bool(announce_author)
        if auto_leave is not None:
            # Kept for callers of older Discord panels; leaving an empty call
            # is now mandatory, including servers that saved False before.
            doc["auto_leave_enabled"] = True
        if ignored_tts_role_id is not None:
            try:
                doc["ignored_tts_role_id"] = max(0, int(ignored_tts_role_id or 0))
            except Exception:
                doc["ignored_tts_role_id"] = 0
        if ignored_tts_role_enabled is not None:
            doc["ignored_tts_role_enabled"] = bool(ignored_tts_role_enabled)

        doc.update({f"tts_defaults.{name}": value for name, value in tts.items()})
        return await self._save_guild_doc(guild_id, doc, migrate_gtts_from=migrate_gtts_from)

    def get_ignored_tts_role_id(self, guild_id: int) -> int:
        g = self.guild_cache.get(guild_id, {})
        try:
            return max(0, int(g.get("ignored_tts_role_id", 0) or 0))
        except Exception:
            return 0

    def get_ignored_tts_role_enabled(self, guild_id: int) -> bool:
        g = self.guild_cache.get(guild_id, {})
        # Migração suave: se a flag ainda não existe, um cargo salvo antigo fica ativo.
        if "ignored_tts_role_enabled" not in g:
            return bool(self.get_ignored_tts_role_id(guild_id))
        return bool(g.get("ignored_tts_role_enabled", False))

    async def set_ignored_tts_role_id(self, guild_id: int, role_id: int | None):
        try:
            parsed = max(0, int(role_id or 0))
        except Exception:
            parsed = 0
        updates = {"ignored_tts_role_id": parsed}
        if parsed > 0:
            updates["ignored_tts_role_enabled"] = True
        await self._save_guild_doc(guild_id, updates)

    async def set_ignored_tts_role_enabled(self, guild_id: int, enabled: bool):
        await self._save_guild_doc(guild_id, {"ignored_tts_role_enabled": bool(enabled)})


    def get_voice_moderation_settings(self, guild_id: int) -> Dict[str, Any]:
        g = self.guild_cache.get(guild_id, {})
        raw = g.get("voice_moderation", {}) or {}

        def _get_int(key: str, default: int, minimum: int, maximum: int) -> int:
            try:
                return max(minimum, min(maximum, int(raw.get(key, default) or default)))
            except Exception:
                return default

        def _get_float(key: str, default: float, minimum: float, maximum: float) -> float:
            try:
                return max(minimum, min(maximum, float(raw.get(key, default) or default)))
            except Exception:
                return default

        return {
            "enabled": bool(raw.get("enabled", False)),
            "disconnect_enabled": bool(raw.get("disconnect_enabled", True)),
            "threshold_rms": _get_int("threshold_rms", 4500, 500, 30000),
            "hits_to_trigger": _get_int("hits_to_trigger", 3, 1, 20),
            "window_seconds": _get_float("window_seconds", 1.2, 0.2, 10.0),
            "cooldown_seconds": _get_float("cooldown_seconds", 12.0, 1.0, 600.0),
            "max_intensity": _get_int("max_intensity", 11752, 3000, 32768),
        }

    async def update_voice_moderation_settings(
        self,
        guild_id: int,
        *,
        enabled: Optional[bool] = None,
        disconnect_enabled: Optional[bool] = None,
        threshold_rms: Optional[int] = None,
        hits_to_trigger: Optional[int] = None,
        window_seconds: Optional[float] = None,
        cooldown_seconds: Optional[float] = None,
        max_intensity: Optional[int] = None,
    ):
        updates: Dict[str, Any] = {}
        if enabled is not None:
            updates["voice_moderation.enabled"] = bool(enabled)
        if disconnect_enabled is not None:
            updates["voice_moderation.disconnect_enabled"] = bool(disconnect_enabled)
        for name, value, convert, minimum, maximum in (
            ("threshold_rms", threshold_rms, int, 500, 30000),
            ("hits_to_trigger", hits_to_trigger, int, 1, 20),
            ("window_seconds", window_seconds, float, 0.2, 10.0),
            ("cooldown_seconds", cooldown_seconds, float, 1.0, 600.0),
            ("max_intensity", max_intensity, int, 3000, 32768),
        ):
            if value is None:
                continue
            try:
                updates[f"voice_moderation.{name}"] = max(minimum, min(maximum, convert(value)))
            except (TypeError, ValueError, OverflowError):
                continue
        if updates:
            await self._save_guild_doc(guild_id, updates)

    async def set_voice_moderation_enabled(self, guild_id: int, value: bool):
        await self.update_voice_moderation_settings(guild_id, enabled=bool(value))



    def _get_user_doc(self, guild_id: int, user_id: int) -> Dict[str, Any]:
        return _UserProfile(self.user_cache.get((guild_id, user_id), {"type": "user", "guild_id": guild_id, "user_id": user_id}))

    def _cache_user_profile(self, guild_id, user_id, doc):
        key = (guild_id, user_id)
        previous = self._chip_rank_doc_signature(self.user_cache.get(key))
        self.user_cache[key] = dict(doc)
        self._invalidate_resolved_tts_cache(guild_id=guild_id, user_id=user_id)
        if previous != self._chip_rank_doc_signature(doc):
            self._notify_chip_change(guild_id, user_id)

    async def _save_user_doc(
        self, guild_id: int, user_id: int, doc: Dict[str, Any], *, unset_fields: tuple[str, ...] = (),
    ):
        identity = {"type": "user", "guild_id": guild_id, "user_id": user_id}
        async with self._user_tts_write_lock(guild_id, user_id):
            latest = self.user_cache.get((guild_id, user_id), {})
            source = getattr(doc, "source", None)
            merged = dict(doc)
            if source is not None and source is not latest:
                changes = {k: v for k, v in doc.items() if k not in source or source[k] != v}
                fields = ("chips", "bonus_chips", "race_skill_coinflip_temp_bonus", "race_skill_coinflip_temp_expires_at")
                if any(k in changes and source.get(k) != latest.get(k) for k in fields):
                    raise RuntimeError("O saldo mudou durante a operação.")
                # Game counters and the chip ledger can be appended by other commands
                # while a Buckshot receipt is being committed for the same player.
                if "game_stats" in changes and latest.get("game_stats") != source.get("game_stats"):
                    stats = dict(latest.get("game_stats") or {})
                    before = source.get("game_stats") or {}
                    for name, value in changes["game_stats"].items():
                        delta = int(value) - int(before.get(name, 0) or 0)
                        if delta:
                            stats[name] = max(0, int(stats.get(name, 0) or 0) + delta)
                    changes["game_stats"] = stats
                if "chip_history" in changes and latest.get("chip_history") != source.get("chip_history"):
                    before = source.get("chip_history") or []
                    history = list(latest.get("chip_history") or [])
                    history.extend(entry for entry in changes["chip_history"] if entry not in before and entry not in history)
                    changes["chip_history"] = history[-CHIP_HISTORY_MAX_ENTRIES:]
                for name, week in (("chip_week_delta", "chip_week_key"), ("weekly_points", "weekly_points_week")):
                    if name in changes and doc.get(week) == latest.get(week):
                        previous = source.get(name, 0) if source.get(week) == doc.get(week) else 0
                        changes[name] += int(latest.get(name, 0) or 0) - int(previous or 0)
                merged = {**latest, **changes}
            clean_unsets = {k: "" for k in unset_fields if k not in doc and k != "buckshot_receipt"}
            for key in clean_unsets:
                merged.pop(key, None)
            merged.update(identity)
            merged.pop("buckshot_receipt", None)
            update = {"$set": merged}
            if clean_unsets:
                update["$unset"] = clean_unsets
            await self.coll.update_one(identity, update, upsert=True)
            self._cache_user_profile(guild_id, user_id, merged)

    async def clear_user_game_achievements(self, guild_id: int, user_id: int) -> None:
        key = (int(guild_id), int(user_id))
        cached = dict(self.user_cache.get(key, {}))
        cached.pop("game_achievements", None)
        if cached:
            self.user_cache[key] = cached
        await self.coll.update_one(
            {"type": "user", "guild_id": int(guild_id), "user_id": int(user_id)},
            {"$unset": {"game_achievements": ""}},
            upsert=False,
        )

    def get_user_tts(self, guild_id: int, user_id: int) -> Dict[str, Any]:
        u = self.user_cache.get((guild_id, user_id), {})
        tts = u.get("tts", {}) or {}
        return {
            "engine": str(tts.get("engine", "") or ""),
            "voice": str(tts.get("voice", "") or ""),
            "language": str(tts.get("language", "") or ""),
            "rate": str(tts.get("rate", "") or ""),
            "pitch": str(tts.get("pitch", "") or ""),
            "android_voice": str(tts.get("android_voice", "") or ""),
            "android_language": str(tts.get("android_language", "") or ""),
            "android_rate": str(tts.get("android_rate", "") or ""),
            "android_pitch": str(tts.get("android_pitch", "") or ""),
            "piper_voice": config.TTS_PIPER_MODEL_NAME if tts.get("piper_voice") else "",
            "piper_speed": str(tts.get("piper_speed", "") or ""),
            "piper_pitch": str(tts.get("piper_pitch", "") or ""),
            "teto_pitch_semitones": str(
                tts.get("teto_pitch_semitones", "") if tts.get("teto_pitch_semitones") is not None else ""
            ),
            "ttv_voice_id": str(tts.get("ttv_voice_id", "") or ""),
            "ttv_melody_id": str(tts.get("ttv_melody_id", "") or ""),
            "ttv_random_cd": tts.get("ttv_random_cd") is True,
            "ttv_language": str(tts.get("ttv_language", "") or ""),
            "ttv_pitch_semitones": str(
                tts.get("ttv_pitch_semitones", "") if tts.get("ttv_pitch_semitones") is not None else ""
            ),
            "ttv_speech_rate": str(
                tts.get("ttv_speech_rate", "") if tts.get("ttv_speech_rate") is not None else ""
            ),
            "advanced_nightcore_level": str(tts.get("advanced_nightcore_level", "") or ""),
            "advanced_slowed_level": str(tts.get("advanced_slowed_level", "") or ""),
            "advanced_reverb_level": str(tts.get("advanced_reverb_level", "") or ""),
            "speaker_name": str(tts.get("speaker_name", "") or ""),
        }

    @asynccontextmanager
    async def _user_tts_write_lock(self, guild_id: int, user_id: int):
        # Register both the holder and queued callers before the first await.
        # Removing a lock merely because its holder finished would let a new
        # caller bypass an already queued edit for the same user.
        locks = getattr(self, "_user_tts_locks", None)
        if locks is None:
            locks = self._user_tts_locks = {}
        users = getattr(self, "_user_tts_lock_users", None)
        if users is None:
            users = self._user_tts_lock_users = {}
        key = (guild_id, user_id)
        lock = locks.setdefault(key, asyncio.Lock())
        users[key] = users.get(key, 0) + 1
        try:
            async with lock:
                uncertain = getattr(self, "_uncertain_profiles", None)
                if uncertain is None:
                    uncertain = self._uncertain_profiles = set()
                if key in uncertain:
                    identity = {"type": "user", "guild_id": guild_id, "user_id": user_id}
                    stored = await self.coll.find_one(identity, {"_id": 0, "buckshot_receipt": 0})
                    if stored is not None:
                        self._cache_user_profile(guild_id, user_id, {k: v for k, v in stored.items() if k not in {"_id", "buckshot_receipt"}})
                    uncertain.discard(key)
                yield
        finally:
            remaining = users[key] - 1
            if remaining:
                users[key] = remaining
            else:
                users.pop(key, None)
                if locks.get(key) is lock:
                    locks.pop(key, None)

    async def set_user_tts(
        self,
        guild_id: int,
        user_id: int,
        *,
        engine: Optional[str] = None,
        voice: Optional[str] = None,
        language: Optional[str] = None,
        rate: Optional[str] = None,
        pitch: Optional[str] = None,
        android_voice: Optional[str] = None,
        android_language: Optional[str] = None,
        android_rate: Optional[str] = None,
        android_pitch: Optional[str] = None,
        piper_voice: Optional[str] = None,
        piper_speed: Optional[str] = None,
        piper_pitch: Optional[str] = None,
        teto_pitch_semitones: Optional[str] = None,
        ttv_voice_id: Optional[str] = None,
        ttv_melody_id: Optional[str] = None,
        ttv_random_cd: Optional[bool] = None,
        ttv_language: Optional[str] = None,
        ttv_pitch_semitones: Optional[str] = None,
        ttv_speech_rate: Optional[float] = None,
        advanced_nightcore_level: Optional[int] = None,
        advanced_slowed_level: Optional[int] = None,
        advanced_reverb_level: Optional[int] = None,
        speaker_name: Optional[str] = None,
    ):
        async with self._user_tts_write_lock(guild_id, user_id):
            # Validate the complete TTV edit before mutating caches or calling Mongo.
            # The legacy argument remains accepted during the gradual UI migration.
            ttv_updates: Dict[str, Any] = {}
            if ttv_melody_id is not None:
                from cogs.tts.melodies import normalize_melody_id
                ttv_updates["ttv_melody_id"] = normalize_melody_id(ttv_melody_id)
            if ttv_random_cd is not None:
                if type(ttv_random_cd) is not bool:
                    raise ValueError("O modo de CD aleatório deve estar ligado ou desligado.")
                ttv_updates["ttv_random_cd"] = ttv_random_cd
            if ttv_voice_id is not None:
                ttv_updates["ttv_voice_id"] = normalize_voice_id(ttv_voice_id)
            if ttv_language is not None:
                ttv_updates["ttv_language"] = normalize_language(ttv_language)
            pitch_update = ttv_pitch_semitones if ttv_pitch_semitones is not None else teto_pitch_semitones
            if pitch_update is not None:
                normalized_pitch = normalize_pitch(pitch_update) if str(pitch_update).strip() else ""
                ttv_updates["ttv_pitch_semitones"] = normalized_pitch
                ttv_updates["teto_pitch_semitones"] = normalized_pitch
            if ttv_speech_rate is not None:
                ttv_updates["ttv_speech_rate"] = normalize_speech_rate(ttv_speech_rate)

            key = (guild_id, user_id)
            doc = dict(self.user_cache.get(key, {"type": "user", "guild_id": guild_id, "user_id": user_id}))
            tts = dict(doc.get("tts", {}) or {})
            if ttv_voice_id is not None or ttv_language is not None:
                # Validate the merged pair before saving any part of a personal
                # edit. Native Portuguese recordings cannot inherit English.
                effective_ttv = inherit_server_preferences(
                    {**tts, **ttv_updates}, self.get_guild_tts_defaults(guild_id),
                    default_pitch=getattr(config, "TTS_TETO_DEFAULT_PITCH_SEMITONES", 0.0),
                )
                normalize_voice_language(effective_ttv.get("ttv_voice_id"), effective_ttv.get("ttv_language"))
            # A manually selected CD restores the user's fixed choice. Random draws
            # are frozen only in their synthesis payload and never write this field.
            if ttv_melody_id is not None and ttv_random_cd is None and tts.get("ttv_random_cd") is True:
                ttv_updates["ttv_random_cd"] = False

            if engine is not None:
                tts["engine"] = engine
            if voice is not None:
                tts["voice"] = voice
            if language is not None:
                tts["language"] = language
            if rate is not None:
                tts["rate"] = rate
            if pitch is not None:
                tts["pitch"] = pitch
            if android_voice is not None:
                tts["android_voice"] = android_voice
            if android_language is not None:
                tts["android_language"] = android_language
            if android_rate is not None:
                tts["android_rate"] = android_rate
            if android_pitch is not None:
                tts["android_pitch"] = android_pitch
            if piper_voice is not None:
                tts["piper_voice"] = config.TTS_PIPER_MODEL_NAME if piper_voice else ""
            if piper_speed is not None:
                tts["piper_speed"] = piper_speed
            if piper_pitch is not None:
                tts["piper_pitch"] = piper_pitch
            tts.update(ttv_updates)

            if advanced_nightcore_level is not None:
                tts["advanced_nightcore_level"] = _tts_effect_level(advanced_nightcore_level)
            if advanced_slowed_level is not None:
                tts["advanced_slowed_level"] = _tts_effect_level(advanced_slowed_level)
            if advanced_reverb_level is not None:
                tts["advanced_reverb_level"] = _tts_effect_level(advanced_reverb_level)
            if speaker_name is not None:
                cleaned_speaker_name = str(speaker_name or "").strip()
                if cleaned_speaker_name:
                    tts["speaker_name"] = cleaned_speaker_name
                else:
                    tts.pop("speaker_name", None)

            doc["type"] = "user"
            doc["guild_id"] = guild_id
            doc["user_id"] = user_id
            doc["tts"] = tts
            await self.coll.update_one(
                {"type": "user", "guild_id": guild_id, "user_id": user_id},
                {"$set": doc},
                upsert=True,
            )
            self.user_cache[key] = doc
            self._invalidate_resolved_tts_cache(guild_id=guild_id, user_id=user_id)

    async def reset_user_tts(self, guild_id: int, user_id: int) -> bool:
        async with self._user_tts_write_lock(guild_id, user_id):
            key = (guild_id, user_id)
            doc = dict(self.user_cache.get(key, {"type": "user", "guild_id": guild_id, "user_id": user_id}))
            had_tts = bool((doc.get("tts", {}) or {}))
            doc.pop("tts", None)

            def _has_meaningful_value(value: Any) -> bool:
                if value in (None, "", [], {}):
                    return False
                if isinstance(value, dict):
                    return any(_has_meaningful_value(v) for v in value.values())
                if isinstance(value, (list, tuple, set)):
                    return any(_has_meaningful_value(v) for v in value)
                return True

            keep_doc = False
            for field, value in doc.items():
                if field in {"type", "guild_id", "user_id"}:
                    continue
                if _has_meaningful_value(value):
                    keep_doc = True
                    break

            if keep_doc:
                doc["type"] = "user"
                doc["guild_id"] = guild_id
                doc["user_id"] = user_id
                await self.coll.update_one(
                    {"type": "user", "guild_id": guild_id, "user_id": user_id},
                    {"$unset": {"tts": ""}, "$set": doc},
                    upsert=True,
                )
                self.user_cache[key] = doc
            else:
                await self.coll.delete_one({"type": "user", "guild_id": guild_id, "user_id": user_id})
                self.user_cache.pop(key, None)

            self._invalidate_resolved_tts_cache(guild_id=guild_id, user_id=user_id)
            return had_tts

    def resolve_tts(self, guild_id: int, user_id: int) -> Dict[str, Any]:
        cache_key = (guild_id, user_id)
        cached = self._resolved_tts_cache.get(cache_key)
        if cached is not None:
            return dict(cached)

        user = self.get_user_tts(guild_id, user_id)
        guild = self.get_guild_tts_defaults(guild_id)

        from cogs.tts.policy_rust import optional as native_policy
        native, resolved = native_policy(
            "resolve_tts", personal=user, server=guild,
            default_pitch=getattr(config, "TTS_TETO_DEFAULT_PITCH_SEMITONES", 0.0),
        )
        if native:
            # A política Rust ainda desconhece os campos específicos do Piper.
            # Mesclá-los aqui mantém o mesmo resultado com backend Python/Rust.
            resolved = dict(resolved or {})
            resolved["piper_voice"] = config.TTS_PIPER_MODEL_NAME
            for key, default in (("piper_speed", "1.0"), ("piper_pitch", "0")):
                resolved[key] = str(user.get(key) or guild.get(key) or default)
            self._resolved_tts_cache[cache_key] = dict(resolved)
            return resolved

        def pick(key: str, fallback: str) -> str:
            return (user.get(key) or "").strip() or (guild.get(key) or "").strip() or fallback

        engine = pick("engine", "gtts").lower().replace("-", "_")
        if engine in {"atts", "android", "android_tts", "native", "native_android"}:
            engine = "android_native"
        if engine not in ("android_native", "edge", "gtts"):
            engine = "gtts"

        resolved = {
            "engine": engine,
            "voice": pick("voice", "pt-BR-FranciscaNeural"),
            "language": pick("language", "pt-br"),
            "rate": pick("rate", "+0%"),
            "pitch": pick("pitch", "+0Hz"),
            "android_voice": pick("android_voice", ""),
            "android_language": pick("android_language", "pt-BR"),
            "android_rate": pick("android_rate", "1.0"),
            "android_pitch": pick("android_pitch", "1.0"),
            "piper_voice": config.TTS_PIPER_MODEL_NAME,
            "piper_speed": pick("piper_speed", "1.0"),
            "piper_pitch": pick("piper_pitch", "0"),
            "teto_pitch_semitones": pick(
                "teto_pitch_semitones",
                str(getattr(config, "TTS_TETO_DEFAULT_PITCH_SEMITONES", 0.0)),
            ),
            # Efeitos avançados são pessoais para Edge, gTTS e TTV.
            # Não entram nos defaults da guild para evitar alterar TTS alheio.
            "advanced_nightcore_level": str(user.get("advanced_nightcore_level", "") or "0"),
            "advanced_slowed_level": str(user.get("advanced_slowed_level", "") or "0"),
            "advanced_reverb_level": str(user.get("advanced_reverb_level", "") or "0"),
            "speaker_name": str(user.get("speaker_name", "") or ""),
            "bot_prefix": str(guild.get("bot_prefix", "_") or "_"),
            "tts_prefix": str(guild.get("tts_prefix", ",") or ","),
            "atts_prefix": str(guild.get("atts_prefix", getattr(config, "TTS_ATTS_PREFIX", "%")) or getattr(config, "TTS_ATTS_PREFIX", "%")),
            "teto_prefix": str(guild.get("teto_prefix", getattr(config, "TTS_TETO_PREFIX", "'")) or getattr(config, "TTS_TETO_PREFIX", "'")),
            "gtts_prefix": str(guild.get("gtts_prefix", guild.get("tts_prefix", ".")) or "."),
            "edge_prefix": str(guild.get("edge_prefix", ",") or ","),
            "speech_limit_seconds": int(guild.get("speech_limit_seconds", 30) or 30),
        }
        ttv_values = inherit_server_preferences(
            user, guild, default_pitch=getattr(config, "TTS_TETO_DEFAULT_PITCH_SEMITONES", 0.0),
        )
        # Invalid saved TTV selections must never be silently replaced. Keep
        # them for the TTV route to reject, without preventing Edge/gTTS use.
        ttv_preferences = resolve_preferences(
            {**ttv_values, "ttv_voice_id": "", "ttv_language": ""},
            default_pitch=getattr(config, "TTS_TETO_DEFAULT_PITCH_SEMITONES", 0.0),
        )
        try:
            ttv_preferences["ttv_voice_id"] = normalize_voice_id(ttv_values.get("ttv_voice_id"))
        except ValueError:
            ttv_preferences["ttv_voice_id"] = str(ttv_values["ttv_voice_id"]).strip()
        try:
            ttv_preferences["ttv_language"] = normalize_language(ttv_values.get("ttv_language"))
        except ValueError:
            ttv_preferences["ttv_language"] = str(ttv_values["ttv_language"]).strip()
        resolved.update(ttv_preferences)
        # Keep a removed or retired melody value observable to the panel.
        # Message preparation handles unknown values without changing speech.
        resolved["ttv_melody_id"] = str(user.get("ttv_melody_id") or "").strip()
        resolved["ttv_random_cd"] = user.get("ttv_random_cd") is True
        # Both contracts report the same effective pitch during migration.
        resolved["teto_pitch_semitones"] = ttv_preferences["ttv_pitch_semitones"]
        self._resolved_tts_cache[cache_key] = dict(resolved)
        return resolved




def _sao_paulo_now(self) -> datetime:
    try:
        return datetime.now(ZoneInfo("America/Sao_Paulo"))
    except Exception:
        return datetime.now(timezone.utc)

def _current_daily_key(self) -> str:
    return self._sao_paulo_now().strftime("%Y-%m-%d")

def _current_week_key(self) -> str:
    now = self._sao_paulo_now()
    iso = now.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"

def get_user_daily_status(self, guild_id: int, user_id: int) -> Dict[str, int | bool | str]:
    doc = self.user_cache.get((guild_id, user_id), {})
    today = self._current_daily_key()
    last_key = str(doc.get("daily_last_claim_key", "") or "")
    streak = 0
    try:
        streak = max(0, int(doc.get("daily_streak", 0) or 0))
    except Exception:
        streak = 0
    available = last_key != today
    return {
        "today_key": today,
        "last_claim_key": last_key,
        "streak": streak,
        "available": available,
    }

async def claim_daily_bonus(self, guild_id: int, user_id: int, *, base_amount: int = 10) -> tuple[bool, int, int, int]:
    status = self.get_user_daily_status(guild_id, user_id)
    today = str(status["today_key"])
    last_key = str(status["last_claim_key"])
    current_streak = int(status["streak"])
    if last_key == today:
        return False, self.get_user_chips(guild_id, user_id, default=100), 0, current_streak

    new_streak = 1
    try:
        today_dt = datetime.strptime(today, "%Y-%m-%d").date()
        if last_key:
            last_dt = datetime.strptime(last_key, "%Y-%m-%d").date()
            if today_dt - last_dt == timedelta(days=1):
                new_streak = current_streak + 1
    except Exception:
        new_streak = 1

    bonus = int(base_amount)
    if new_streak >= 7:
        bonus += 10
    elif new_streak >= 3:
        bonus += 5

    doc = self._get_user_doc(guild_id, user_id)
    doc["daily_last_claim_key"] = today
    doc["daily_streak"] = new_streak
    current = self.get_user_chips(guild_id, user_id, default=100)
    doc["chips"] = max(0, current + bonus)
    await self._save_user_doc(guild_id, user_id, doc)
    return True, int(doc["chips"]), bonus, new_streak

def get_user_weekly_points(self, guild_id: int, user_id: int) -> int:
    doc = self.user_cache.get((guild_id, user_id), {})
    if str(doc.get("weekly_points_week", "") or "") != self._current_week_key():
        return 0
    try:
        return max(0, int(doc.get("weekly_points", 0) or 0))
    except Exception:
        return 0

async def add_user_weekly_points(self, guild_id: int, user_id: int, amount: int) -> int:
    week_key = self._current_week_key()
    doc = self._get_user_doc(guild_id, user_id)
    if str(doc.get("weekly_points_week", "") or "") != week_key:
        doc["weekly_points_week"] = week_key
        doc["weekly_points"] = 0
    current = 0
    try:
        current = max(0, int(doc.get("weekly_points", 0) or 0))
    except Exception:
        current = 0
    doc["weekly_points"] = max(0, current + int(amount))
    await self._save_user_doc(guild_id, user_id, doc)
    return int(doc["weekly_points"])

def get_weekly_points_leaderboard(self, guild_id: int, *, limit: int = 10) -> list[Dict[str, int]]:
    rows: list[Dict[str, int]] = []
    week_key = self._current_week_key()
    for (gid, uid), doc in self.user_cache.items():
        if gid != guild_id:
            continue
        if str(doc.get("weekly_points_week", "") or "") != week_key:
            continue
        try:
            points = max(0, int(doc.get("weekly_points", 0) or 0))
        except Exception:
            points = 0
        if points <= 0:
            continue
        rows.append({"user_id": uid, "points": points})
    rows.sort(key=lambda item: (-item["points"], item["user_id"]))
    return rows[: max(1, int(limit))]

    def user_has_chip_activity(self, guild_id: int, user_id: int) -> bool:
        doc = self.user_cache.get((guild_id, user_id), {})
        return bool(doc.get("has_chip_activity", False))

    async def set_user_chip_activity(self, guild_id: int, user_id: int, value: bool):
        doc = self._get_user_doc(guild_id, user_id)
        doc["has_chip_activity"] = bool(value)
        await self._save_user_doc(guild_id, user_id, doc)

    async def mark_user_chip_activity(self, guild_id: int, user_id: int):
        if self.user_has_chip_activity(guild_id, user_id):
            return
        await self.set_user_chip_activity(guild_id, user_id, True)

    def get_chip_activity_user_ids(self, guild_id: int) -> list[int]:
        rows: list[int] = []
        for (gid, uid), doc in self.user_cache.items():
            if gid != guild_id:
                continue
            if not bool(doc.get("has_chip_activity", False)):
                continue
            rows.append(int(uid))
        rows.sort()
        return rows

    def get_user_chips(self, guild_id: int, user_id: int, *, default: int = 100) -> int:
        doc = self.user_cache.get((guild_id, user_id), {})
        try:
            return max(0, int(doc.get("chips", default) or default))
        except Exception:
            return int(default)

    def get_user_chip_reset_at(self, guild_id: int, user_id: int) -> float:
        doc = self.user_cache.get((guild_id, user_id), {})
        raw = doc.get("last_chip_reset_at", 0)
        try:
            return float(raw or 0)
        except Exception:
            return 0.0

    async def set_user_chips(self, guild_id: int, user_id: int, chips: int):
        doc = self._get_user_doc(guild_id, user_id)
        doc["chips"] = max(0, int(chips))
        await self._save_user_doc(guild_id, user_id, doc)

    async def add_user_chips(self, guild_id: int, user_id: int, amount: int) -> int:
        current = self.get_user_chips(guild_id, user_id)
        new_value = max(0, current + int(amount))
        await self.set_user_chips(guild_id, user_id, new_value)
        return new_value

    async def set_user_chip_reset_at(self, guild_id: int, user_id: int, timestamp: float):
        doc = self._get_user_doc(guild_id, user_id)
        try:
            doc["last_chip_reset_at"] = float(timestamp or 0)
        except Exception:
            doc["last_chip_reset_at"] = 0.0
        await self._save_user_doc(guild_id, user_id, doc)

    async def maybe_reset_user_chips(self, guild_id: int, user_id: int, *, amount: int = 100, cooldown_seconds: int = 21600) -> tuple[bool, int, float]:
        now = time.time()
        last_reset = self.get_user_chip_reset_at(guild_id, user_id)
        if last_reset <= 0:
            doc = self._get_user_doc(guild_id, user_id)
            doc["chips"] = max(0, int(amount))
            doc["last_chip_reset_at"] = float(now)
            await self._save_user_doc(guild_id, user_id, doc)
            return True, int(amount), 0.0
        remaining = max(0.0, (last_reset + float(cooldown_seconds)) - now)
        if remaining > 0:
            return False, self.get_user_chips(guild_id, user_id, default=100), remaining
        doc = self._get_user_doc(guild_id, user_id)
        doc["chips"] = max(0, int(amount))
        doc["last_chip_reset_at"] = float(now)
        await self._save_user_doc(guild_id, user_id, doc)
        return True, int(amount), 0.0



    def get_user_game_stats(self, guild_id: int, user_id: int) -> Dict[str, int]:
        doc = self.user_cache.get((guild_id, user_id), {})
        stats = doc.get("game_stats", {}) or {}

        def _int(key: str) -> int:
            try:
                return max(0, int(stats.get(key, 0) or 0))
            except Exception:
                return 0

        return {
            "games_played": _int("games_played"),
            "poker_wins": _int("poker_wins"),
            "poker_losses": _int("poker_losses"),
            "poker_rounds": _int("poker_rounds"),
            "buckshot_survivals": _int("buckshot_survivals"),
            "buckshot_eliminations": _int("buckshot_eliminations"),
            "buckshot_golden_games": _int("buckshot_golden_games"),
            "buckshot_golden_survivals": _int("buckshot_golden_survivals"),
            "buckshot_golden_eliminations": _int("buckshot_golden_eliminations"),
            "roleta_spins": _int("roleta_spins"),
            "carta_spins": _int("carta_spins"),
            "roleta2_spins": _int("roleta2_spins"),
            "roleta_jackpots": _int("roleta_jackpots"),
            "cartas_jackpots": _int("cartas_jackpots"),
            "roleta2_jackpots": _int("roleta2_jackpots"),
            "alvo_games": _int("alvo_games"),
            "alvo_wins": _int("alvo_wins"),
            "alvo_bullseyes": _int("alvo_bullseyes"),
            "alvo_shots": _int("alvo_shots"),
            "alvo_hits": _int("alvo_hits"),
            "corrida_wins": _int("corrida_wins"),
            "corrida_losses": _int("corrida_losses"),
            "corrida_podiums": _int("corrida_podiums"),
            "truco_games": _int("truco_games"),
            "truco_wins": _int("truco_wins"),
            "truco_losses": _int("truco_losses"),
            "payments_sent": _int("payments_sent"),
            "payments_received": _int("payments_received"),
            "chips_sent_total": _int("chips_sent_total"),
            "chips_received_total": _int("chips_received_total"),
        }

    async def add_user_game_stat(self, guild_id: int, user_id: int, key: str, amount: int = 1) -> int:
        doc = self._get_user_doc(guild_id, user_id)
        stats = doc.get("game_stats", {}) or {}
        current = 0
        try:
            current = int(stats.get(key, 0) or 0)
        except Exception:
            current = 0
        new_value = max(0, current + int(amount))
        stats[key] = new_value
        doc["game_stats"] = stats
        await self._save_user_doc(guild_id, user_id, doc)
        return new_value

    def get_chip_leaderboard(self, guild_id: int, *, limit: int = 10) -> list[Dict[str, int]]:
        rows: list[Dict[str, int]] = []
        default_chips = 100
        for (gid, uid), doc in self.user_cache.items():
            if gid != guild_id:
                continue
            if not bool(doc.get("has_chip_activity", False)):
                continue
            try:
                chips = max(0, int(doc.get("chips", default_chips) or default_chips))
            except Exception:
                chips = default_chips
            rows.append({"user_id": uid, "chips": chips})
        rows.sort(key=lambda item: (-item["chips"], item["user_id"]))
        return rows[: max(1, int(limit))]

    def get_game_stat_leaderboard(self, guild_id: int, stat_key: str, *, limit: int = 3) -> list[Dict[str, int]]:
        rows: list[Dict[str, int]] = []
        for (gid, uid), _doc in self.user_cache.items():
            if gid != guild_id:
                continue
            value = self.get_user_game_stats(guild_id, uid).get(stat_key, 0)
            if value <= 0:
                continue
            rows.append({"user_id": uid, "value": value})
        rows.sort(key=lambda item: (-item["value"], item["user_id"]))
        return rows[: max(1, int(limit))]

    def get_role_cooldown(self, guild_id: int) -> Dict[str, Any]:
        g = self.guild_cache.get(guild_id, {})
        data = g.get("role_cooldown", {}) or {}
        return {
            "active": bool(data.get("active", False)),
            "ends_at": str(data.get("ends_at", "") or ""),
            "role_id": int(data.get("role_id", 0) or 0),
            "role_was_mentionable": data.get("role_was_mentionable", None),
        }

    async def set_role_cooldown(
        self,
        guild_id: int,
        *,
        active: bool,
        ends_at: Optional[str] = None,
        role_id: Optional[int] = None,
        role_was_mentionable: Optional[bool] = None,
    ):
        updates: Dict[str, Any] = {"role_cooldown.active": bool(active)}
        if ends_at is not None:
            updates["role_cooldown.ends_at"] = ends_at
        if role_id is not None:
            updates["role_cooldown.role_id"] = int(role_id)
        if role_was_mentionable is not None:
            updates["role_cooldown.role_was_mentionable"] = bool(role_was_mentionable)
        await self._save_guild_doc(guild_id, updates)

    async def clear_role_cooldown(self, guild_id: int):
        await self._save_guild_doc(guild_id, {
            "role_cooldown.active": False,
            "role_cooldown.ends_at": "",
            "role_cooldown.role_id": 0,
            "role_cooldown.role_was_mentionable": None,
        })

    @staticmethod
    def utcnow_iso() -> str:
        return datetime.now(timezone.utc).isoformat()


# ---- gincana economy helpers rebound as SettingsDB methods ----
def _settingsdb_user_has_chip_activity(self, guild_id: int, user_id: int) -> bool:
    doc = self.user_cache.get((guild_id, user_id), {})
    return bool(doc.get("has_chip_activity", False))

def _settingsdb_get_chip_activity_user_ids(self, guild_id: int) -> list[int]:
    rows: list[int] = []
    for (gid, uid), doc in self.user_cache.items():
        if gid != guild_id:
            continue
        if not bool(doc.get("has_chip_activity", False)):
            continue
        rows.append(int(uid))
    rows.sort()
    return rows

async def _settingsdb_set_user_chip_activity(self, guild_id: int, user_id: int, value: bool):
    doc = self._get_user_doc(guild_id, user_id)
    doc["has_chip_activity"] = bool(value)
    await self._save_user_doc(guild_id, user_id, doc)

async def _settingsdb_mark_user_chip_activity(self, guild_id: int, user_id: int):
    if self.user_has_chip_activity(guild_id, user_id):
        return
    await self.set_user_chip_activity(guild_id, user_id, True)

def _settingsdb_get_user_chips(self, guild_id: int, user_id: int, *, default: int = 100) -> int:
    doc = self.user_cache.get((guild_id, user_id), {})
    try:
        return max(0, int(doc.get("chips", default) or default))
    except Exception:
        return int(default)

def _settingsdb_get_user_chip_reset_at(self, guild_id: int, user_id: int) -> float:
    doc = self.user_cache.get((guild_id, user_id), {})
    raw = doc.get("last_chip_reset_at", 0)
    try:
        return float(raw or 0)
    except Exception:
        return 0.0

async def _settingsdb_set_user_chips(self, guild_id: int, user_id: int, chips: int):
    doc = self._get_user_doc(guild_id, user_id)
    doc["chips"] = max(0, int(chips))
    await self._save_user_doc(guild_id, user_id, doc)

async def _settingsdb_add_user_chips(self, guild_id: int, user_id: int, amount: int) -> int:
    current = self.get_user_chips(guild_id, user_id)
    new_value = max(0, current + int(amount))
    await self.set_user_chips(guild_id, user_id, new_value)
    return new_value

async def _settingsdb_set_user_chip_reset_at(self, guild_id: int, user_id: int, timestamp: float):
    doc = self._get_user_doc(guild_id, user_id)
    try:
        doc["last_chip_reset_at"] = float(timestamp or 0)
    except Exception:
        doc["last_chip_reset_at"] = 0.0
    await self._save_user_doc(guild_id, user_id, doc)

async def _settingsdb_maybe_reset_user_chips(self, guild_id: int, user_id: int, *, amount: int = 100, cooldown_seconds: int = 21600) -> tuple[bool, int, float]:
    now = time.time()
    last_reset = self.get_user_chip_reset_at(guild_id, user_id)
    if last_reset <= 0:
        doc = self._get_user_doc(guild_id, user_id)
        doc["chips"] = max(0, int(amount))
        doc["negative_balance_authorized"] = False
        doc["last_chip_reset_at"] = float(now)
        await self._save_user_doc(guild_id, user_id, doc)
        return True, int(amount), 0.0
    remaining = max(0.0, (last_reset + float(cooldown_seconds)) - now)
    if remaining > 0:
        return False, self.get_user_chips(guild_id, user_id, default=100), remaining
    doc = self._get_user_doc(guild_id, user_id)
    doc["chips"] = max(0, int(amount))
    doc["negative_balance_authorized"] = False
    doc["last_chip_reset_at"] = float(now)
    await self._save_user_doc(guild_id, user_id, doc)
    return True, int(amount), 0.0

def _settingsdb_get_user_game_stats(self, guild_id: int, user_id: int) -> Dict[str, int]:
    doc = self.user_cache.get((guild_id, user_id), {})
    stats = doc.get("game_stats", {}) or {}
    def _int(key: str) -> int:
        try:
            return max(0, int(stats.get(key, 0) or 0))
        except Exception:
            return 0
    return {
        "games_played": _int("games_played"),
        "poker_wins": _int("poker_wins"),
        "poker_losses": _int("poker_losses"),
        "poker_rounds": _int("poker_rounds"),
        "buckshot_survivals": _int("buckshot_survivals"),
        "buckshot_eliminations": _int("buckshot_eliminations"),
        "buckshot_golden_games": _int("buckshot_golden_games"),
        "buckshot_golden_survivals": _int("buckshot_golden_survivals"),
        "buckshot_golden_eliminations": _int("buckshot_golden_eliminations"),
        "roleta_spins": _int("roleta_spins"),
        "carta_spins": _int("carta_spins"),
        "roleta2_spins": _int("roleta2_spins"),
        "roleta_jackpots": _int("roleta_jackpots"),
        "cartas_jackpots": _int("cartas_jackpots"),
        "roleta2_jackpots": _int("roleta2_jackpots"),
        "alvo_games": _int("alvo_games"),
        "alvo_wins": _int("alvo_wins"),
        "alvo_bullseyes": _int("alvo_bullseyes"),
        "alvo_shots": _int("alvo_shots"),
        "alvo_hits": _int("alvo_hits"),
        "corrida_wins": _int("corrida_wins"),
        "corrida_podiums": _int("corrida_podiums"),
        "corrida_losses": _int("corrida_losses"),
        "truco_games": _int("truco_games"),
        "truco_wins": _int("truco_wins"),
        "truco_losses": _int("truco_losses"),
        "payments_sent": _int("payments_sent"),
        "payments_received": _int("payments_received"),
        "chips_sent_total": _int("chips_sent_total"),
        "chips_received_total": _int("chips_received_total"),
    }

async def _settingsdb_add_user_game_stat(self, guild_id: int, user_id: int, key: str, amount: int = 1) -> int:
    doc = self._get_user_doc(guild_id, user_id)
    stats = doc.get("game_stats", {}) or {}
    try:
        current = int(stats.get(key, 0) or 0)
    except Exception:
        current = 0
    new_value = max(0, current + int(amount))
    stats[key] = new_value
    doc["game_stats"] = stats
    await self._save_user_doc(guild_id, user_id, doc)
    return new_value

def _settingsdb_normalize_truco_history_doc(doc: Dict[str, Any] | None) -> Dict[str, int]:
    source = doc or {}

    def _int(key: str) -> int:
        try:
            return max(0, int(source.get(key, 0) or 0))
        except Exception:
            return 0

    return {
        "player_low_id": _int("player_low_id"),
        "player_high_id": _int("player_high_id"),
        "low_wins": _int("low_wins"),
        "high_wins": _int("high_wins"),
        "total_games": _int("total_games"),
        "streak_winner_id": _int("streak_winner_id"),
        "streak_count": _int("streak_count"),
    }

async def _settingsdb_get_truco_match_history(
    self,
    guild_id: int,
    player_a_id: int,
    player_b_id: int,
) -> Dict[str, int]:
    low_id, high_id = sorted((int(player_a_id), int(player_b_id)))
    doc = await self.truco_history_coll.find_one(
        {
            "guild_id": int(guild_id),
            "player_low_id": low_id,
            "player_high_id": high_id,
        },
        {"_id": 0},
    )
    return _settingsdb_normalize_truco_history_doc(doc)

async def _settingsdb_record_truco_match(
    self,
    guild_id: int,
    player_a_id: int,
    player_b_id: int,
    winner_id: int,
    *,
    match_id: str,
) -> Dict[str, int]:
    gid = int(guild_id)
    player_a = int(player_a_id)
    player_b = int(player_b_id)
    winner = int(winner_id)
    if player_a <= 0 or player_b <= 0 or player_a == player_b:
        raise ValueError("Jogadores inválidos para o histórico de Truco.")
    if winner not in {player_a, player_b}:
        raise ValueError("O vencedor precisa participar da partida de Truco.")

    low_id, high_id = sorted((player_a, player_b))
    match_key = str(match_id or "").strip()
    query = {
        "guild_id": gid,
        "player_low_id": low_id,
        "player_high_id": high_id,
    }

    # O registro de sessões impede que o mesmo confronto termine em paralelo.
    # O lock também protege contra callbacks duplicados no mesmo processo.
    async with self._truco_history_lock:
        existing = await self.truco_history_coll.find_one(query, {"_id": 0}) or {}
        recorded_ids = [str(value) for value in (existing.get("recorded_match_ids", []) or [])]
        if match_key and match_key in recorded_ids:
            return _settingsdb_normalize_truco_history_doc(existing)

        previous_streak_winner = int(existing.get("streak_winner_id", 0) or 0)
        previous_streak_count = max(0, int(existing.get("streak_count", 0) or 0))
        streak_count = previous_streak_count + 1 if previous_streak_winner == winner else 1
        now = datetime.now(timezone.utc)

        update: Dict[str, Any] = {
            "$inc": {
                "total_games": 1,
                ("low_wins" if winner == low_id else "high_wins"): 1,
            },
            "$set": {
                "streak_winner_id": winner,
                "streak_count": streak_count,
                "updated_at": now,
            },
            "$setOnInsert": {
                "guild_id": gid,
                "player_low_id": low_id,
                "player_high_id": high_id,
                "created_at": now,
            },
        }
        if match_key:
            update["$push"] = {
                "recorded_match_ids": {
                    "$each": [match_key],
                    "$slice": -50,
                }
            }

        await self.truco_history_coll.update_one(query, update, upsert=True)
        current = await self.truco_history_coll.find_one(query, {"_id": 0})
        return _settingsdb_normalize_truco_history_doc(current)

def _settingsdb_get_chip_leaderboard(self, guild_id: int, *, limit: int = 10) -> list[Dict[str, int]]:
    rows: list[Dict[str, int]] = []
    default_chips = 100
    for (gid, uid), doc in self.user_cache.items():
        if gid != guild_id:
            continue
        if not bool(doc.get("has_chip_activity", False)):
            continue
        try:
            chips = max(0, int(doc.get("chips", default_chips) or default_chips))
        except Exception:
            chips = default_chips
        rows.append({"user_id": int(uid), "chips": chips})
    rows.sort(key=lambda item: (-item["chips"], item["user_id"]))
    return rows[: max(1, int(limit))]

def _settingsdb_get_game_stat_leaderboard(self, guild_id: int, stat_key: str, *, limit: int = 3) -> list[Dict[str, int]]:
    rows: list[Dict[str, int]] = []
    for (gid, uid), _doc in self.user_cache.items():
        if gid != guild_id:
            continue
        value = self.get_user_game_stats(guild_id, uid).get(stat_key, 0)
        if value <= 0:
            continue
        rows.append({"user_id": uid, "value": value})
    rows.sort(key=lambda item: (-item["value"], item["user_id"]))
    return rows[: max(1, int(limit))]

# Daily/weekly helpers were accidentally left outside the class during refactor.
# Bind them back onto SettingsDB so gincana commands/triggers can use them.
SettingsDB._sao_paulo_now = _sao_paulo_now
SettingsDB._current_daily_key = _current_daily_key
SettingsDB._current_week_key = _current_week_key
SettingsDB.get_user_daily_status = get_user_daily_status
SettingsDB.claim_daily_bonus = claim_daily_bonus
SettingsDB.get_user_weekly_points = get_user_weekly_points
SettingsDB.add_user_weekly_points = add_user_weekly_points
SettingsDB.get_weekly_points_leaderboard = get_weekly_points_leaderboard
SettingsDB.user_has_chip_activity = _settingsdb_user_has_chip_activity
SettingsDB.get_chip_activity_user_ids = _settingsdb_get_chip_activity_user_ids
SettingsDB.set_user_chip_activity = _settingsdb_set_user_chip_activity
SettingsDB.mark_user_chip_activity = _settingsdb_mark_user_chip_activity
SettingsDB.get_user_chips = _settingsdb_get_user_chips
SettingsDB.get_user_chip_reset_at = _settingsdb_get_user_chip_reset_at
SettingsDB.set_user_chips = _settingsdb_set_user_chips
SettingsDB.add_user_chips = _settingsdb_add_user_chips
SettingsDB.set_user_chip_reset_at = _settingsdb_set_user_chip_reset_at
SettingsDB.maybe_reset_user_chips = _settingsdb_maybe_reset_user_chips
SettingsDB.get_user_game_stats = _settingsdb_get_user_game_stats
SettingsDB.add_user_game_stat = _settingsdb_add_user_game_stat
SettingsDB.get_truco_match_history = _settingsdb_get_truco_match_history
SettingsDB.record_truco_match = _settingsdb_record_truco_match
SettingsDB.get_chip_leaderboard = _settingsdb_get_chip_leaderboard
SettingsDB.get_game_stat_leaderboard = _settingsdb_get_game_stat_leaderboard


# ---- bonus chips / debt overrides ----
def _settingsdb_get_user_bonus_chips(self, guild_id: int, user_id: int) -> int:
    doc = self.user_cache.get((guild_id, user_id), {})
    try:
        return max(0, int(doc.get("bonus_chips", 0) or 0))
    except Exception:
        return 0

async def _settingsdb_set_user_bonus_chips(self, guild_id: int, user_id: int, chips: int):
    doc = self._get_user_doc(guild_id, user_id)
    doc["bonus_chips"] = max(0, int(chips))
    await self._save_user_doc(guild_id, user_id, doc)

async def _settingsdb_add_user_bonus_chips(self, guild_id: int, user_id: int, amount: int) -> int:
    current = self.get_user_bonus_chips(guild_id, user_id)
    new_value = max(0, current + int(amount))
    await self.set_user_bonus_chips(guild_id, user_id, new_value)
    return new_value

def _settingsdb_get_user_chips(self, guild_id: int, user_id: int, *, default: int = 100) -> int:
    doc = self.user_cache.get((guild_id, user_id), {})
    try:
        return int(doc.get("chips", default) if doc.get("chips", None) is not None else default)
    except Exception:
        return int(default)

def _settingsdb_get_negative_balance_authorized(self, guild_id: int, user_id: int) -> bool:
    doc = self.user_cache.get((guild_id, user_id), {})
    return bool(doc.get("negative_balance_authorized", False))

async def _settingsdb_set_negative_balance_authorized(self, guild_id: int, user_id: int, value: bool):
    doc = self._get_user_doc(guild_id, user_id)
    doc["negative_balance_authorized"] = bool(value)
    await self._save_user_doc(guild_id, user_id, doc)

async def _settingsdb_set_user_chips(self, guild_id: int, user_id: int, chips: int):
    old_chips = self.get_user_chips(guild_id, user_id)
    new_chips = int(chips)
    doc = self._get_user_doc(guild_id, user_id)
    doc["chips"] = new_chips
    if old_chips < 0 <= new_chips:
        doc["negative_balance_authorized"] = False
    await self._save_user_doc(guild_id, user_id, doc)

async def _settingsdb_add_user_chips(self, guild_id: int, user_id: int, amount: int) -> int:
    current = self.get_user_chips(guild_id, user_id)
    bonus = self.get_user_bonus_chips(guild_id, user_id)
    delta = int(amount)
    if delta >= 0:
        # pay debt first, then normal chips
        new_chips = current + delta
        doc = self._get_user_doc(guild_id, user_id)
        doc["chips"] = int(new_chips)
        doc["bonus_chips"] = int(bonus)
        if current < 0 <= new_chips:
            doc["negative_balance_authorized"] = False
        await self._save_user_doc(guild_id, user_id, doc)
        return int(new_chips)
    spend = -delta
    use_bonus = min(bonus, spend)
    remaining = spend - use_bonus
    new_bonus = bonus - use_bonus
    new_chips = current - remaining
    doc = self._get_user_doc(guild_id, user_id)
    doc["chips"] = int(new_chips)
    doc["bonus_chips"] = int(new_bonus)
    await self._save_user_doc(guild_id, user_id, doc)
    return int(new_chips)

async def claim_daily_bonus(self, guild_id: int, user_id: int, *, base_amount: int = 10) -> tuple[bool, int, int, int]:
    status = self.get_user_daily_status(guild_id, user_id)
    today = str(status["today_key"])
    last_key = str(status["last_claim_key"])
    current_streak = int(status["streak"])
    if last_key == today:
        return False, self.get_user_chips(guild_id, user_id, default=100), 0, current_streak

    new_streak = 1
    try:
        from datetime import datetime, timedelta
        today_dt = datetime.strptime(today, "%Y-%m-%d").date()
        if last_key:
            last_dt = datetime.strptime(last_key, "%Y-%m-%d").date()
            if today_dt - last_dt == timedelta(days=1):
                new_streak = current_streak + 1
    except Exception:
        new_streak = 1

    bonus = int(base_amount)
    if new_streak >= 7:
        bonus += 10
    elif new_streak >= 3:
        bonus += 5

    doc = self._get_user_doc(guild_id, user_id)
    doc["daily_last_claim_key"] = today
    doc["daily_streak"] = new_streak
    current = self.get_user_chips(guild_id, user_id, default=100)
    new_chips = int(current + bonus)
    doc["chips"] = new_chips
    doc["bonus_chips"] = max(0, int(doc.get("bonus_chips", 0) or 0)) + 10
    if current < 0 <= new_chips:
        doc["negative_balance_authorized"] = False
    await self._save_user_doc(guild_id, user_id, doc)
    return True, int(doc["chips"]), bonus, new_streak


def _settingsdb_get_chip_leaderboard(self, guild_id: int, *, limit: int = 10) -> list[dict]:
    rows=[]
    default_chips=100
    for (gid,uid),doc in self.user_cache.items():
        if gid!=guild_id: continue
        if not bool(doc.get("has_chip_activity", False)): continue
        try:
            chips=int(doc.get("chips", default_chips) if doc.get("chips", None) is not None else default_chips)
        except Exception:
            chips=default_chips
        rows.append({"user_id": int(uid), "chips": chips})
    rows.sort(key=lambda item: (-item["chips"], item["user_id"]))
    return rows[: max(1, int(limit))]

SettingsDB.get_user_bonus_chips = _settingsdb_get_user_bonus_chips
SettingsDB.set_user_bonus_chips = _settingsdb_set_user_bonus_chips
SettingsDB.add_user_bonus_chips = _settingsdb_add_user_bonus_chips
SettingsDB.get_negative_balance_authorized = _settingsdb_get_negative_balance_authorized
SettingsDB.set_negative_balance_authorized = _settingsdb_set_negative_balance_authorized
SettingsDB.get_user_chips = _settingsdb_get_user_chips
SettingsDB.set_user_chips = _settingsdb_set_user_chips
SettingsDB.add_user_chips = _settingsdb_add_user_chips
SettingsDB.claim_daily_bonus = claim_daily_bonus
SettingsDB.get_chip_leaderboard = _settingsdb_get_chip_leaderboard


CHIP_HISTORY_MAX_ENTRIES = 25


async def _settingsdb_append_chip_history(
    self,
    guild_id: int,
    user_id: int,
    *,
    delta: int,
    kind: str,
    reason: str | None = None,
    ts: float | None = None,
    entry_id: str | None = None,
    event_type: str | None = None,
    event_id: str | None = None,
    other_user_id: int | None = None,
    skill_eligible: bool | None = None,
    normal_delta: int | None = None,
    bonus_delta: int | None = None,
):
    delta_int = int(delta)
    if delta_int == 0:
        return
    doc = self._get_user_doc(guild_id, user_id)
    kind_key = str(kind or "chips").strip().lower()
    history = list(doc.get("chip_history", []) or [])
    entry = {
        "entry_id": str(entry_id or uuid.uuid4().hex),
        "ts": float(ts) if ts is not None else time.time(),
        "delta": delta_int,
        "kind": kind_key,
        "reason": (str(reason).strip() if reason else "")[:80],
    }
    if event_type:
        entry["event_type"] = str(event_type).strip().lower()[:40]
    if event_id:
        entry["event_id"] = str(event_id).strip()[:80]
    if other_user_id is not None:
        entry["other_user_id"] = int(other_user_id)
    if skill_eligible is not None:
        entry["skill_eligible"] = bool(skill_eligible)
    if normal_delta is not None:
        entry["normal_delta"] = int(normal_delta)
    if bonus_delta is not None:
        entry["bonus_delta"] = int(bonus_delta)
    history.append(entry)
    if len(history) > CHIP_HISTORY_MAX_ENTRIES:
        history = history[-CHIP_HISTORY_MAX_ENTRIES:]
    doc["chip_history"] = history
    weekly_delta = delta_int if kind_key == "chips" else int(normal_delta or 0)
    if weekly_delta != 0:
        week_key = self._current_week_key()
        if str(doc.get("chip_week_key", "") or "") != week_key:
            doc["chip_week_key"] = week_key
            doc["chip_week_delta"] = 0
        try:
            current_week_delta = int(doc.get("chip_week_delta", 0) or 0)
        except (TypeError, ValueError):
            current_week_delta = 0
        doc["chip_week_delta"] = current_week_delta + weekly_delta
    await self._save_user_doc(guild_id, user_id, doc)


def _settingsdb_get_chip_history(self, guild_id: int, user_id: int, *, limit: int = 7) -> list[dict]:
    doc = self.user_cache.get((guild_id, user_id), {})
    history = list(doc.get("chip_history", []) or [])
    if limit > 0:
        history = history[-limit:]
    return list(reversed(history))


def _settingsdb_get_user_chip_week_delta(self, guild_id: int, user_id: int) -> int:
    doc = self.user_cache.get((guild_id, user_id), {})
    if str(doc.get("chip_week_key", "") or "") != self._current_week_key():
        return 0
    try:
        return int(doc.get("chip_week_delta", 0) or 0)
    except (TypeError, ValueError):
        return 0


async def _settingsdb_reset_user_chip_week_delta(self, guild_id: int, user_id: int) -> None:
    doc = self._get_user_doc(guild_id, user_id)
    doc["chip_week_key"] = ""
    doc["chip_week_delta"] = 0
    await self._save_user_doc(guild_id, user_id, doc)


def _settingsdb_get_chip_rank_snapshot(self, guild_id: int) -> list[dict[str, int]]:
    rows: list[dict[str, int]] = []
    week_key = self._current_week_key()
    for (stored_guild_id, user_id), doc in self.user_cache.items():
        if int(stored_guild_id) != int(guild_id) or not bool(doc.get("has_chip_activity", False)):
            continue
        try:
            chips = int(doc.get("chips", 100) if doc.get("chips", None) is not None else 100)
        except (TypeError, ValueError):
            chips = 100
        try:
            bonus_chips = max(0, int(doc.get("bonus_chips", 0) or 0))
        except (TypeError, ValueError):
            bonus_chips = 0
        weekly_delta = 0
        if str(doc.get("chip_week_key", "") or "") == week_key:
            try:
                weekly_delta = int(doc.get("chip_week_delta", 0) or 0)
            except (TypeError, ValueError):
                weekly_delta = 0
        rows.append(
            {
                "user_id": int(user_id),
                "chips": chips,
                "bonus_chips": bonus_chips,
                "weekly_delta": weekly_delta,
            }
        )
    return rows


SettingsDB.append_chip_history = _settingsdb_append_chip_history
SettingsDB.get_chip_history = _settingsdb_get_chip_history
SettingsDB.get_user_chip_week_delta = _settingsdb_get_user_chip_week_delta
SettingsDB.reset_user_chip_week_delta = _settingsdb_reset_user_chip_week_delta
SettingsDB.get_chip_rank_snapshot = _settingsdb_get_chip_rank_snapshot


# ---- chip season / global reset helpers ----
def _settingsdb_get_chip_season_state(self, guild_id: int) -> Dict[str, Any]:
    doc = self._get_guild_doc(guild_id)
    try:
        season = max(1, int(doc.get("chip_season", 1) or 1))
    except Exception:
        season = 1
    try:
        reset_at = float(doc.get("chip_season_reset_at", 0) or 0)
    except Exception:
        reset_at = 0.0
    try:
        triggered_at = float(doc.get("chip_season_reset_triggered_at", 0) or 0)
    except Exception:
        triggered_at = 0.0
    try:
        triggered_by = int(doc.get("chip_season_reset_triggered_by", 0) or 0)
    except Exception:
        triggered_by = 0
    try:
        last_reset_at = float(doc.get("chip_season_last_reset_at", 0) or 0)
    except Exception:
        last_reset_at = 0.0
    active = bool(doc.get("chip_season_reset_active", False) and reset_at > 0)
    executing = bool(doc.get("chip_season_reset_executing", False))
    return {
        "season": season,
        "active": active,
        "executing": executing,
        "reset_at": reset_at,
        "triggered_at": triggered_at,
        "triggered_by": triggered_by,
        "last_reset_at": last_reset_at,
    }

async def _settingsdb_schedule_chip_season_reset(self, guild_id: int, *, reset_at: float, triggered_by: int = 0) -> tuple[bool, Dict[str, Any]]:
    state = self.get_chip_season_state(guild_id)
    if bool(state.get("active", False)) and float(state.get("reset_at", 0.0) or 0.0) > time.time():
        return False, state
    await self._save_guild_doc(guild_id, {
        "chip_season_reset_active": True,
        "chip_season_reset_executing": False,
        "chip_season_reset_at": float(reset_at or 0),
        "chip_season_reset_triggered_at": float(time.time()),
        "chip_season_reset_triggered_by": int(triggered_by or 0),
    })
    return True, self.get_chip_season_state(guild_id)

async def _settingsdb_try_acquire_chip_season_reset_lock(self, guild_id: int, *, now: float | None = None) -> bool:
    now_ts = float(now or time.time())
    result = await self.coll.update_one(
        {
            "type": "guild",
            "guild_id": guild_id,
            "chip_season_reset_active": True,
            "chip_season_reset_executing": {"$ne": True},
            "chip_season_reset_at": {"$lte": now_ts},
        },
        {"$set": {"chip_season_reset_executing": True}},
        upsert=False,
    )
    if getattr(result, "modified_count", 0):
        doc = self._get_guild_doc(guild_id)
        doc["chip_season_reset_executing"] = True
        self.guild_cache[guild_id] = dict(doc)
        return True
    return False

async def _settingsdb_reset_guild_chip_economy(self, guild_id: int, *, chips: int = 100) -> int:
    target_chips = int(chips)
    update_payload = {
        "$set": {
            "chips": target_chips,
            "bonus_chips": 0,
            "chip_week_delta": 0,
            "chip_week_key": "",
            "weekly_points": 0,
            "weekly_points_week": "",
            "game_stats": {},
            "daily_last_claim_key": "",
            "daily_streak": 0,
            "last_chip_reset_at": 0.0,
            "chip_recharge_manual_initialized": False,
            "negative_balance_authorized": False,
            "last_robbery_at": 0.0,
            "last_mendigar_at": 0.0,
            "last_esmola_at": 0.0,
        },
        "$unset": {
            "game_achievements": "",
            "chip_history": "",
        },
    }
    if config.GAMES_RACES_ENABLED:
        update_payload["$set"].update({
            "race_key": "",
            "race_active": False,
            "race_free_roleta_spins": 0,
            "race_free_carta_spins": 0,
            "race_sortudo_blessing_charges": 0,
            "race_sortudo_blessing_started_at": 0.0,
            "race_robbery_window_started_at": 0.0,
            "race_robbery_uses": 0,
            "race_mendigar_window_started_at": 0.0,
            "race_mendigar_uses": 0,
        })
        update_payload["$unset"].update({
            "race_skill_0to1_cutoff_ts": "",
            "race_skill_0to1_last_entry_id": "",
            "race_ordinary_robberies": "",
        })
    await self.coll.update_many({"type": "user", "guild_id": guild_id}, update_payload)
    affected = 0
    for key, doc in list(self.user_cache.items()):
        gid, _uid = key
        if int(gid) != int(guild_id):
            continue
        updated = dict(doc)
        updated.update(update_payload["$set"])
        updated["game_stats"] = {}
        for field in update_payload["$unset"]:
            updated.pop(field, None)
        self.user_cache[key] = updated
        self._notify_chip_change(guild_id, _uid)
        affected += 1
    return affected

async def _settingsdb_complete_chip_season_reset(self, guild_id: int, *, executed_at: float | None = None) -> int:
    executed = float(executed_at or time.time())
    doc = self._get_guild_doc(guild_id)
    next_season = max(1, int(doc.get("chip_season", 1) or 1)) + 1
    await self._save_guild_doc(guild_id, {
        "chip_season": next_season,
        "chip_season_reset_active": False,
        "chip_season_reset_executing": False,
        "chip_season_reset_at": 0.0,
        "chip_season_reset_triggered_at": 0.0,
        "chip_season_reset_triggered_by": 0,
        "chip_season_last_reset_at": executed,
    })
    return int(next_season)

SettingsDB.get_chip_season_state = _settingsdb_get_chip_season_state
SettingsDB.schedule_chip_season_reset = _settingsdb_schedule_chip_season_reset
SettingsDB.try_acquire_chip_season_reset_lock = _settingsdb_try_acquire_chip_season_reset_lock
SettingsDB.reset_guild_chip_economy = _settingsdb_reset_guild_chip_economy
SettingsDB.complete_chip_season_reset = _settingsdb_complete_chip_season_reset


def _settingsdb_color_roles_defaults() -> dict[str, Any]:
    slots: dict[str, dict[str, Any]] = {}
    default_slots = [
        (1, "Vermelho escuro", "#b11212", "#8b0000"),
        (2, "Amarelo escuro", "#c9a31a", "#b8860b"),
        (3, "Verde escuro", "#0b5d30", "#006400"),
        (4, "Azul escuro", "#1737d8", "#00008b"),
        (5, "Rosa escuro", "#d61ea6", "#c71585"),
        (6, "Roxo escuro", "#9a0ec7", "#800080"),
        (7, "Laranja escuro", "#d98900", "#ff8c00"),
        (8, "Bege escuro", "#b96d43", "#a0522d"),
        (9, "Ciano escuro", "#008f98", "#008b8b"),
        (10, "Preto", "#000000", "#1f1f1f"),
        (11, "Vermelho", "#ff1b1b", "#ff0000"),
        (12, "Amarelo", "#ffec1a", "#ffd700"),
        (13, "Verde", "#11b611", "#00ff00"),
        (14, "Azul", "#0e2fff", "#1e90ff"),
        (15, "Rosa", "#ff62c3", "#ff69b4"),
        (16, "Roxo", "#c020ff", "#9370db"),
        (17, "Laranja", "#ffad13", "#ffa500"),
        (18, "Bege", "#d6b694", "#f5deb3"),
        (19, "Ciano", "#00ecff", "#00ffff"),
        (20, "Cinza", "#8f8f8f", "#808080"),
        (21, "Vermelho claro", "#ff8b8b", "#ff7f7f"),
        (22, "Amarelo claro", "#fff38f", "#fff68f"),
        (23, "Verde claro", "#9cff9c", "#90ee90"),
        (24, "Azul claro", "#a6c7ff", "#87cefa"),
        (25, "Rosa claro", "#ffb6d9", "#ffb6c1"),
        (26, "Roxo claro", "#d6a5ff", "#d8bfd8"),
        (27, "Laranja claro", "#ffd199", "#ffcc99"),
        (28, "Bege claro", "#ffe8d0", "#f5f5dc"),
        (29, "Ciano claro", "#d6ffff", "#e0ffff"),
        (30, "Branco", "#ffffff", "#ffffff"),
    ]
    for number, name, text_hex, role_hex in default_slots:
        slots[str(number)] = {
            "number": number,
            "name": name,
            "text_hex": text_hex,
            "role_hex": role_hex,
            "role_id": 0,
            "role_name": name,
            "managed": False,
        }
    return {
        "enabled": False,
        "channel_id": 0,
        "message_ids": [],
        "panel_count": 3,
        "panel_layout": [
            {"id": f"panel-{index}", "slots": list(range((index - 1) * 10 + 1, index * 10 + 1))}
            for index in range(1, 4)
        ],
        "messages": {
            "1": {"title": "", "subtitle": "", "footer": ""},
            "2": {"title": "", "subtitle": "", "footer": ""},
            "3": {"title": "", "subtitle": "", "footer": ""},
            "4": {"title": "", "subtitle": "", "footer": ""},
            "5": {"title": "", "subtitle": "", "footer": ""},
        },
        "templates": {
            "apply": "cor {cor_adicionada} aplicada.",
            "remove": "cor {cor_removida} removida.",
            "switch": "cor alterada: {cor_removida} → {cor_adicionada}.",
            "no_role": "Essa cor ainda não está configurada.",
            "hierarchy": "não consegui aplicar {cor_nome} por causa da hierarquia de cargos.",
            "missing_panel": "Esse painel de cores não é mais o oficial deste servidor.",
        },
        "slots": slots,
    }




def _settingsdb_normalize_color_panel_layout(raw: Any, *, fallback_count: int = 3) -> list[dict[str, Any]]:
    defaults = _settingsdb_color_roles_defaults()["panel_layout"]
    try:
        count = max(1, min(3, int(fallback_count or 3)))
    except Exception:
        count = 3
    source = raw if isinstance(raw, list) else deepcopy(defaults[:count])
    used_slots: set[int] = set()
    used_ids: set[str] = set()
    result: list[dict[str, Any]] = []
    for index, item in enumerate(source[:3], start=1):
        panel = dict(item or {}) if isinstance(item, dict) else {}
        slots: list[int] = []
        for raw_slot in panel.get("slots") or []:
            try:
                slot_number = int(raw_slot)
            except Exception:
                continue
            if not 1 <= slot_number <= 30 or slot_number in used_slots:
                continue
            used_slots.add(slot_number)
            slots.append(slot_number)
            if len(slots) >= 10:
                break
        if not slots:
            continue
        panel_id = str(panel.get("id") or f"panel-{index}").strip()[:80]
        if not panel_id or panel_id in used_ids:
            panel_id = f"panel-{index}"
            suffix = 2
            while panel_id in used_ids:
                panel_id = f"panel-{index}-{suffix}"
                suffix += 1
        used_ids.add(panel_id)
        result.append({"id": panel_id, "slots": slots})
    return result or [{"id": "panel-1", "slots": [1]}]


def _settingsdb_color_roles_legacy_slot_payload(slot_number: int) -> dict[str, Any]:
    defaults = _settingsdb_color_roles_defaults()
    slot = dict((defaults.get("slots") or {}).get(str(slot_number), {}) or {})
    if int(slot_number) != 10:
        return slot
    slot["name"] = "Preto escuro"
    slot["text_hex"] = "#4a4a4a"
    slot["role_hex"] = "#1f1f1f"
    slot["role_name"] = "Preto escuro"
    return slot


def _settingsdb_color_roles_legacy_templates() -> dict[str, tuple[str, ...]]:
    return {
        "apply": ("{membro}, a cor {cor_adicionada} foi aplicada.",),
        "remove": ("{membro}, a cor {cor_removida} foi removida.",),
        "switch": ("{membro}, {cor_removida} foi removida e {cor_adicionada} foi aplicada.",),
        "hierarchy": ("Não consegui aplicar {cor_nome} por causa da hierarquia de cargos.",),
    }


def _settingsdb_get_color_roles_config(self, guild_id: int) -> Dict[str, Any]:
    doc = self._get_guild_doc(guild_id)
    raw = deepcopy(doc.get("color_roles") or {})
    base = _settingsdb_color_roles_defaults()
    if "enabled" in raw:
        base["enabled"] = bool(raw.get("enabled"))
    else:
        base["enabled"] = bool(int(raw.get("channel_id") or 0) and list(raw.get("message_ids") or []))
    base["channel_id"] = int(raw.get("channel_id", base["channel_id"]) or 0)
    base["message_ids"] = [int(mid) for mid in (raw.get("message_ids") or []) if str(mid).isdigit()]
    try:
        legacy_panel_count = max(1, min(3, int(raw.get("panel_count") or base.get("panel_count") or 3)))
    except Exception:
        legacy_panel_count = 3
    base["panel_layout"] = _settingsdb_normalize_color_panel_layout(raw.get("panel_layout"), fallback_count=legacy_panel_count)
    base["panel_count"] = len(base["panel_layout"])
    messages = raw.get("messages") or {}
    for key in ("1", "2", "3", "4", "5"):
        payload = messages.get(key) or {}
        base["messages"][key] = {
            "title": str(payload.get("title") or ""),
            "subtitle": str(payload.get("subtitle") or ""),
            "footer": str(payload.get("footer") or ""),
        }
    templates = raw.get("templates") or {}
    legacy_templates = _settingsdb_color_roles_legacy_templates()
    for key, value in templates.items():
        if key in base["templates"] and value is not None:
            text = str(value)
            if text in legacy_templates.get(key, ()): 
                continue
            base["templates"][key] = text
    slots = raw.get("slots") or {}
    for key, payload in slots.items():
        if key not in base["slots"]:
            continue
        merged = dict(base["slots"][key])
        merged.update(dict(payload or {}))
        merged["number"] = int(merged.get("number") or int(key))
        merged["role_id"] = int(merged.get("role_id") or 0)
        merged["managed"] = bool(merged.get("managed", False))
        merged["name"] = str(merged.get("name") or base["slots"][key]["name"])
        merged["role_name"] = str(merged.get("role_name") or merged["name"])
        merged["text_hex"] = str(merged.get("text_hex") or base["slots"][key]["text_hex"])
        merged["role_hex"] = str(merged.get("role_hex") or base["slots"][key]["role_hex"])
        if (
            int(key) != 30
            and int(merged.get("role_id") or 0) == 0
            and str(merged.get("text_hex") or "").lower() == "#ffffff"
            and str(merged.get("role_hex") or "").lower() == "#ffffff"
        ):
            merged["text_hex"] = str(base["slots"][key]["text_hex"])
            merged["role_hex"] = str(base["slots"][key]["role_hex"])
        legacy = _settingsdb_color_roles_legacy_slot_payload(int(key))
        comparable_current = {
            "name": str(merged.get("name") or ""),
            "text_hex": str(merged.get("text_hex") or ""),
            "role_hex": str(merged.get("role_hex") or ""),
            "role_id": int(merged.get("role_id") or 0),
            "role_name": str(merged.get("role_name") or ""),
            "managed": bool(merged.get("managed", False)),
        }
        comparable_legacy = {
            "name": str(legacy.get("name") or ""),
            "text_hex": str(legacy.get("text_hex") or ""),
            "role_hex": str(legacy.get("role_hex") or ""),
            "role_id": 0,
            "role_name": str(legacy.get("role_name") or ""),
            "managed": False,
        }
        if comparable_current == comparable_legacy:
            merged = dict(base["slots"][key])
        elif int(key) == 10:
            legacy_name = {"Preto escuro", "Preto"}
            if (
                str(merged.get("name") or "") in legacy_name
                and str(merged.get("text_hex") or "") in {"#4a4a4a", "#000000"}
                and str(merged.get("role_hex") or "") in {"#1f1f1f", "#000000"}
                and (bool(merged.get("managed", False)) or int(merged.get("role_id") or 0) == 0)
            ):
                merged["name"] = str(base["slots"][key]["name"])
                merged["text_hex"] = str(base["slots"][key]["text_hex"])
                merged["role_hex"] = str(base["slots"][key]["role_hex"])
                if str(merged.get("role_name") or "") in {"", "Preto escuro", "Preto"}:
                    merged["role_name"] = str(base["slots"][key]["role_name"])
        base["slots"][key] = merged
    return base


async def _settingsdb_set_color_roles_config(self, guild_id: int, config: Dict[str, Any]):
    await self._save_guild_doc(guild_id, {"color_roles": deepcopy(config)})


SettingsDB.get_color_roles_config = _settingsdb_get_color_roles_config
SettingsDB.set_color_roles_config = _settingsdb_set_color_roles_config



# ===== Role icons cog =====
# Persistência da cog cogs/role_icons/. Mantém o padrão de configs por guild.

def _settingsdb_role_icons_defaults() -> Dict[str, Any]:
    return {
        "connections": [],
        "revision": 0,
    }


def _settingsdb_get_role_icons_config(self, guild_id: int) -> Dict[str, Any]:
    doc = self._get_guild_doc(int(guild_id))
    raw = deepcopy(doc.get("role_icons") or {})
    base = _settingsdb_role_icons_defaults()
    try:
        base["revision"] = max(0, int(raw.get("revision") or 0))
    except Exception:
        base["revision"] = 0
    connections: list[Dict[str, Any]] = []
    seen_roles: set[int] = set()
    for item in raw.get("connections") or []:
        if not isinstance(item, dict):
            continue
        try:
            user_id = int(item.get("user_id") or 0)
            role_id = int(item.get("role_id") or 0)
        except Exception:
            continue
        if role_id <= 0 or role_id in seen_roles:
            continue
        user_id = max(0, user_id)
        seen_roles.add(role_id)
        connections.append({
            "id": str(item.get("id") or str(role_id))[:80],
            "user_id": user_id,
            "role_id": role_id,
            "enabled": bool(item.get("enabled", True)),
            "original_icon_path": str(item.get("original_icon_path") or "")[:500],
            "original_icon_hash": str(item.get("original_icon_hash") or "")[:96],
            "last_color": str(item.get("last_color") or "")[:16],
            "last_rendered_hash": str(item.get("last_rendered_hash") or "")[:96],
            "last_status": str(item.get("last_status") or "")[:220],
            "last_updated_at": str(item.get("last_updated_at") or "")[:80],
            "created_at": str(item.get("created_at") or "")[:80],
            "updated_at": str(item.get("updated_at") or "")[:80],
        })
        if len(connections) >= 10:
            break
    base["connections"] = connections
    return base


async def _settingsdb_set_role_icons_config(self, guild_id: int, config: Dict[str, Any]):
    await self._save_guild_doc(int(guild_id), {"role_icons": deepcopy(config)})


SettingsDB.get_role_icons_config = _settingsdb_get_role_icons_config
SettingsDB.set_role_icons_config = _settingsdb_set_role_icons_config


# ===== Forms cog =====
# Persistência da cog cogs/forms/. Segue o padrão monkey-patch usado pra
# color_roles acima — mantém o SettingsDB original limpo e adiciona métodos
# por extensão.

def _settingsdb_forms_defaults() -> Dict[str, Any]:
    return {
        "enabled": False,
        "form_channel_id": 0,
        "responses_channel_id": 0,
        "active_message_id": 0,
        "active_c_trigger": {"channel_id": 0, "message_id": 0},
        "active_c_panel": {"channel_id": 0, "message_id": 0},
        "pending_reviews": [],
        "panel": {
            "title": "📝 Formulário de verificação",
            "description": "Clique no botão abaixo pra preencher sua verificação.",
            "button_label": "Preencher formulário",
            "button_emoji": "📝",
            "button_style": "primary",
            "media_url": "",
            "accent_color": "#5865F2",
        },
        "modal": {
            "title": "Nova verificação",
            "fields": [
                {
                    "id": "field1",
                    "label": "Nome",
                    "placeholder": "Leonardo",
                    "response_label": "Nome",
                    "required": True,
                    "long": False,
                    "show_in_response": True,
                    "enabled": True,
                    "min_length": 0,
                    "max_length": 120,
                },
                {
                    "id": "field2",
                    "label": "Idade e pronome",
                    "placeholder": "17, ele/dele",
                    "response_label": "Idade e pronome",
                    "required": True,
                    "long": False,
                    "show_in_response": True,
                    "enabled": True,
                    "min_length": 0,
                    "max_length": 120,
                },
                {
                    "id": "field3",
                    "label": "Descrição",
                    "placeholder": "Conta um pouco sobre você...",
                    "response_label": "Descrição",
                    "required": True,
                    "long": True,
                    "show_in_response": True,
                    "enabled": True,
                    "min_length": 0,
                    "max_length": 1000,
                },
            ],
            "field1_label": "Nome",
            "field1_placeholder": "Leonardo",
            "field1_required": True,
            "field2_label": "Idade e pronome",
            "field2_placeholder": "17, ele/dele",
            "field2_required": True,
            "field3_label": "Descrição",
            "field3_placeholder": "Conta um pouco sobre você...",
            "field3_required": True,
        },
        "response": {
            "title": "Nova Verificação",
            "intro": "",
            "footer": "Enviado por {user} • ID `{user_id}`",
            "media_url": "",
            "accent_color": "#5865F2",
        },
        "approval": {
            "enabled": False,
            "role_id": 0,
            "approve_label": "Aprovar",
            "approve_emoji": "✅",
            "approve_style": "success",
            "reject_label": "Rejeitar",
            "reject_emoji": "❌",
            "reject_style": "danger",
            "approve_dm": "✅ **Você foi aprovado em {guild}!**\nO cargo de aprovado foi aplicado, quando configurado pela staff.",
            "reject_dm": "❌ **Você foi rejeitado em {guild}.**\nConfira as regras e tente novamente se a staff permitir.",
        },
    }


def _settingsdb_get_forms_config(self, guild_id: int) -> Dict[str, Any]:
    """Lê a config da cog forms pra uma guild, mesclando com defaults.

    Sanitiza tipos pra resistir a documentos antigos sem todos os campos.
    """
    doc = self._get_guild_doc(guild_id)
    raw = deepcopy(doc.get("forms") or {})
    base = _settingsdb_forms_defaults()

    if "enabled" in raw:
        base["enabled"] = bool(raw.get("enabled"))
    else:
        base["enabled"] = bool(
            int(raw.get("form_channel_id") or 0)
            and int(raw.get("responses_channel_id") or 0)
            and int(raw.get("active_message_id") or 0)
        )

    base["form_channel_id"] = int(raw.get("form_channel_id") or 0)
    base["responses_channel_id"] = int(raw.get("responses_channel_id") or 0)
    base["active_message_id"] = int(raw.get("active_message_id") or 0)

    for key in ("active_c_trigger", "active_c_panel"):
        entry = raw.get(key) or {}
        base[key] = {
            "channel_id": int(entry.get("channel_id") or 0),
            "message_id": int(entry.get("message_id") or 0),
        }

    pending_reviews = raw.get("pending_reviews") or []
    if isinstance(pending_reviews, list):
        normalized_pending = []
        seen_messages = set()
        for item in pending_reviews:
            if not isinstance(item, dict):
                continue
            message_id = int(item.get("message_id") or 0)
            channel_id = int(item.get("channel_id") or 0)
            applicant_id = int(item.get("applicant_id") or 0)
            if not (message_id and channel_id and applicant_id) or message_id in seen_messages:
                continue
            seen_messages.add(message_id)
            values = item.get("field_values") or {}
            if not isinstance(values, dict):
                values = {}
            normalized_pending.append({
                "message_id": message_id,
                "channel_id": channel_id,
                "applicant_id": applicant_id,
                "field_values": {str(k): str(v or "") for k, v in values.items()},
                "status": "pending",
            })
        base["pending_reviews"] = normalized_pending[-250:]

    panel = raw.get("panel") or {}
    for k in ("title", "description", "button_label", "button_emoji", "button_style", "media_url", "accent_color"):
        v = panel.get(k)
        if v is not None:
            base["panel"][k] = str(v)

    modal = raw.get("modal") or {}
    # Migração leve do modelo antigo (idade/pronome + descrição) para 3 campos.
    if "field1_label" not in modal and any(k in modal for k in ("age_label", "desc_label")):
        old_age_label = str(modal.get("age_label") or base["modal"]["field2_label"])
        old_age_ph = str(modal.get("age_placeholder") or base["modal"]["field2_placeholder"])
        old_desc_label = str(modal.get("desc_label") or base["modal"]["field3_label"])
        old_desc_ph = str(modal.get("desc_placeholder") or base["modal"]["field3_placeholder"])
        base["modal"].update({
            "title": str(modal.get("title") or base["modal"]["title"]),
            "field2_label": old_age_label,
            "field2_placeholder": old_age_ph,
            "field3_label": old_desc_label,
            "field3_placeholder": old_desc_ph,
        })
    if isinstance(modal.get("fields"), list):
        base["modal"]["fields"] = deepcopy(modal.get("fields") or [])

    for k in (
        "title",
        "field1_label", "field1_placeholder", "field2_label", "field2_placeholder", "field3_label", "field3_placeholder",
    ):
        v = modal.get(k)
        if v is not None:
            base["modal"][k] = str(v)
    for k in ("field1_required", "field2_required", "field3_required"):
        if k in modal:
            base["modal"][k] = bool(modal.get(k))
    if not isinstance(modal.get("fields"), list):
        # Deixa o FormsCog converter field1/field2/field3 legados para a lista dinâmica.
        base["modal"].pop("fields", None)

    response = raw.get("response") or {}
    # Migração leve do template antigo para intro/footer, sem quebrar o layout novo.
    if "title" not in response and any(k in response for k in ("header", "body")):
        body = str(response.get("body") or "").strip()
        if body and body != "{descricao}":
            base["response"]["intro"] = body
    for k in ("title", "intro", "footer", "media_url", "accent_color"):
        v = response.get(k)
        if v is not None:
            base["response"][k] = str(v)

    approval = raw.get("approval") or {}
    for k in ("approve_label", "approve_emoji", "approve_style", "reject_label", "reject_emoji", "reject_style", "approve_dm", "reject_dm"):
        v = approval.get(k)
        if v is not None:
            base["approval"][k] = str(v)
    base["approval"]["enabled"] = bool(approval.get("enabled", base["approval"]["enabled"]))
    base["approval"]["role_id"] = int(approval.get("role_id") or 0)

    return base


async def _settingsdb_set_forms_config(self, guild_id: int, config: Dict[str, Any]):
    await self._save_guild_doc(guild_id, {"forms": deepcopy(config)})


SettingsDB.get_forms_config = _settingsdb_get_forms_config
SettingsDB.set_forms_config = _settingsdb_set_forms_config


# -----------------------------------------------------------------------------
# Estatísticas persistentes de TTS sintetizado por guild/engine.
# Usado pelo _status > Servidores. Fica no mesmo documento de guild do Mongo para
# sobreviver a reinícios sem criar outro storage.
# -----------------------------------------------------------------------------

_TTS_SYNT_ENGINE_ALIASES = {
    "edge": "edge",
    "edge_tts": "edge",
    "microsoft": "edge",
    "microsoft_edge": "edge",
    "gtts": "gtts",
    "google": "gtts",
    "gcloud": "gtts",
    "google_cloud": "gtts",
    "googlecloud": "gtts",
    "google_tts": "gtts",
    "google_translate": "gtts",
    "google_translate_tts": "gtts",
    "android_native": "android_native",
    "android": "android_native",
    "android_tts": "android_native",
    "native_android": "android_native",
    "atts": "android_native",
    "piper": "piper",
    "piper_tts": "piper",
    "teto": "teto",
    "teto_utau": "teto",
    "kasane_teto": "teto",
    "utau": "teto",
}
_TTS_SYNT_ENGINE_KEYS = ("android_native", "edge", "gtts", "piper", "teto", "other")


def _normalize_tts_synt_engine(engine: object) -> str:
    value = str(engine or "gtts").strip().lower().replace("-", "_").replace(" ", "_")
    if value.startswith("tts_agent:"):
        value = value.split(":", 1)[1] or "other"
    return _TTS_SYNT_ENGINE_ALIASES.get(value, "other")


def _normalize_tts_synt_stats(raw: object) -> Dict[str, int]:
    data = raw if isinstance(raw, dict) else {}
    engines = data.get("engines") if isinstance(data.get("engines"), dict) else data
    result = {key: 0 for key in _TTS_SYNT_ENGINE_KEYS}
    for key, value in dict(engines or {}).items():
        if str(key).strip().lower() in {"total", "updated_at"}:
            continue
        engine = _normalize_tts_synt_engine(key)
        try:
            amount = max(0, int(value or 0))
        except Exception:
            amount = 0
        result[engine] = int(result.get(engine, 0) or 0) + amount
    return result


async def _settingsdb_increment_tts_synt_count(self, guild_id: int, engine: str, amount: int = 1):
    try:
        gid = int(guild_id)
        delta = max(1, int(amount or 1))
    except Exception:
        return
    if gid <= 0:
        return

    engine_key = _normalize_tts_synt_engine(engine)
    lock = getattr(self, "_tts_synts_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        setattr(self, "_tts_synts_lock", lock)

    async with lock:
        doc = self.guild_cache.get(gid)
        if doc is None:
            doc = {"type": "guild", "guild_id": gid}
            self.guild_cache[gid] = doc

        current = _normalize_tts_synt_stats(doc.get("tts_synts"))
        current[engine_key] = int(current.get(engine_key, 0) or 0) + delta
        total = sum(int(current.get(key, 0) or 0) for key in _TTS_SYNT_ENGINE_KEYS)
        doc["tts_synts"] = {
            "engines": current,
            "total": total,
            "updated_at": time.time(),
        }

        await self.coll.update_one(
            {"type": "guild", "guild_id": gid},
            {
                "$set": {
                    "type": "guild",
                    "guild_id": gid,
                    "tts_synts.updated_at": doc["tts_synts"]["updated_at"],
                },
                "$inc": {
                    f"tts_synts.engines.{engine_key}": delta,
                    "tts_synts.total": delta,
                },
            },
            upsert=True,
        )


def _settingsdb_get_tts_synt_stats(self, guild_id: int) -> Dict[str, int]:
    try:
        gid = int(guild_id)
    except Exception:
        return {key: 0 for key in _TTS_SYNT_ENGINE_KEYS}
    doc = self.guild_cache.get(gid, {})
    return _normalize_tts_synt_stats(doc.get("tts_synts"))


def _settingsdb_get_all_tts_synt_stats(self) -> Dict[int, Dict[str, int]]:
    result: Dict[int, Dict[str, int]] = {}
    for guild_id, doc in list(self.guild_cache.items()):
        try:
            gid = int(guild_id)
        except Exception:
            continue
        result[gid] = _normalize_tts_synt_stats((doc or {}).get("tts_synts"))
    return result


SettingsDB.increment_tts_synt_count = _settingsdb_increment_tts_synt_count
SettingsDB.get_tts_synt_stats = _settingsdb_get_tts_synt_stats
SettingsDB.get_all_tts_synt_stats = _settingsdb_get_all_tts_synt_stats


# -----------------------------------------------------------------------------
# Tickets / atendimento modular.
# Mantém a configuração por guild no mesmo documento usado pelas outras cogs.
# -----------------------------------------------------------------------------

def _settingsdb_tickets_defaults() -> Dict[str, Any]:
    try:
        from cogs.tickets.constants import default_ticket_config
        return default_ticket_config()
    except Exception:
        return {
            "feature_enabled": False,
            "panel": {"channel_id": 0, "message_id": 0, "title": "🎫 Atendimento", "description": "Escolha abaixo o tipo de atendimento.", "placeholder": "Escolha uma opção", "accent_color": "#5865F2"},
            "channels": {"category_id": 0, "logs_channel_id": 0, "suggestions_channel_id": 0},
            "roles": {"staff_role_id": 0, "partnership_staff_role_id": 0, "report_staff_role_id": 0, "other_staff_role_id": 0},
            "enabled": {"partnership": True, "report": True, "suggestion": True, "other": True},
            "options": {"allow_multiple_open_tickets": False, "transcript_on_close": True, "use_server_webhook": False},
            "permissions": {
                "everyone": {"view_channel": False, "send_messages": False, "read_message_history": False, "attach_files": False, "embed_links": False, "add_reactions": False},
                "staff": {"view_channel": True, "send_messages": True, "read_message_history": True, "attach_files": True, "embed_links": True, "add_reactions": True, "manage_messages": True, "manage_channels": False},
                "creator": {"view_channel": True, "send_messages": True, "read_message_history": True, "attach_files": True, "embed_links": True, "add_reactions": True, "mention_everyone": False},
            },
            "texts": {},
            "report_types": ["Spam", "Flood", "Ofensa", "Assédio", "Golpe", "Divulgação indevida", "Conteúdo impróprio", "Raid", "Fake account", "Outro"],
            "next_ticket_number": 1,
            "active_tickets": [],
        }


def _settingsdb_get_tickets_config(self, guild_id: int) -> Dict[str, Any]:
    doc = self._get_guild_doc(guild_id)
    raw = deepcopy(doc.get("tickets") or {})
    try:
        from cogs.tickets.utils import sanitize_config
        return sanitize_config(raw)
    except Exception:
        base = _settingsdb_tickets_defaults()
        for key, value in raw.items() if isinstance(raw, dict) else []:
            if isinstance(value, dict) and isinstance(base.get(key), dict):
                base[key].update(value)
            else:
                base[key] = deepcopy(value)
        return base


async def _settingsdb_set_tickets_config(self, guild_id: int, config: Dict[str, Any]):
    try:
        from cogs.tickets.utils import sanitize_config
        tickets = sanitize_config(config)
    except Exception:
        tickets = deepcopy(config)
    await self._save_guild_doc(guild_id, {"tickets": tickets})


SettingsDB.get_tickets_config = _settingsdb_get_tickets_config
SettingsDB.set_tickets_config = _settingsdb_set_tickets_config


# -----------------------------------------------------------------------------
# Antibot / canal armadilha.
# Configuração pequena por guild; a cog mantém o canal ativo em memória e não
# consulta o Mongo no caminho comum das mensagens.
# -----------------------------------------------------------------------------

def _settingsdb_normalize_antibot_config(raw: Any) -> Dict[str, Any]:
    raw = dict(raw or {}) if isinstance(raw, dict) else {}
    try:
        channel_id = max(0, int(raw.get("channel_id") or 0))
    except Exception:
        channel_id = 0
    try:
        warning_message_id = max(0, int(raw.get("warning_message_id") or 0))
    except Exception:
        warning_message_id = 0
    try:
        updated_by = max(0, int(raw.get("updated_by") or 0))
    except Exception:
        updated_by = 0
    try:
        revision = max(0, int(raw.get("revision") or 0))
    except Exception:
        revision = 0
    return {
        "enabled": bool(raw.get("enabled")) and channel_id > 0,
        "channel_id": channel_id,
        "warning_message_id": warning_message_id,
        "updated_by": updated_by,
        "revision": revision,
    }


def _settingsdb_get_antibot_config(self, guild_id: int) -> Dict[str, Any]:
    doc = self._get_guild_doc(int(guild_id))
    return _settingsdb_normalize_antibot_config(doc.get("antibot"))


def _settingsdb_iter_antibot_configs(self) -> Dict[int, Dict[str, Any]]:
    result: Dict[int, Dict[str, Any]] = {}
    for guild_id, doc in list(self.guild_cache.items()):
        config = _settingsdb_normalize_antibot_config((doc or {}).get("antibot"))
        if config.get("enabled") and int(config.get("channel_id") or 0) > 0:
            result[int(guild_id)] = config
    return result


async def _settingsdb_set_antibot_config(self, guild_id: int, config: Dict[str, Any]):
    guild_id = int(guild_id)
    normalized = _settingsdb_normalize_antibot_config(config)
    # Persistimos primeiro e só então publicamos no cache. Assim uma falha do
    # Mongo nunca deixa painel e caminho quente discordando do estado durável.
    await self.coll.update_one(
        {"type": "guild", "guild_id": guild_id},
        {
            "$set": {
                "type": "guild",
                "guild_id": guild_id,
                "antibot": normalized,
            }
        },
        upsert=True,
    )
    doc = self._get_guild_doc(guild_id)
    doc["type"] = "guild"
    doc["guild_id"] = guild_id
    doc["antibot"] = normalized
    self.guild_cache[guild_id] = dict(doc)


SettingsDB.get_antibot_config = _settingsdb_get_antibot_config
SettingsDB.iter_antibot_configs = _settingsdb_iter_antibot_configs
SettingsDB.set_antibot_config = _settingsdb_set_antibot_config
