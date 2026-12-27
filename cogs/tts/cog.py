import inspect
import json
import tempfile
from collections import OrderedDict
from dataclasses import dataclass
from enum import Enum, auto
import contextlib
import asyncio
import logging
import time
import os
import re
import weakref
import unicodedata
import uuid
from typing import Awaitable, Callable, Optional

import discord
from discord import app_commands
from discord.ext import commands


import config
from utility.help_activity import remember_help_category

from cogs.musica.integracoes.tts import (
    agendar_idle_musica,
    atualizar_ocupacao_ou_agendar_idle,
    deve_bloquear_voz_tts_local,
    cliente_voz_pertence_musica,
    estado_cliente_voz_musical,
    musica_ativa,
)

logger = logging.getLogger(__name__)
from .audio import GuildTTSState, QueueItem, TTSAudioMixin, TTS_BOOT_WARMUP_ENABLED, TTS_TEMP_DIR
from .chatbot_actions import ChatbotVoiceActionsMixin, ChatbotVoiceActionBlocked
from .failure_notices import notify_tts_failure, diagnose_voice_access
from .common import (
    _guild_scoped,
    _shorten,
    _replace_custom_emojis_for_tts,
    _normalize_spaces,
    _speech_name,
    _looks_pronounceable_for_tts,
    _extract_primary_domain,
    _expand_abbreviations_for_tts,
    USER_MENTION_PATTERN,
    ROLE_MENTION_PATTERN,
    CHANNEL_MENTION_PATTERN,
    URL_PATTERN,
    DISCORD_CHANNEL_URL_PATTERN,
    _ATTACHMENT_IMAGE_EXTENSIONS,
    _ATTACHMENT_VIDEO_EXTENSIONS,
    get_gtts_languages,
    build_gtts_language_aliases,
    validate_mode,
)
from .utils.embed import (
    make_embed,
    build_expired_panel_embed,
    build_toggle_embed,
    build_status_embed,
    build_settings_embed,
    status_voice_channel_text,
    spoken_name_status_text,
)
from .prefix import dispatch_prefix_control_command, build_prefix_routing_config, match_engine_prefix, has_speech_after_prefix
from .mensagens.referencias import (
    descricoes_anexos_tts,
    referencia_canal_tts,
    referencia_cargo_tts,
    referencia_link_tts,
    referencia_usuario_tts,
)
from .mensagens.renderizacao import renderizar_texto_tts_mensagem, anexar_descricoes_tts
from .mensagens.triagem import analisar_mensagem_para_tts
from .mensagens.despacho import despachar_mensagem_tts
from .configuracao.regras_de_fala import alvo_ignorado_tts
from .utils.resolution import (
    normalize_rate_value,
    normalize_pitch_value,
    normalize_language_query,
    resolve_gtts_language_input,
)
from .configuracao.apelidos import (
    obter_apelido_falado_salvo,
    validar_entrada_apelido_falado,
    resolver_apelido_falado,
)
from .configuracao.cargo_ignorado import (
    obter_id_cargo_ignorado_tts,
    cargo_ignorado_tts_ativo,
    obter_cargo_ignorado_tts,
    texto_cargo_ignorado_tts,
    membro_tem_cargo_ignorado_tts,
    sufixo_apelido_membro_tts,
)
from .configuracao.autocompletar import (
    opcoes_autocomplete_vozes_edge,
    opcoes_autocomplete_idiomas_gtts,
)
from .interface.visao_efeitos_avancados import VisaoEfeitosAvancadosTTS
from .interface.visoes_base import DURACAO_PAINEL_PUBLICO_TTS
from .interface.status_tts import (
    origem_configuracao_status,
    texto_booleano_status,
    distintivo_status,
    distintivo_origem_status,
    rotulo_motor_status,
    texto_canal_voz_status,
    texto_apelido_status,
    construir_embed_status_tts,
)
from .ui import (
    _BaseTTSView,
    _SimpleSelectView,
    ModeSelect,
    LanguageSelect,
    SpeedSelect,
    PitchSelect,
    VoiceRegionSelect,
    VoiceSelect,
    ToggleSelect,
    LanguageCodeModal,
    LanguageHelpView,
    BotPrefixModal,
    GTTSPrefixModal,
    EdgePrefixModal,
    SpokenNameModal,
    IgnoreRoleConfigView,
    TTS_LAUNCHER_DESCRIPTION,
    TTSPublicLauncherView,
    TTSMainPanelView,
    TTSStatusView,
    TTSTogglePanelView,
)

from .utils.panel_apply import (
    _apply_server_prefix_from_modal as apply_server_prefix_from_modal,
    _apply_mode_from_panel as apply_mode_from_panel,
    _apply_voice_from_panel as apply_voice_from_panel,
    _apply_language_from_panel as apply_language_from_panel,
    _apply_speed_from_panel as apply_speed_from_panel,
    _apply_pitch_from_panel as apply_pitch_from_panel,
    _apply_spoken_name_from_modal as apply_spoken_name_from_modal,
    _apply_announce_author_from_panel as apply_announce_author_from_panel,
    _apply_auto_leave_from_panel as apply_auto_leave_from_panel,
)

USER_CONFIG_ACTION_CHOICES = [
    app_commands.Choice(name="Abrir painel pessoal do usuário", value="panel"),
    app_commands.Choice(name="Alterar apelido falado do usuário", value="spoken_name"),
    app_commands.Choice(name="Resetar configurações do usuário para as do servidor", value="reset"),
]

STATUS_ACTION_CHOICES = [
    app_commands.Choice(name="Ver o meu status", value="self"),
    app_commands.Choice(name="Mostrar o status de outro usuário no chat", value="show_other"),
    app_commands.Choice(name="Copiar as configurações de outro usuário", value="copy_other"),
]

# Alertas de voz são deliberadamente conservadores: falhas transitórias ficam
# apenas nos logs. Quando algo realmente vira incidente, a DM do dono passa a
# funcionar como uma mensagem viva: agrega novas ocorrências, mostra recuperação
# e pode ser reaberta sem criar spam.
_VOICE_FAILURE_EVENT_RETENTION_SECONDS = 15 * 60
_VOICE_INCIDENT_EDIT_MIN_INTERVAL_SECONDS = 12.0
_VOICE_INCIDENT_REOPEN_WINDOW_SECONDS = 10 * 60
_VOICE_INCIDENT_STATE_RETENTION_SECONDS = 60 * 60
# Telemetria nunca pode competir com síntese/voz por recursos. O produtor usa
# put_nowait() em uma fila curta e um único consumidor faz a correlação. Em uma
# tempestade, eventos excedentes são descartados da telemetria — nunca do TTS.
_VOICE_INCIDENT_REPORT_QUEUE_MAXSIZE = 96
_VOICE_INCIDENT_WORKER_YIELD_EVERY = 16
_VOICE_FAILURE_GUILD_EVENT_MAX = 48
_VOICE_FAILURE_GLOBAL_EVENT_MAX = 192
_VOICE_INCIDENT_RECOVERY_STABILITY_SECONDS = 1.4
_VOICE_INCIDENT_BOOT_CONTEXT_SECONDS = 3 * 60
_VOICE_LEAVE_RETRY_SECONDS = 60.0
_VOICE_EXIT_RETRY_LIMIT = 128


class _VoiceLeaveResult(Enum):
    CONFIRMED = auto()
    UNCONFIRMED = auto()
    OTHER_SESSION = auto()


@dataclass
class _VoiceLeaveCommand:
    """Um ID por guild. Guardar o par apenas enquanto uma saída for incerta."""

    message_id: int
    retry: tuple[int, str | None] | None = None
    expiry: asyncio.TimerHandle | None = None

    def clear_retry(self) -> None:
        self.retry = None
        if self.expiry is not None:
            self.expiry.cancel()
            self.expiry = None


@dataclass
class _PendingVoiceExit:
    session: tuple[int, str | None]
    gateway_id: str | None
    expiry: asyncio.TimerHandle


@dataclass
class _VoiceBinding:
    session: tuple[int, str | None]
    client: object | None
    gateway_id: str | None
    retry: bool = False
    original: tuple[int, str | None] | None = None
    only_if_absent: bool = False


@dataclass
class _RevokedVoiceRestore:
    """Prova local da tentativa revogada, preservada enquanto a saída for incerta."""

    target: tuple[int, str | None]
    gateway_id: str | None = None
    client: Callable[[], object | None] | None = None
    disconnect_started: bool = False
    disconnecting: bool = False
    joining: bool = False

    def observe(self, client, gateway_id=None) -> None:
        if client is not None and self.client is None:
            try:
                self.client = weakref.ref(client)
            except TypeError:
                # Protocolos simples sem suporte a referências fracas.
                self.client = lambda: client
        self.gateway_id = self.gateway_id or gateway_id or getattr(client, "session_id", None)

    def matches(self, channel_id, client, gateway_id) -> bool:
        if channel_id != self.target[0]:
            return False
        # Outro objeto pode representar a mesma sessão do gateway. Sem
        # identidade, só a troca comprovada do cliente distingue a entrada.
        if not self.gateway_id and self.client is not None:
            self.gateway_id = getattr(self.client(), "session_id", None)
        if self.gateway_id and gateway_id:
            return self.gateway_id == gateway_id
        return client is None or self.client is None or self.client() is client


def _voice_identity_matches(client, channel_id, gateway_id) -> bool:
    """Um evento atrasado pode ter substituído me.voice antes do listener."""
    if client is None:
        return True
    client_id = getattr(client, "session_id", None)
    return (getattr(getattr(client, "channel", None), "id", None) == channel_id
            and (not client_id or client_id == gateway_id))


class TTSVoice(ChatbotVoiceActionsMixin, TTSAudioMixin, commands.GroupCog, group_name="tts", group_description="Comandos de texto para fala"):
    server = app_commands.Group(name="server", description="Configurações padrão do servidor")
    voices = app_commands.Group(name="voices", description="Listas de vozes e idiomas")

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.guild_states: dict[int, GuildTTSState] = {}
        self.edge_voice_cache: list[str] = []
        self.edge_voice_names: set[str] = set()
        self.gtts_languages: dict[str, str] = get_gtts_languages()
        self.gtts_language_aliases: dict[str, str] = build_gtts_language_aliases(self.gtts_languages)
        self._recent_tts_message_ids: dict[int, float] = OrderedDict()
        self._tts_entry_seen: OrderedDict[int, float] = OrderedDict()
        self._tts_message_tasks: dict[int, asyncio.Task] = {}
        self._voice_connect_locks: dict[int, asyncio.Lock] = {}
        self._chatbot_temporary_voice_channels: dict[int, int] = {}
        self._prefix_panel_cooldowns: dict[tuple[int, int, str], float] = {}
        self._active_prefix_panels: dict[tuple[int, int, str], tuple[discord.Message, discord.ui.View]] = {}
        self._public_panel_states: dict[int, dict] = {}
        self._status_views_by_target: dict[tuple[int, int], weakref.WeakSet[TTSStatusView]] = {}
        self._status_refresh_locks: dict[tuple[int, int], asyncio.Lock] = {}
        self._status_refresh_tasks: dict[tuple[int, int], asyncio.Task] = {}
        self._status_refresh_pending: set[tuple[int, int]] = set()
        self._last_announced_author_by_guild: dict[int, int] = {}
        self._app_command_id_cache: dict[object, tuple[float, dict[str, int]]] = {}
        self._voice_restore_task: asyncio.Task | None = None
        self._runtime_voice_restore_tasks: dict[int, asyncio.Task] = {}
        self._runtime_voice_restore_failures: dict[int, int] = {}
        self._runtime_voice_restore_next_allowed_at: dict[int, float] = {}
        self._runtime_voice_restore_suppressed_until: dict[int, float] = {}
        self._expected_voice_channel_ids: dict[int, int] = {}
        self._manual_voice_disconnect_until: dict[int, float] = {}
        self._voice_post_connect_pending: dict[int, object] = {}
        self._voice_bindings: dict[int, _VoiceBinding] = {}
        self._voice_leave_commands: dict[int, _VoiceLeaveCommand] = {}
        self._pending_voice_exits: OrderedDict[int, _PendingVoiceExit] = OrderedDict()
        # O par de uma sessão ainda restaurável sobrevive à perda do cliente.
        # A reserva só existe enquanto uma tentativa de restauração estiver em curso.
        self._voice_restore_origins: dict[int, tuple[int, str | None]] = {}
        self._voice_restore_reservations: dict[int, tuple[int, str | None]] = {}
        self._voice_disconnecting: dict[int, object | None] = {}
        self._voice_restore_targets: dict[int, tuple[int, str | None]] = {}
        self._voice_restore_finished: dict[int, asyncio.Event] = {}
        self._voice_restore_arrivals: dict[int, tuple[object, str | None]] = {}
        self._revoked_voice_restores: dict[int, _RevokedVoiceRestore] = {}
        self._voice_failure_events_by_guild: dict[tuple[int, str], list[float]] = {}
        self._voice_failure_events_global: dict[str, list[tuple[float, int]]] = {}
        self._voice_incidents: dict[tuple[str, int, str], dict[str, object]] = {}
        self._voice_incident_recovery_tasks: dict[int, asyncio.Task] = {}
        self._voice_incident_report_queue: asyncio.Queue = asyncio.Queue(maxsize=_VOICE_INCIDENT_REPORT_QUEUE_MAXSIZE)
        self._voice_incident_report_worker_task: asyncio.Task | None = None
        self._voice_incident_dropped_reports: int = 0
        self._voice_incident_last_drop_log_mono: float = 0.0
        self._voice_incident_boot_mono: float = time.monotonic()
        self._voice_incident_shutdown: bool = False
        self._voice_failure_dm_target_id: int | None = None
        self._voice_failure_dm_target_verified: bool = False
        self._voice_auto_restore_enabled: bool = bool(getattr(config, "TTS_VOICE_AUTO_RESTORE_ENABLED", True))

    async def cog_load(self):
        self._voice_incident_shutdown = False
        await asyncio.to_thread(self._prime_tts_runtime)
        from osaka_cd.bundled import initialize_bundled_cds
        await initialize_bundled_cds()
        await self._load_cached_edge_voices()
        self._edge_voice_refresh_task = self._schedule_tts_background(self._load_edge_voices())
        self._ensure_tts_agent_health_task()
        self._ensure_voice_incident_report_worker()
        from .interface.painel_canto import start_catalog_watch
        start_catalog_watch(self)
        from osaka_cd.bundled import refresh_bundled_cd_artwork
        self._schedule_tts_background(refresh_bundled_cd_artwork())
        from osaka_cd.import_artwork_repair import refresh_imported_cd_artwork
        self._schedule_tts_background(refresh_imported_cd_artwork())
        if TTS_BOOT_WARMUP_ENABLED:
            self._schedule_tts_background(self._boot_warmup())
        if self._voice_auto_restore_enabled:
            self._voice_restore_task = asyncio.create_task(self._restore_voice_sessions_after_ready())
        else:
            print("[tts_voice] restore automático de call desativado por TTS_VOICE_AUTO_RESTORE_ENABLED=false")

    def cog_unload(self):
        for command in self._voice_leave_commands.values():
            command.clear_retry()
        self._voice_leave_commands.clear()
        from .interface.painel_canto import stop_catalog_watch
        stop_catalog_watch(self)
        self._voice_incident_shutdown = True
        self._cancel_tts_agent_health_task()
        self._shutdown_tts_runtime()
        for guild_id in list(self._runtime_voice_restore_tasks):
            self._cancel_runtime_voice_restore(guild_id)
        self._voice_bindings.clear()
        for guild_id in list(self._pending_voice_exits):
            self._forget_voice_exit(guild_id)
        self._voice_post_connect_pending.clear()
        self._voice_restore_origins.clear()
        self._voice_restore_reservations.clear()
        self._voice_disconnecting.clear()
        self._voice_restore_targets.clear()
        self._voice_restore_finished.clear()
        self._voice_restore_arrivals.clear()
        self._revoked_voice_restores.clear()
        close_phone_worker_session = getattr(self, "_close_phone_worker_http_session", None)
        if callable(close_phone_worker_session):
            close_phone_worker_session()
        task = getattr(self, "_voice_restore_task", None)
        if task is not None and not task.done():
            task.cancel()
        for incident in list(getattr(self, "_voice_incidents", {}).values()):
            refresh_task = incident.get("_refresh_task") if isinstance(incident, dict) else None
            if isinstance(refresh_task, asyncio.Task) and not refresh_task.done():
                refresh_task.cancel()
        for recovery_task in list(getattr(self, "_voice_incident_recovery_tasks", {}).values()):
            if recovery_task is not None and not recovery_task.done():
                recovery_task.cancel()
        report_worker = getattr(self, "_voice_incident_report_worker_task", None)
        if report_worker is not None and not report_worker.done():
            report_worker.cancel()

    async def _get_root_command_ids_cached(self, guild: discord.Guild | None = None, *, ttl_seconds: float = 600.0) -> dict[str, int]:
        return await fetch_root_command_ids_cached(
            self.bot,
            self._app_command_id_cache,
            guild,
            ttl_seconds=ttl_seconds,
            include_global_fallback=False,
        )

    def _get_db(self):
        return getattr(self.bot, "settings_db", None)

    def _voice_channel_name(self, channel) -> str:
        if channel is None:
            return "canal desconhecido"
        name = getattr(channel, "name", None) or "canal desconhecido"
        channel_id = getattr(channel, "id", None)
        if channel_id:
            return f"{name} (`{channel_id}`)"
        return str(name)

    def _voice_permissions_report(self, guild: discord.Guild, voice_channel) -> str:
        member = getattr(guild, "me", None)
        if member is None and getattr(self.bot, "user", None) is not None:
            try:
                member = guild.get_member(self.bot.user.id)
            except Exception:
                member = None
        if member is None or voice_channel is None:
            return "não consegui ler o membro/canal do bot"
        try:
            perms = voice_channel.permissions_for(member)
        except Exception as e:
            return f"não consegui ler permissões: {type(e).__name__}: {e}"

        parts = [
            f"Ver canal: {'sim' if getattr(perms, 'view_channel', False) else 'não'}",
            f"Conectar: {'sim' if getattr(perms, 'connect', False) else 'não'}",
            f"Falar: {'sim' if getattr(perms, 'speak', False) else 'não'}",
            f"Mover membros: {'sim' if getattr(perms, 'move_members', False) else 'não'}",
        ]
        return " • ".join(parts)

    def _diagnose_voice_connect_precheck(self, guild: discord.Guild, voice_channel) -> str | None:
        if guild is None:
            return "guild ausente antes da conexão"
        if voice_channel is None:
            return "canal de voz ausente antes da conexão"
        if not isinstance(voice_channel, (discord.VoiceChannel, discord.StageChannel)):
            return f"canal inválido para voz: {type(voice_channel).__name__}"

        member = getattr(guild, "me", None)
        if member is None and getattr(self.bot, "user", None) is not None:
            try:
                member = guild.get_member(self.bot.user.id)
            except Exception:
                member = None
        if member is None:
            # O cache de membros não é requisito para o handshake de voz. Bloquear
            # aqui cria falso negativo: voice_channel.connect() consegue conectar
            # mesmo quando guild.me/get_member ainda não foi hidratado. Deixe o
            # Discord ser a fonte de verdade e trate uma eventual exceção real.
            print(
                f"[tts_voice] pré-checagem sem membro do bot no cache; conexão seguirá | "
                f"guild={getattr(guild, 'id', None)} channel={getattr(voice_channel, 'id', None)}"
            )
            return None

        try:
            perms = voice_channel.permissions_for(member)
        except Exception as e:
            # Falha ao calcular permissões localmente também não prova que o bot
            # não pode conectar. O handshake real fornece Forbidden/HTTPException
            # quando houver um bloqueio efetivo.
            print(
                f"[tts_voice] não consegui checar permissões localmente; conexão seguirá | "
                f"guild={getattr(guild, 'id', None)} channel={getattr(voice_channel, 'id', None)} "
                f"error={type(e).__name__}: {e}"
            )
            return None

        missing: list[str] = []
        if not getattr(perms, "view_channel", False):
            missing.append("Ver Canal")
        if not getattr(perms, "connect", False):
            missing.append("Conectar")
        if not getattr(perms, "speak", False):
            missing.append("Falar")
        if missing:
            return "faltam permissões no canal de voz: " + ", ".join(missing)

        try:
            current_vc = self._get_voice_client_for_guild(guild)
            current_channel = getattr(current_vc, "channel", None) if current_vc is not None else None
            already_in_target = bool(
                current_vc is not None
                and self._voice_client_is_connected(current_vc)
                and getattr(current_channel, "id", None) == getattr(voice_channel, "id", None)
            )
            user_limit = int(getattr(voice_channel, "user_limit", 0) or 0)
            if not already_in_target and user_limit > 0 and len(getattr(voice_channel, "members", []) or []) >= user_limit and not getattr(perms, "move_members", False):
                return f"canal cheio ({len(getattr(voice_channel, 'members', []) or [])}/{user_limit}) e o bot não tem Mover Membros para furar o limite"
        except Exception:
            pass

        return None

    def _classify_voice_connect_exception(self, exc: BaseException) -> str:
        if isinstance(exc, asyncio.TimeoutError):
            return "timeout no handshake de voz com o Discord"
        if isinstance(exc, discord.Forbidden):
            return "Discord recusou por falta de permissão"
        if isinstance(exc, discord.NotFound):
            return "canal/servidor não encontrado pelo Discord"
        if isinstance(exc, discord.HTTPException):
            return "Discord retornou erro HTTP durante a conexão de voz"
        if isinstance(exc, discord.ClientException):
            msg = str(exc).lower()
            if "already connected" in msg:
                return "o discord.py acha que já existe uma conexão de voz nesse servidor"
            return "discord.py bloqueou a conexão por estado de cliente inválido"

        exc_name = type(exc).__name__
        msg = str(exc).lower()
        if exc_name == "OpusNotLoaded" or "opus" in msg:
            return "Opus/lib de áudio não carregou corretamente"
        if "closing transport" in msg:
            return "transporte de voz estava fechando durante a conexão"
        if "not connected to voice" in msg:
            return "estado interno dizia que o bot não estava conectado à voz"
        return f"erro inesperado ao conectar na call ({exc_name})"

    def _format_voice_exception(self, exc: BaseException | None) -> str:
        if exc is None:
            return "sem exceção técnica; falhou em pré-checagem ou retornou None"
        return _shorten(f"{type(exc).__name__}: {exc}", 900)

    def _voice_failure_policy(self, reason: str, exc: BaseException | None) -> dict[str, object]:
        reason_text = str(reason or "falha de voz não classificada").strip()
        lowered = reason_text.lower()
        exc_name = type(exc).__name__ if exc is not None else ""
        exc_text = str(exc or "").lower()

        # Situações esperadas que dependem do estado momentâneo do servidor não
        # são incidentes do bot e nunca devem acordar o dono por DM.
        if "canal cheio" in lowered:
            return {"category": "channel_full", "label": "Canal de voz cheio", "suppress": True}
        if "canal de voz ausente" in lowered or "guild ausente" in lowered:
            return {"category": "stale_target", "label": "Destino de voz ficou indisponível", "suppress": True}

        # guild.me pode ficar temporariamente indisponível durante sincronização
        # de cache. Uma guild isolada é ruído; várias guilds ao mesmo tempo
        # sugerem problema real de cache/intents e passam a ser acionáveis.
        if "não consegui encontrar o membro do bot" in lowered:
            return {
                "category": "bot_member_unavailable",
                "label": "Estado do bot indisponível durante conexões de voz",
                "threshold": 6,
                "window": 600.0,
                "global_threshold": 3,
                "global_window": 300.0,
                "severity": "high",
            }

        if "não consegui checar permissões" in lowered or "não consegui ler permissões" in lowered:
            return {
                "category": "permission_precheck",
                "label": "Leitura de permissões de voz está falhando repetidamente",
                "threshold": 5,
                "window": 600.0,
                "global_threshold": 3,
                "global_window": 300.0,
                "severity": "high",
            }

        if isinstance(exc, discord.Forbidden) or "faltam permissões" in lowered or "falta de permissão" in lowered:
            return {
                "category": "permissions",
                "label": "Permissões de voz impedindo o TTS",
                "threshold": 3,
                "window": 600.0,
                "global_threshold": 0,
                "severity": "high",
            }

        if exc_name == "OpusNotLoaded" or "opus" in lowered or "opus" in exc_text:
            return {
                "category": "audio_runtime",
                "label": "Runtime local de áudio indisponível",
                "threshold": 1,
                "window": 300.0,
                "global_threshold": 0,
                "severity": "critical",
                "immediate": True,
            }

        if isinstance(exc, asyncio.TimeoutError) or "timeout" in lowered:
            return {
                "category": "voice_timeout",
                "label": "Timeouts persistentes na conexão de voz",
                "threshold": 3,
                "window": 300.0,
                "global_threshold": 3,
                "global_window": 300.0,
                "severity": "high",
            }

        if isinstance(exc, discord.NotFound) or "não encontrado pelo discord" in lowered:
            return {
                "category": "discord_voice_not_found",
                "label": "Destino de voz repetidamente não encontrado",
                "threshold": 3,
                "window": 300.0,
                "global_threshold": 0,
                "severity": "high",
            }

        if isinstance(exc, discord.HTTPException) or "erro http" in lowered:
            return {
                "category": "discord_voice_http",
                "label": "Falhas persistentes do Discord Voice",
                "threshold": 3,
                "window": 300.0,
                "global_threshold": 3,
                "global_window": 300.0,
                "severity": "high",
            }

        if (
            "closing transport" in lowered
            or "closing transport" in exc_text
            or "transporte de voz estava fechando" in lowered
            or "not connected to voice" in lowered
            or "not connected to voice" in exc_text
            or "estado interno dizia que o bot não estava conectado" in lowered
            or "já existe uma conexão de voz" in lowered
            or "estado de cliente inválido" in lowered
        ):
            return {
                "category": "voice_state",
                "label": "Estado de conexão de voz não está se recuperando",
                "threshold": 4,
                "window": 300.0,
                "global_threshold": 3,
                "global_window": 300.0,
                "severity": "high",
            }

        # Exceções não reconhecidas são as mais úteis para detectar regressões de
        # código. Ainda exigimos repetição para não transformar um evento isolado
        # em incidente, exceto quando o runtime local já foi classificado acima.
        return {
            "category": "unexpected",
            "label": "Falha inesperada e recorrente no subsistema de voz",
            "threshold": 2,
            "window": 300.0,
            "global_threshold": 2,
            "global_window": 300.0,
            "severity": "critical",
        }

    def _voice_failure_context_profile(self, context: str) -> dict[str, object]:
        """Classifica impacto sem I/O e sem heurística externa.

        O perfil usa apenas o caminho que já estava sendo executado. Isso deixa a
        DM mais útil sem adicionar health-check, consulta ao Mongo ou request ao
        Discord no hot path do TTS.
        """
        raw = str(context or "entrada na call").strip()
        lowered = raw.lower()
        if "entrada automática do tts" in lowered:
            return {
                "stage": "conexão de voz antes da reprodução",
                "source": "mensagem TTS solicitada por usuário",
                "impact": "user_blocking",
                "impact_text": "Uma tentativa real de TTS não conseguiu chegar à reprodução na call",
                "threshold_multiplier": 1,
            }
        if "entrada manual" in lowered:
            return {
                "stage": "conexão de voz solicitada manualmente",
                "source": "painel/comando de entrada",
                "impact": "operator_action",
                "impact_text": "Uma ação manual de entrada na call falhou",
                "threshold_multiplier": 1,
            }
        if "restore automático" in lowered or "restore em runtime" in lowered:
            return {
                "stage": "restauração automática da sessão de voz",
                "source": "recuperação em background",
                "impact": "background",
                "impact_text": "Falha observada em recuperação automática; impacto ao usuário ainda não foi confirmado",
                # Restore é útil como evidência, mas uma única guild precisa de
                # persistência maior antes de interromper o dono por DM.
                "threshold_multiplier": 2,
            }
        return {
            "stage": "conexão de voz",
            "source": "subsistema de voz",
            "impact": "unknown",
            "impact_text": "Impacto funcional ainda não determinado",
            "threshold_multiplier": 1,
        }

    def _prune_voice_incident_tracking(self, now: float) -> None:
        retention_floor = now - _VOICE_FAILURE_EVENT_RETENTION_SECONDS
        for key, values in list(self._voice_failure_events_by_guild.items()):
            kept = [stamp for stamp in values if stamp >= retention_floor]
            if kept:
                self._voice_failure_events_by_guild[key] = kept[-_VOICE_FAILURE_GUILD_EVENT_MAX:]
            else:
                self._voice_failure_events_by_guild.pop(key, None)
        for category, values in list(self._voice_failure_events_global.items()):
            kept = [(stamp, gid) for stamp, gid in values if stamp >= retention_floor]
            if kept:
                self._voice_failure_events_global[category] = kept[-_VOICE_FAILURE_GLOBAL_EVENT_MAX:]
            else:
                self._voice_failure_events_global.pop(category, None)

        closed_floor = now - _VOICE_INCIDENT_STATE_RETENTION_SECONDS
        for key, incident in list(self._voice_incidents.items()):
            status = str(incident.get("status") or "active")
            closed_at = float(incident.get("closed_mono") or 0.0)
            if status not in {"recovered", "merged"} or closed_at <= 0.0 or closed_at >= closed_floor:
                continue
            refresh_task = incident.get("_refresh_task")
            if isinstance(refresh_task, asyncio.Task) and not refresh_task.done():
                refresh_task.cancel()
            self._voice_incidents.pop(key, None)

    def _voice_incident_key(self, scope: str, guild_id: int, category: str) -> tuple[str, int, str]:
        return (scope, int(guild_id) if scope == "guild" else 0, str(category))

    def _new_voice_incident_state(
        self,
        *,
        key: tuple[str, int, str],
        scope: str,
        category: str,
        policy: dict[str, object],
        now: float,
        now_epoch: float,
        first_event_mono: float,
        event_count: int,
        guild_counts: dict[int, int],
    ) -> dict[str, object]:
        started_mono = min(now, max(0.0, float(first_event_mono or now)))
        started_epoch = max(0.0, now_epoch - max(0.0, now - started_mono))
        affected = {int(gid) for gid in guild_counts if int(gid) > 0}
        return {
            "key": key,
            "scope": scope,
            "category": category,
            "policy": dict(policy),
            "status": "active",
            "incident_id": f"VOICE-{int(now_epoch)}-{category.replace('_', '')[:4].upper()}",
            "opened_mono": started_mono,
            "opened_epoch": started_epoch,
            "cycle_started_mono": started_mono,
            "cycle_started_epoch": started_epoch,
            "last_failure_mono": now,
            "last_failure_epoch": now_epoch,
            "event_count": max(1, int(event_count)),
            "cycle_event_count": max(1, int(event_count)),
            "guild_event_counts": dict(guild_counts),
            "affected_guild_ids": affected,
            "recovered_guild_ids": set(),
            "peak_guilds": max(1, len(affected)),
            "recurrences": 0,
            "user_impact_seen": False,
            "operator_impact_seen": False,
            "last_stage": "conexão de voz",
            "last_source": "subsistema de voz",
            "last_impact": "unknown",
            "last_impact_text": "Impacto funcional ainda não determinado",
            "opened_after_boot_seconds": None,
            "message": None,
            "last_edit_mono": 0.0,
            "last_sync_attempt_mono": 0.0,
            "closed_mono": 0.0,
            "closed_epoch": 0.0,
            "last_reason": "",
            "last_context": "",
            "last_exception": "",
            "last_permissions": "",
            "last_guild_id": 0,
            "last_guild_name": "",
            "last_channel_name": "",
            "recovery_context": "",
            "recovery_guild_name": "",
            "recovery_channel_name": "",
            "merged_into": "",
            "_refresh_task": None,
            "_io_lock": asyncio.Lock(),
        }

    def _reopen_voice_incident_state(
        self,
        incident: dict[str, object],
        *,
        now: float,
        now_epoch: float,
        first_event_mono: float,
        event_count: int,
        guild_counts: dict[int, int],
        policy: dict[str, object],
    ) -> None:
        started_mono = min(now, max(0.0, float(first_event_mono or now)))
        started_epoch = max(0.0, now_epoch - max(0.0, now - started_mono))
        affected = {int(gid) for gid in guild_counts if int(gid) > 0}
        incident["policy"] = dict(policy)
        incident["status"] = "reopened"
        incident["cycle_started_mono"] = started_mono
        incident["cycle_started_epoch"] = started_epoch
        incident["last_failure_mono"] = now
        incident["last_failure_epoch"] = now_epoch
        incident["event_count"] = max(0, int(incident.get("event_count") or 0)) + max(1, int(event_count))
        incident["cycle_event_count"] = max(1, int(event_count))
        incident["guild_event_counts"] = dict(guild_counts)
        incident["affected_guild_ids"] = affected
        incident["recovered_guild_ids"] = set()
        incident["peak_guilds"] = max(int(incident.get("peak_guilds") or 1), len(affected), 1)
        incident["recurrences"] = max(0, int(incident.get("recurrences") or 0)) + 1
        incident["closed_mono"] = 0.0
        incident["closed_epoch"] = 0.0
        incident["recovery_context"] = ""
        incident["recovery_guild_name"] = ""
        incident["recovery_channel_name"] = ""
        incident["merged_into"] = ""

    def _apply_voice_incident_event(
        self,
        incident: dict[str, object],
        *,
        guild_id: int,
        now: float,
        now_epoch: float,
    ) -> None:
        counts = incident.get("guild_event_counts")
        if not isinstance(counts, dict):
            counts = {}
            incident["guild_event_counts"] = counts
        gid = int(guild_id)
        counts[gid] = max(0, int(counts.get(gid, 0) or 0)) + 1

        affected = incident.get("affected_guild_ids")
        if not isinstance(affected, set):
            affected = set()
            incident["affected_guild_ids"] = affected
        if gid > 0:
            affected.add(gid)

        recovered = incident.get("recovered_guild_ids")
        if isinstance(recovered, set):
            recovered.discard(gid)

        incident["last_failure_mono"] = now
        incident["last_failure_epoch"] = now_epoch
        incident["event_count"] = max(0, int(incident.get("event_count") or 0)) + 1
        incident["cycle_event_count"] = max(0, int(incident.get("cycle_event_count") or 0)) + 1
        incident["peak_guilds"] = max(int(incident.get("peak_guilds") or 1), len(affected), 1)

    def _reserve_voice_failure_alert(
        self,
        guild_id: int,
        *,
        reason: str,
        exc: BaseException | None,
        context: str = "entrada na call",
    ) -> dict[str, object] | None:
        policy = self._voice_failure_policy(reason, exc)
        context_profile = self._voice_failure_context_profile(context)
        if bool(policy.get("suppress")):
            return None

        now = time.monotonic()
        now_epoch = time.time()
        self._prune_voice_incident_tracking(now)

        category = str(policy.get("category") or "unexpected")
        guild_id = int(guild_id)
        guild_key = (guild_id, category)
        guild_events = self._voice_failure_events_by_guild.setdefault(guild_key, [])
        guild_events.append(now)
        if len(guild_events) > _VOICE_FAILURE_GUILD_EVENT_MAX:
            del guild_events[:-_VOICE_FAILURE_GUILD_EVENT_MAX]
        global_events = self._voice_failure_events_global.setdefault(category, [])
        global_events.append((now, guild_id))
        if len(global_events) > _VOICE_FAILURE_GLOBAL_EVENT_MAX:
            del global_events[:-_VOICE_FAILURE_GLOBAL_EVENT_MAX]

        window = max(1.0, float(policy.get("window") or 300.0))
        recent_guild = [stamp for stamp in guild_events if stamp >= now - window]
        direct_count = len(recent_guild)
        threshold = max(0, int(policy.get("threshold") or 0))
        threshold_multiplier = max(1, int(context_profile.get("threshold_multiplier") or 1))
        effective_threshold = threshold * threshold_multiplier if threshold > 0 else 0

        global_window = max(1.0, float(policy.get("global_window") or window))
        recent_global = [(stamp, gid) for stamp, gid in global_events if stamp >= now - global_window]
        distinct_guilds = {gid for _, gid in recent_global if gid > 0}
        global_threshold = max(0, int(policy.get("global_threshold") or 0))
        global_event_threshold = (
            max(global_threshold, int(policy.get("global_event_threshold") or (global_threshold * 2)))
            if global_threshold > 0
            else 0
        )

        trigger_scope = ""
        if bool(policy.get("immediate")):
            trigger_scope = "guild"
        elif (
            global_threshold > 0
            and len(distinct_guilds) >= global_threshold
            and len(recent_global) >= global_event_threshold
        ):
            # Quando a mesma falha já aparece em várias guilds, o incidente global
            # é mais útil do que uma sequência de alertas locais.
            trigger_scope = "global"
        elif effective_threshold > 0 and direct_count >= effective_threshold:
            trigger_scope = "guild"

        global_incident_key = self._voice_incident_key("global", 0, category)
        local_incident_key = self._voice_incident_key("guild", guild_id, category)
        global_incident = self._voice_incidents.get(global_incident_key)
        local_incident = self._voice_incidents.get(local_incident_key)

        if isinstance(global_incident, dict) and str(global_incident.get("status")) in {"active", "reopened"}:
            self._apply_voice_incident_event(global_incident, guild_id=guild_id, now=now, now_epoch=now_epoch)
            return {"action": "update", "state": global_incident}

        if trigger_scope == "global":
            guild_counts: dict[int, int] = {}
            for _, gid in recent_global:
                if gid > 0:
                    guild_counts[gid] = guild_counts.get(gid, 0) + 1
            first_event = min((stamp for stamp, _ in recent_global), default=now)

            # Se o mesmo incidente global acabou de se recuperar, reabra a DM
            # global anterior antes de considerar promover uma mensagem local.
            # Isso preserva um único histórico visual para a mesma reincidência.
            if isinstance(global_incident, dict):
                closed_mono = float(global_incident.get("closed_mono") or 0.0)
                if (
                    str(global_incident.get("status") or "") == "recovered"
                    and closed_mono > 0.0
                    and now - closed_mono <= _VOICE_INCIDENT_REOPEN_WINDOW_SECONDS
                ):
                    self._reopen_voice_incident_state(
                        global_incident,
                        now=now,
                        now_epoch=now_epoch,
                        first_event_mono=first_event,
                        event_count=len(recent_global),
                        guild_counts=guild_counts,
                        policy=policy,
                    )
                    for other in list(self._voice_incidents.values()):
                        if other is global_incident or not isinstance(other, dict):
                            continue
                        if (
                            str(other.get("category") or "") == category
                            and str(other.get("scope") or "") == "guild"
                            and str(other.get("status") or "") in {"active", "reopened"}
                        ):
                            other["status"] = "merged"
                            other["merged_into"] = str(global_incident.get("incident_id") or "incidente global")
                            other["closed_mono"] = now
                            other["closed_epoch"] = now_epoch
                            self._schedule_owner_voice_incident_refresh(other, force=True)
                    return {"action": "reopen", "state": global_incident}

            # Se uma guild já abriu este mesmo problema, promova a própria DM para
            # escopo global em vez de mandar outra mensagem ao dono.
            promotable = local_incident if isinstance(local_incident, dict) and str(local_incident.get("status")) in {"active", "reopened"} else None
            if promotable is None:
                for candidate in self._voice_incidents.values():
                    if (
                        isinstance(candidate, dict)
                        and str(candidate.get("category") or "") == category
                        and str(candidate.get("scope") or "") == "guild"
                        and str(candidate.get("status") or "") in {"active", "reopened"}
                    ):
                        promotable = candidate
                        break

            if promotable is not None:
                old_key = promotable.get("key")
                if isinstance(old_key, tuple):
                    self._voice_incidents.pop(old_key, None)
                promotable["key"] = global_incident_key
                promotable["scope"] = "global"
                promotable["policy"] = dict(policy)
                promotable["last_failure_mono"] = now
                promotable["last_failure_epoch"] = now_epoch
                promotable["cycle_event_count"] = max(int(promotable.get("cycle_event_count") or 0), len(recent_global))
                promotable["event_count"] = max(int(promotable.get("event_count") or 0), len(recent_global))
                counts = promotable.get("guild_event_counts")
                if not isinstance(counts, dict):
                    counts = {}
                for gid, count in guild_counts.items():
                    counts[gid] = max(int(counts.get(gid, 0) or 0), int(count))
                promotable["guild_event_counts"] = counts
                affected = promotable.get("affected_guild_ids")
                if not isinstance(affected, set):
                    affected = set()
                affected.update(guild_counts)
                promotable["affected_guild_ids"] = affected
                promotable["peak_guilds"] = max(int(promotable.get("peak_guilds") or 1), len(affected), 1)
                self._voice_incidents[global_incident_key] = promotable

                # Outras DMs locais do mesmo fingerprint viram referência histórica
                # e deixam claro que foram consolidadas, sem gerar nova mensagem.
                for other_key, other in list(self._voice_incidents.items()):
                    if other is promotable or not isinstance(other, dict):
                        continue
                    if (
                        str(other.get("category") or "") == category
                        and str(other.get("scope") or "") == "guild"
                        and str(other.get("status") or "") in {"active", "reopened"}
                    ):
                        other["status"] = "merged"
                        other["merged_into"] = str(promotable.get("incident_id") or "incidente global")
                        other["closed_mono"] = now
                        other["closed_epoch"] = now_epoch
                        self._schedule_owner_voice_incident_refresh(other, force=True)
                return {"action": "promote", "state": promotable}

            state = self._new_voice_incident_state(
                key=global_incident_key,
                scope="global",
                category=category,
                policy=policy,
                now=now,
                now_epoch=now_epoch,
                first_event_mono=first_event,
                event_count=len(recent_global),
                guild_counts=guild_counts,
            )
            self._voice_incidents[global_incident_key] = state
            return {"action": "open", "state": state}

        if isinstance(local_incident, dict) and str(local_incident.get("status")) in {"active", "reopened"}:
            self._apply_voice_incident_event(local_incident, guild_id=guild_id, now=now, now_epoch=now_epoch)
            return {"action": "update", "state": local_incident}

        if trigger_scope != "guild":
            return None

        first_event = min(recent_guild, default=now)
        guild_counts = {guild_id: max(1, direct_count)}
        if isinstance(local_incident, dict):
            closed_mono = float(local_incident.get("closed_mono") or 0.0)
            if (
                str(local_incident.get("status") or "") == "recovered"
                and closed_mono > 0.0
                and now - closed_mono <= _VOICE_INCIDENT_REOPEN_WINDOW_SECONDS
            ):
                self._reopen_voice_incident_state(
                    local_incident,
                    now=now,
                    now_epoch=now_epoch,
                    first_event_mono=first_event,
                    event_count=direct_count,
                    guild_counts=guild_counts,
                    policy=policy,
                )
                return {"action": "reopen", "state": local_incident}

        state = self._new_voice_incident_state(
            key=local_incident_key,
            scope="guild",
            category=category,
            policy=policy,
            now=now,
            now_epoch=now_epoch,
            first_event_mono=first_event,
            event_count=direct_count,
            guild_counts=guild_counts,
        )
        self._voice_incidents[local_incident_key] = state
        return {"action": "open", "state": state}

    def _update_voice_incident_context(
        self,
        incident: dict[str, object],
        guild: discord.Guild,
        voice_channel,
        *,
        reason: str,
        exc: BaseException | None,
        context: str,
    ) -> None:
        guild_id = int(getattr(guild, "id", 0) or 0)
        profile = self._voice_failure_context_profile(context)
        impact = str(profile.get("impact") or "unknown")
        incident["last_guild_id"] = guild_id
        incident["last_guild_name"] = str(getattr(guild, "name", None) or "servidor desconhecido")
        incident["last_channel_name"] = self._voice_channel_name(voice_channel)
        incident["last_reason"] = _shorten(str(reason or "falha de voz não classificada"), 1000)
        incident["last_context"] = _shorten(str(context or "entrada na call"), 500)
        incident["last_exception"] = _shorten(self._format_voice_exception(exc), 900)
        incident["last_stage"] = str(profile.get("stage") or "conexão de voz")
        incident["last_source"] = str(profile.get("source") or "subsistema de voz")
        incident["last_impact"] = impact
        incident["last_impact_text"] = str(profile.get("impact_text") or "Impacto funcional ainda não determinado")
        if impact == "user_blocking":
            incident["user_impact_seen"] = True
        elif impact == "operator_action":
            incident["operator_impact_seen"] = True

        opened_mono = float(incident.get("cycle_started_mono") or incident.get("opened_mono") or 0.0)
        boot_mono = float(getattr(self, "_voice_incident_boot_mono", 0.0) or 0.0)
        if opened_mono > 0.0 and boot_mono > 0.0:
            after_boot = max(0.0, opened_mono - boot_mono)
            incident["opened_after_boot_seconds"] = after_boot if after_boot <= _VOICE_INCIDENT_BOOT_CONTEXT_SECONDS else None

        category = str(incident.get("category") or "")
        incident["last_permissions"] = (
            _shorten(self._voice_permissions_report(guild, voice_channel), 900)
            if category == "permissions"
            else ""
        )

    async def _resolve_voice_failure_dm_target(
        self,
        *,
        preferred_user: discord.abc.User | None = None,
    ) -> discord.abc.User | None:
        """Resolve um único destinatário canônico para as DMs privadas do dono.

        Prioridade: ID configurado explicitamente -> ``bot.owner_id`` -> owner do
        Team/aplicativo retornado pelo Discord. Nunca transforma a lista ampla de owners em destinatários, evitando
        fan-out deste canal privado para uma equipe inteira.
        """
        try:
            configured_owner_id = int(getattr(config, "TTS_VOICE_FAILURE_DM_USER_ID", 0) or 0)
        except Exception:
            configured_owner_id = 0
        try:
            bot_owner_id = int(getattr(self.bot, "owner_id", 0) or 0)
        except Exception:
            bot_owner_id = 0

        preferred_id = int(getattr(preferred_user, "id", 0) or 0)
        canonical_id = configured_owner_id or bot_owner_id
        canonical_object: discord.abc.User | None = None

        # Se não há ID explícito, reaproveita o alvo já validado neste boot.
        if canonical_id <= 0 and self._voice_failure_dm_target_verified and self._voice_failure_dm_target_id:
            canonical_id = int(self._voice_failure_dm_target_id)

        # Só consulta application_info quando realmente não existe uma fonte local.
        # Para apps pertencentes a Team, o owner da Team é o único usuário escolhido.
        if canonical_id <= 0:
            try:
                app = await self.bot.application_info()
                team = getattr(app, "team", None)
                team_owner = getattr(team, "owner", None) if team is not None else None
                app_owner = getattr(app, "owner", None)
                canonical_object = team_owner or app_owner
                canonical_id = int(getattr(canonical_object, "id", 0) or 0)
            except Exception as e:
                print(f"[tts_voice] não consegui obter application_info para DM do dono: {e}")
                return None

        if canonical_id <= 0:
            return None

        # No `_testdm`, a própria mensagem já traz um User/Member válido. Evita
        # fetch desnecessário e faz o teste continuar funcional mesmo se o cache
        # global de usuários estiver frio.
        if preferred_user is not None and preferred_id == canonical_id:
            self._voice_failure_dm_target_id = canonical_id
            self._voice_failure_dm_target_verified = True
            return preferred_user

        try:
            user = self.bot.get_user(canonical_id)
            if user is None:
                user = await self.bot.fetch_user(canonical_id)
            if user is not None:
                self._voice_failure_dm_target_id = canonical_id
                self._voice_failure_dm_target_verified = True
                return user
        except Exception as e:
            # Se application_info já devolveu o objeto canônico, ele ainda pode
            # enviar DM sem depender de um segundo request de fetch_user.
            if canonical_object is None or int(getattr(canonical_object, "id", 0) or 0) != canonical_id:
                print(f"[tts_voice] não consegui resolver usuário do dono para DM | owner={canonical_id} error={e}")
                return None

        if canonical_object is not None and int(getattr(canonical_object, "id", 0) or 0) == canonical_id:
            self._voice_failure_dm_target_id = canonical_id
            self._voice_failure_dm_target_verified = True
            return canonical_object
        return None

    def _build_owner_dm_test_view(self, message: discord.Message) -> discord.ui.LayoutView:
        guild = getattr(message, "guild", None)
        channel = getattr(message, "channel", None)
        channel_name = _shorten(str(getattr(channel, "name", None) or "mensagem privada"), 120)
        channel_id = int(getattr(channel, "id", 0) or 0)
        executed_at = int(time.time())
        report_queue = getattr(self, "_voice_incident_report_queue", None)
        queue_size = int(report_queue.qsize()) if isinstance(report_queue, asyncio.Queue) else 0
        queue_max = int(getattr(report_queue, "maxsize", 0) or _VOICE_INCIDENT_REPORT_QUEUE_MAXSIZE)
        report_worker = getattr(self, "_voice_incident_report_worker_task", None)
        worker_ok = isinstance(report_worker, asyncio.Task) and not report_worker.done()
        dropped_reports = max(0, int(getattr(self, "_voice_incident_dropped_reports", 0) or 0))

        if guild is None:
            origin = (
                "**Contexto**  mensagem privada com o bot\n"
                f"**Canal**  {channel_name} · `{channel_id}`\n"
                f"**Executado**  <t:{executed_at}:F> · <t:{executed_at}:R>"
            )
        else:
            guild_name = _shorten(str(getattr(guild, "name", None) or "servidor desconhecido"), 120)
            guild_id = int(getattr(guild, "id", 0) or 0)
            origin = (
                f"**Servidor**  {guild_name} · `{guild_id}`\n"
                f"**Canal**  {channel_name} · `{channel_id}`\n"
                f"**Executado**  <t:{executed_at}:F> · <t:{executed_at}:R>"
            )

        view = discord.ui.LayoutView(timeout=None)
        view.add_item(
            discord.ui.Container(
                discord.ui.TextDisplay(
                    "# ✅ Teste de notificações\n"
                    "`DIAGNÓSTICO` `OWNER DM`\n"
                    "A entrega privada para o dono do bot está funcionando em Components V2."
                ),
                discord.ui.Separator(),
                discord.ui.TextDisplay(
                    "## Entrega\n"
                    "**Destino**  dono configurado do bot\n"
                    "**Formato**  Discord Components V2\n"
                    "**Interação**  nenhuma ação necessária"
                ),
                discord.ui.Separator(),
                discord.ui.TextDisplay(
                    "## Pipeline de incidentes\n"
                    f"**Worker**  {'ativo' if worker_ok else 'inativo'}\n"
                    f"**Fila**  `{queue_size}/{queue_max}`\n"
                    f"**Telemetria descartada por proteção de carga**  `{dropped_reports}`\n"
                    "-# Este teste não abre, fecha ou altera incidentes reais"
                ),
                discord.ui.Separator(),
                discord.ui.TextDisplay(f"## Origem\n{origin}"),
                accent_color=discord.Color.green(),
            )
        )
        return view

    def _build_owner_dm_test_failure_view(self) -> discord.ui.LayoutView:
        view = discord.ui.LayoutView(timeout=None)
        view.add_item(
            discord.ui.Container(
                discord.ui.TextDisplay(
                    "# ⚠️ Teste de DM falhou\n"
                    "Você foi reconhecido como o dono do bot, mas o Discord recusou ou não concluiu o envio da DM.\n"
                    "-# O erro técnico completo ficou somente nos logs do bot"
                ),
                accent_color=discord.Color.orange(),
            )
        )
        return view

    async def _prefix_test_owner_dm(self, message: discord.Message) -> None:
        """Envia a DM de diagnóstico e permanece invisível para qualquer outro usuário."""
        author = getattr(message, "author", None)
        author_id = int(getattr(author, "id", 0) or 0)
        if author_id <= 0:
            return

        # Rejeição barata antes de qualquer request: quando existe um dono
        # explicitamente configurado, usuários comuns nem chegam ao resolver.
        try:
            configured_owner_id = int(getattr(config, "TTS_VOICE_FAILURE_DM_USER_ID", 0) or 0)
        except Exception:
            configured_owner_id = 0
        if configured_owner_id > 0 and author_id != configured_owner_id:
            return

        target = await self._resolve_voice_failure_dm_target(preferred_user=author)
        if target is None or int(getattr(target, "id", 0) or 0) != author_id:
            return

        try:
            await target.send(
                view=self._build_owner_dm_test_view(message),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            print(f"[tts_voice] DM de teste entregue ao dono | owner={author_id}")
        except Exception as e:
            print(
                f"[tts_voice] falha ao enviar DM de teste ao dono | "
                f"owner={author_id} error={type(e).__name__}: {e}"
            )
            # O único feedback fora da DM ocorre quando o próprio dono executou
            # o teste e a DM falhou. É temporário e também usa Components V2.
            if getattr(message, "guild", None) is not None:
                with contextlib.suppress(Exception):
                    await message.reply(
                        view=self._build_owner_dm_test_failure_view(),
                        mention_author=False,
                        allowed_mentions=discord.AllowedMentions.none(),
                        delete_after=15,
                    )

    @commands.command(name="testdm", hidden=True)
    async def test_owner_dm_command(self, ctx: commands.Context, *, extra: str = "") -> None:
        """Comando prefixado privado para validar a entrega de DM ao dono do bot."""
        # Aceita o comando somente sem argumentos; entradas parecidas são
        # consumidas silenciosamente e nunca viram texto para o TTS.
        if str(extra or "").strip():
            return
        await self._prefix_test_owner_dm(ctx.message)

    def _voice_incident_human_duration(self, seconds: float) -> str:
        total = max(0, int(round(seconds)))
        if total < 60:
            return f"{total} s"
        minutes, secs = divmod(total, 60)
        if minutes < 60:
            return f"{minutes} min" if secs == 0 else f"{minutes} min {secs} s"
        hours, minutes = divmod(minutes, 60)
        return f"{hours} h" if minutes == 0 else f"{hours} h {minutes} min"

    def _voice_incident_impact_score(self, incident: dict[str, object]) -> int:
        """Score local e determinístico; serve para ordenar urgência, não para I/O."""
        policy = dict(incident.get("policy") or {})
        affected = incident.get("affected_guild_ids")
        affected_count = len(affected) if isinstance(affected, set) else 1
        cycle_events = max(0, int(incident.get("cycle_event_count") or 0))
        recurrences = max(0, int(incident.get("recurrences") or 0))
        started = float(incident.get("cycle_started_mono") or time.monotonic())
        duration = max(0.0, time.monotonic() - started)

        score = min(8, cycle_events)
        score += min(9, max(0, affected_count - 1) * 3)
        score += min(6, recurrences * 2)
        if bool(incident.get("user_impact_seen")):
            score += 5
        elif bool(incident.get("operator_impact_seen")):
            score += 2
        elif str(incident.get("last_impact") or "") == "background":
            score = max(0, score - 2)
        if str(policy.get("severity") or "high") == "critical":
            score += 5
        if duration >= 15 * 60:
            score += 5
        elif duration >= 5 * 60:
            score += 3
        return max(0, min(30, int(score)))

    def _voice_incident_effective_severity(self, incident: dict[str, object]) -> str:
        policy = dict(incident.get("policy") or {})
        if str(policy.get("severity") or "high") == "critical":
            return "critical"
        affected = incident.get("affected_guild_ids")
        affected_count = len(affected) if isinstance(affected, set) else 1
        duration = max(0.0, time.monotonic() - float(incident.get("cycle_started_mono") or time.monotonic()))
        cycle_events = max(0, int(incident.get("cycle_event_count") or 0))
        if self._voice_incident_impact_score(incident) >= 20 or affected_count >= 5 or (duration >= 15 * 60 and cycle_events >= 10):
            return "critical"
        return "high"

    def _voice_incident_recommendation(self, incident: dict[str, object]) -> str:
        category = str(incident.get("category") or "unexpected")
        recommendations = {
            "bot_member_unavailable": "Sem ação imediata. O bot continua observando cache e estado de voz; só mantenho este incidente aberto enquanto houver recorrência real.",
            "permission_precheck": "Sem ação imediata. O bot continua tentando ler o estado do canal; só escalo quando a leitura falha de forma persistente ou em vários servidores.",
            "permissions": "Revise Ver canal, Conectar e Falar no servidor afetado. O alerta fecha sozinho quando uma conexão saudável for confirmada.",
            "audio_runtime": "Verifique Opus/lib de áudio no runtime. Esta categoria é crítica porque pode impedir o TTS local em qualquer servidor.",
            "voice_timeout": "O bot continua tentando se recuperar. Se o alcance crescer entre servidores, trate como possível instabilidade do Discord Voice ou da rede da VPS.",
            "discord_voice_not_found": "Confirme se o canal ainda existe e se o estado lembrado da call continua válido. Alvos transitórios ausentes não geram este alerta.",
            "discord_voice_http": "O bot continua tentando se recuperar. Crescimento entre servidores indica provável problema externo ou de conectividade.",
            "voice_state": "O controlador de voz continua limpando estados órfãos e tentando reconectar sem ativar o loop paralelo do discord.py.",
            "unexpected": "Consulte `tts_voice` e o traceback correspondente. Repetição de erro inesperado pode indicar regressão de código.",
        }
        recommendation = recommendations.get(category, recommendations["unexpected"])
        if bool(incident.get("user_impact_seen")):
            return recommendation + " Há impacto funcional confirmado em pelo menos uma tentativa real de TTS."
        if str(incident.get("last_impact") or "") == "background":
            return recommendation + " Até agora o sinal veio apenas da recuperação em background; não há impacto funcional confirmado."
        return recommendation

    def _build_owner_voice_incident_view(self, incident: dict[str, object]) -> discord.ui.LayoutView:
        status = str(incident.get("status") or "active")
        policy = dict(incident.get("policy") or {})
        label = str(policy.get("label") or "Falha persistente de voz")
        scope = str(incident.get("scope") or "guild")
        severity = self._voice_incident_effective_severity(incident)
        event_count = max(1, int(incident.get("event_count") or 1))
        cycle_events = max(1, int(incident.get("cycle_event_count") or 1))
        recurrences = max(0, int(incident.get("recurrences") or 0))
        incident_id = str(incident.get("incident_id") or "VOICE")
        opened_epoch = max(1, int(float(incident.get("cycle_started_epoch") or time.time())))
        last_epoch = max(1, int(float(incident.get("last_failure_epoch") or time.time())))

        affected = incident.get("affected_guild_ids")
        affected_ids = sorted(affected) if isinstance(affected, set) else []
        recovered = incident.get("recovered_guild_ids")
        recovered_ids = recovered if isinstance(recovered, set) else set()
        counts = incident.get("guild_event_counts")
        guild_counts = counts if isinstance(counts, dict) else {}

        if status == "merged":
            heading = "# ↗️ Incidente consolidado"
            accent = discord.Color.dark_grey()
            merged_into = str(incident.get("merged_into") or "incidente global")
            summary = (
                f"`{incident_id}` foi absorvido por **{merged_into}** porque a mesma causa passou a aparecer em vários servidores.\n"
                "Nenhuma nova DM foi criada para a consolidação."
            )
            view = discord.ui.LayoutView(timeout=None)
            view.add_item(
                discord.ui.Container(
                    discord.ui.TextDisplay(heading),
                    discord.ui.Separator(),
                    discord.ui.TextDisplay(summary),
                    accent_color=accent,
                )
            )
            return view

        if status == "recovered":
            heading = "# ✅ Voz recuperada"
            accent = discord.Color.green()
            badge = "`RECUPERADO`"
        elif status == "reopened":
            heading = "# 🔁 Incidente de voz reaberto"
            accent = discord.Color.red() if severity == "critical" else discord.Color.orange()
            badge = "`CRÍTICO` `REABERTO`" if severity == "critical" else "`ALTO` `REABERTO`"
        elif severity == "critical":
            heading = "# 🚨 Incidente crítico de voz"
            accent = discord.Color.red()
            badge = "`CRÍTICO` `ATIVO`"
        else:
            heading = "# ⚠️ Voz degradada"
            accent = discord.Color.orange()
            badge = "`ALTO` `ATIVO`"

        header = f"{heading}\n{badge}\n**{label}**\n-# {incident_id}"

        peak = max(1, int(incident.get("peak_guilds") or len(affected_ids) or 1))
        if status == "recovered":
            closed_mono = float(incident.get("closed_mono") or time.monotonic())
            cycle_started = float(incident.get("cycle_started_mono") or closed_mono)
            duration = self._voice_incident_human_duration(max(0.0, closed_mono - cycle_started))
            impact = (
                f"**Duração**  {duration}\n"
                f"**Ocorrências agrupadas**  `{cycle_events}` neste ciclo · `{event_count}` no histórico da mensagem\n"
                f"**Pico de alcance**  `{peak}` servidor{'es' if peak != 1 else ''}\n"
                f"**Recorrências**  `{recurrences}`"
            )
        else:
            impact = (
                f"**Ocorrências**  `{cycle_events}` neste ciclo · `{event_count}` no histórico da mensagem\n"
                f"**Alcance atual**  `{max(1, len(affected_ids))}` servidor{'es' if len(affected_ids) != 1 else ''}\n"
                f"**Aberto**  <t:{opened_epoch}:R>\n"
                f"**Última falha**  <t:{last_epoch}:R>"
            )
            if recurrences:
                impact += f"\n**Recorrências**  `{recurrences}`"

        scope_lines: list[str] = []
        if scope == "global":
            ranked_ids = sorted(affected_ids, key=lambda gid: (-int(guild_counts.get(gid, 0) or 0), gid))
            for gid in ranked_ids[:5]:
                guild_obj = self.bot.get_guild(int(gid))
                guild_name = str(getattr(guild_obj, "name", None) or f"Servidor {gid}")
                scope_lines.append(f"• **{_shorten(guild_name, 80)}** · `{int(guild_counts.get(gid, 0) or 0)}` falhas · `{gid}`")
            if len(ranked_ids) > 5:
                scope_lines.append(f"-# +{len(ranked_ids) - 5} servidores neste incidente")
            if recovered_ids and status != "recovered":
                scope_lines.append(f"-# Recuperação confirmada em {len(recovered_ids)}/{max(1, len(affected_ids))} servidores afetados")
        else:
            guild_name = str(incident.get("last_guild_name") or "servidor desconhecido")
            guild_id = int(incident.get("last_guild_id") or (affected_ids[0] if affected_ids else 0))
            channel_name = str(incident.get("last_channel_name") or "canal desconhecido")
            scope_lines = [
                f"**Servidor**  {_shorten(guild_name, 100)} · `{guild_id}`",
                f"**Canal**  {_shorten(channel_name, 180)}",
            ]
        scope_text = "\n".join(scope_lines) or "Escopo indisponível"

        reason = _shorten(str(incident.get("last_reason") or label), 950)
        context = _shorten(str(incident.get("last_context") or "entrada na call"), 450)
        stage = _shorten(str(incident.get("last_stage") or "conexão de voz"), 160)
        source = _shorten(str(incident.get("last_source") or "subsistema de voz"), 160)
        if bool(incident.get("user_impact_seen")):
            impact_text = "Confirmado: ao menos uma tentativa real de TTS não conseguiu chegar à reprodução na call"
        elif bool(incident.get("operator_impact_seen")):
            impact_text = "Confirmado em ação manual de entrada na call; ainda sem falha de reprodução TTS confirmada"
        else:
            impact_text = _shorten(str(incident.get("last_impact_text") or "Impacto funcional ainda não determinado"), 320)
        impact_score = self._voice_incident_impact_score(incident)
        priority = "crítica" if severity == "critical" else "alta"
        quick_read = (
            f"**Etapa**  {stage}\n"
            f"**Origem do sinal**  {source}\n"
            f"**Impacto funcional**  {impact_text}\n"
            f"**Prioridade calculada**  {priority} · score `{impact_score}/30`"
        )
        opened_after_boot = incident.get("opened_after_boot_seconds")
        if isinstance(opened_after_boot, (int, float)):
            quick_read += f"\n**Contexto de inicialização**  padrão começou ~{max(0, int(opened_after_boot))} s após carregar o TTS"
        dropped_reports = max(0, int(getattr(self, "_voice_incident_dropped_reports", 0) or 0))
        if dropped_reports:
            quick_read += (
                f"\n**Proteção de carga**  `{dropped_reports}` evento(s) de telemetria excedente(s) "
                "foram descartados desde o boot; síntese e voz não foram bloqueadas"
            )

        diagnosis = f"{quick_read}\n\n**Sinal detectado**\n{reason}\n\n**Contexto técnico**\n{context}"

        technical = str(incident.get("last_exception") or "").strip()
        if technical and technical != "sem exceção técnica; falhou em pré-checagem ou retornou None":
            safe_technical = _shorten(technical.replace("```", "~~~"), 800)
            diagnosis += f"\n\n**Erro técnico**\n```py\n{safe_technical}\n```"

        permissions = str(incident.get("last_permissions") or "").strip()
        if permissions:
            diagnosis += f"\n**Permissões relevantes**\n{permissions}"

        if status == "recovered":
            recovery_guild = str(incident.get("recovery_guild_name") or incident.get("last_guild_name") or "servidor")
            recovery_channel = str(incident.get("recovery_channel_name") or incident.get("last_channel_name") or "canal")
            recovery_context = str(incident.get("recovery_context") or "conexão saudável confirmada")
            action = (
                f"**Normalização confirmada**\n{_shorten(recovery_guild, 100)} · {_shorten(recovery_channel, 180)}\n"
                f"-# {_shorten(recovery_context, 350)}\n\n"
                "Se a mesma causa voltar dentro de 10 minutos e atingir o limiar novamente, esta própria mensagem será reaberta."
            )
        else:
            action = (
                "**Recuperação automática**\nContinua ativa enquanto houver um alvo de voz válido\n\n"
                f"**Leitura recomendada**\n{self._voice_incident_recommendation(incident)}"
            )

        view = discord.ui.LayoutView(timeout=None)
        view.add_item(
            discord.ui.Container(
                discord.ui.TextDisplay(header),
                discord.ui.Separator(),
                discord.ui.TextDisplay(f"## Impacto\n{impact}"),
                discord.ui.Separator(),
                discord.ui.TextDisplay(f"## Escopo\n{scope_text}"),
                discord.ui.Separator(),
                discord.ui.TextDisplay(f"## Diagnóstico\n{diagnosis}"),
                discord.ui.Separator(),
                discord.ui.TextDisplay(f"## Estado\n{action}"),
                accent_color=accent,
            )
        )
        return view

    async def _sync_owner_voice_incident_message(self, incident: dict[str, object], *, force: bool = False) -> None:
        io_lock = incident.get("_io_lock")
        if not isinstance(io_lock, asyncio.Lock):
            io_lock = asyncio.Lock()
            incident["_io_lock"] = io_lock

        async with io_lock:
            now = time.monotonic()
            last_edit = float(incident.get("last_edit_mono") or 0.0)
            last_attempt = float(incident.get("last_sync_attempt_mono") or 0.0)
            last_activity = max(last_edit, last_attempt)
            if not force and last_activity > 0.0 and now - last_activity < _VOICE_INCIDENT_EDIT_MIN_INTERVAL_SECONDS:
                self._schedule_owner_voice_incident_refresh(incident)
                return

            # Também limita tentativas que falharam antes de produzir/editarem
            # uma mensagem, evitando martelar a API do Discord se a DM estiver
            # bloqueada ou o owner estiver temporariamente irresolvível.
            incident["last_sync_attempt_mono"] = now
            target = await self._resolve_voice_failure_dm_target()
            if target is None:
                print(f"[tts_voice] incidente sem DM: dono do bot não encontrado | id={incident.get('incident_id')}")
                return

            view = self._build_owner_voice_incident_view(incident)
            message = incident.get("message")
            if message is not None:
                try:
                    await message.edit(view=view)
                    incident["last_edit_mono"] = time.monotonic()
                    return
                except discord.NotFound:
                    incident["message"] = None
                except Exception as e:
                    print(f"[tts_voice] falha ao atualizar DM de incidente | id={incident.get('incident_id')} error={e}")
                    return

            try:
                sent = await target.send(view=view, allowed_mentions=discord.AllowedMentions.none())
                incident["message"] = sent
                incident["last_edit_mono"] = time.monotonic()
                print(
                    f"[tts_voice] DM de incidente criada para o dono | id={incident.get('incident_id')} "
                    f"scope={incident.get('scope')} category={incident.get('category')}"
                )
            except Exception as e:
                print(
                    f"[tts_voice] não consegui enviar DM de incidente de voz | id={incident.get('incident_id')} "
                    f"owner={getattr(target, 'id', None)} error={e}"
                )

    def _schedule_owner_voice_incident_refresh(self, incident: dict[str, object], *, force: bool = False) -> None:
        current_task = incident.get("_refresh_task")
        if isinstance(current_task, asyncio.Task) and not current_task.done():
            if force:
                current_task.cancel()
            else:
                return

        last_edit = float(incident.get("last_edit_mono") or 0.0)
        last_attempt = float(incident.get("last_sync_attempt_mono") or 0.0)
        last_activity = max(last_edit, last_attempt)
        delay = 0.0 if force or last_activity <= 0.0 else max(
            0.0,
            _VOICE_INCIDENT_EDIT_MIN_INTERVAL_SECONDS - (time.monotonic() - last_activity),
        )

        async def _runner() -> None:
            try:
                if delay > 0.0:
                    await asyncio.sleep(delay)
                await self._sync_owner_voice_incident_message(incident, force=True)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"[tts_voice] falha inesperada ao sincronizar incidente | id={incident.get('incident_id')} error={e}")
            finally:
                if incident.get("_refresh_task") is asyncio.current_task():
                    incident["_refresh_task"] = None

        incident["_refresh_task"] = asyncio.create_task(_runner())

    def _ensure_voice_incident_report_worker(self) -> None:
        if bool(getattr(self, "_voice_incident_shutdown", False)):
            return
        task = getattr(self, "_voice_incident_report_worker_task", None)
        if isinstance(task, asyncio.Task) and not task.done():
            return

        async def _worker() -> None:
            queue = self._voice_incident_report_queue
            processed_since_yield = 0
            while True:
                event = await queue.get()
                try:
                    await self._maybe_notify_owner_voice_incident(
                        event["guild"],
                        event["voice_channel"],
                        reason=str(event.get("reason") or "falha de voz não classificada"),
                        exc=event.get("exc"),
                        context=str(event.get("context") or "entrada na call"),
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as report_error:
                    guild_id = int(getattr(event.get("guild"), "id", 0) or 0)
                    print(
                        f"[tts_voice] falha isolada no pipeline de incidente; conexão não foi afetada | "
                        f"guild={guild_id} error={type(report_error).__name__}: {report_error}"
                    )
                finally:
                    queue.task_done()
                processed_since_yield += 1
                if processed_since_yield >= _VOICE_INCIDENT_WORKER_YIELD_EVERY:
                    processed_since_yield = 0
                    # Mesmo a classificação sendo barata, uma tempestade não
                    # ganha um tick inteiro do event loop sobre reprodução/voz.
                    await asyncio.sleep(0)

        self._voice_incident_report_worker_task = asyncio.create_task(
            _worker(),
            name="tts-voice-incident-worker",
        )

    def _schedule_voice_failure_report(
        self,
        guild: discord.Guild,
        voice_channel,
        *,
        reason: str,
        exc: BaseException | None = None,
        context: str = "entrada na call",
    ) -> None:
        """Enfileira telemetria em O(1), sem await e sem criar task por falha."""
        if bool(getattr(self, "_voice_incident_shutdown", False)):
            return
        try:
            self._ensure_voice_incident_report_worker()
            self._voice_incident_report_queue.put_nowait(
                {
                    "guild": guild,
                    "voice_channel": voice_channel,
                    "reason": str(reason or "falha de voz não classificada"),
                    "exc": exc,
                    "context": str(context or "entrada na call"),
                }
            )
        except asyncio.QueueFull:
            # Sob tempestade, preservar o TTS é mais importante que preservar
            # cada amostra de telemetria. Os eventos já enfileirados bastam para
            # disparar os limiares e o contador aparece na DM para transparência.
            self._voice_incident_dropped_reports = max(0, int(self._voice_incident_dropped_reports)) + 1
            now = time.monotonic()
            if now - float(self._voice_incident_last_drop_log_mono or 0.0) >= 30.0:
                self._voice_incident_last_drop_log_mono = now
                print(
                    f"[tts_voice] fila de incidentes cheia; telemetria excedente descartada sem afetar conexão | "
                    f"dropped={self._voice_incident_dropped_reports}"
                )
        except Exception as report_error:
            # O observador nunca pode transformar uma falha de telemetria em
            # falha de TTS/voz.
            print(
                f"[tts_voice] falha isolada ao enfileirar incidente; conexão não foi afetada | "
                f"error={type(report_error).__name__}: {report_error}"
            )

    async def _maybe_notify_owner_voice_incident(
        self,
        guild: discord.Guild,
        voice_channel,
        *,
        reason: str,
        exc: BaseException | None = None,
        context: str = "entrada na call",
    ) -> None:
        guild_id = int(getattr(guild, "id", 0) or 0)
        if guild_id <= 0:
            return

        decision = self._reserve_voice_failure_alert(guild_id, reason=reason, exc=exc, context=context)
        if decision is None:
            return
        incident = decision.get("state")
        if not isinstance(incident, dict):
            return

        self._update_voice_incident_context(
            incident,
            guild,
            voice_channel,
            reason=reason,
            exc=exc,
            context=context,
        )
        action = str(decision.get("action") or "update")
        if action in {"open", "reopen", "promote"}:
            # Nem a primeira DM espera I/O aqui: o worker de classificação volta
            # imediatamente à fila e a sincronização fica deduplicada por incidente.
            self._schedule_owner_voice_incident_refresh(incident, force=True)
        else:
            # Falhas adicionais só atualizam a mesma DM, com debounce para não
            # consumir rate-limit nem criar carga perceptível no bot.
            self._schedule_owner_voice_incident_refresh(incident)

    def _voice_connection_matches_target(self, guild: discord.Guild, voice_channel) -> bool:
        vc = self._get_voice_client_for_guild(guild)
        healthy_channel = self._voice_client_channel(vc) if vc is not None else None
        if vc is None or not self._voice_client_is_connected(vc) or healthy_channel is None:
            return False
        expected_channel_id = int(getattr(voice_channel, "id", 0) or 0)
        healthy_channel_id = int(getattr(healthy_channel, "id", 0) or 0)
        return expected_channel_id <= 0 or healthy_channel_id == expected_channel_id

    def _voice_incident_has_failure_since(self, guild_id: int, since_mono: float) -> bool:
        gid = int(guild_id)
        for incident in self._voice_incidents.values():
            if not isinstance(incident, dict) or str(incident.get("status") or "") not in {"active", "reopened"}:
                continue
            scope = str(incident.get("scope") or "guild")
            if scope == "guild":
                key = incident.get("key")
                relevant = isinstance(key, tuple) and len(key) >= 2 and int(key[1] or 0) == gid
            else:
                affected = incident.get("affected_guild_ids")
                relevant = isinstance(affected, set) and gid in affected
            if relevant and float(incident.get("last_failure_mono") or 0.0) > float(since_mono):
                return True
        return False

    def _schedule_voice_incident_recovery(self, guild: discord.Guild, voice_channel, *, context: str) -> None:
        guild_id = int(getattr(guild, "id", 0) or 0)
        if guild_id <= 0:
            return

        relevant = False
        for incident in self._voice_incidents.values():
            if not isinstance(incident, dict) or str(incident.get("status") or "") not in {"active", "reopened"}:
                continue
            if str(incident.get("scope") or "") == "guild":
                key = incident.get("key")
                if isinstance(key, tuple) and len(key) >= 2 and int(key[1] or 0) == guild_id:
                    relevant = True
                    break
            else:
                affected = incident.get("affected_guild_ids")
                if isinstance(affected, set) and guild_id in affected:
                    relevant = True
                    break
        if not relevant:
            return

        existing = self._voice_incident_recovery_tasks.get(guild_id)
        if existing is not None and not existing.done():
            return

        async def _runner() -> None:
            try:
                # Histerese: duas observações locais saudáveis separadas evitam
                # fechar/reabrir a DM quando a sessão só estabilizou por instantes.
                # Não há request extra e nada aqui está no caminho do playback.
                await asyncio.sleep(0.8)
                if not self._voice_connection_matches_target(guild, voice_channel):
                    return
                stable_since = time.monotonic()
                await asyncio.sleep(_VOICE_INCIDENT_RECOVERY_STABILITY_SECONDS)
                if self._voice_incident_has_failure_since(guild_id, stable_since):
                    return
                await self._mark_voice_incidents_recovered(guild, voice_channel, context=context)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"[tts_voice] falha ao confirmar recuperação de incidente | guild={guild_id} error={e}")
            finally:
                if self._voice_incident_recovery_tasks.get(guild_id) is asyncio.current_task():
                    self._voice_incident_recovery_tasks.pop(guild_id, None)

        self._voice_incident_recovery_tasks[guild_id] = asyncio.create_task(_runner())

    async def _mark_voice_incidents_recovered(self, guild: discord.Guild, voice_channel, *, context: str) -> None:
        guild_id = int(getattr(guild, "id", 0) or 0)
        if guild_id <= 0:
            return

        if not self._voice_connection_matches_target(guild, voice_channel):
            return
        vc = self._get_voice_client_for_guild(guild)
        healthy_channel = self._voice_client_channel(vc) if vc is not None else None
        if healthy_channel is None:
            return

        now = time.monotonic()
        now_epoch = time.time()
        changed: list[dict[str, object]] = []
        recovered_states: list[dict[str, object]] = []

        for incident in list(self._voice_incidents.values()):
            if not isinstance(incident, dict) or str(incident.get("status") or "") not in {"active", "reopened"}:
                continue
            category = str(incident.get("category") or "")
            scope = str(incident.get("scope") or "guild")
            affected = incident.get("affected_guild_ids")
            if not isinstance(affected, set):
                affected = set()
                incident["affected_guild_ids"] = affected

            if scope == "guild":
                key = incident.get("key")
                if not isinstance(key, tuple) or len(key) < 2 or int(key[1] or 0) != guild_id:
                    continue
                should_close = True
            else:
                if guild_id not in affected:
                    continue
                recovered = incident.get("recovered_guild_ids")
                if not isinstance(recovered, set):
                    recovered = set()
                    incident["recovered_guild_ids"] = recovered
                recovered.add(guild_id)
                should_close = bool(affected) and recovered.issuperset(affected)

            # Um sucesso real zera o ruído antigo daquela guild para que uma única
            # falha após recuperação não reabra o incidente por contagem herdada.
            self._voice_failure_events_by_guild.pop((guild_id, category), None)
            global_values = self._voice_failure_events_global.get(category, [])
            kept = [(stamp, gid) for stamp, gid in global_values if gid != guild_id]
            if kept:
                self._voice_failure_events_global[category] = kept
            else:
                self._voice_failure_events_global.pop(category, None)

            if should_close:
                incident["status"] = "recovered"
                incident["closed_mono"] = now
                incident["closed_epoch"] = now_epoch
                incident["recovery_context"] = _shorten(str(context or "conexão saudável confirmada"), 350)
                incident["recovery_guild_name"] = str(getattr(guild, "name", None) or "servidor")
                incident["recovery_channel_name"] = self._voice_channel_name(healthy_channel)
                recovered_states.append(incident)
            changed.append(incident)

        # Um incidente global encerrado não precisa carregar contagens antigas de
        # outras guilds; a próxima reincidência começa com uma janela limpa.
        for incident in recovered_states:
            if str(incident.get("scope") or "") == "global":
                category = str(incident.get("category") or "")
                self._voice_failure_events_global.pop(category, None)
                affected = incident.get("affected_guild_ids")
                if isinstance(affected, set):
                    for gid in affected:
                        self._voice_failure_events_by_guild.pop((int(gid), category), None)

        for incident in changed:
            self._schedule_owner_voice_incident_refresh(incident, force=str(incident.get("status")) == "recovered")

    def _capture_voice_session(self, guild_id: int, channel_id: int | None = None) -> tuple[int, str | None] | None:
        """Fixar a sessão da decisão antes de qualquer espera, inclusive cancelamento."""
        if guild_id in self._chatbot_temporary_voice_channels:
            return None
        binding = self._voice_bindings.get(guild_id)
        if binding is not None:
            return binding.session if not channel_id or binding.session[0] == channel_id else None
        # Uma recarga pode ter trazido o UUID de outra instância. Sem vínculo
        # local só podemos encerrar o canal físico legado, ainda sem UUID.
        if not channel_id:
            return None
        db = self._get_db()
        cached = db.get_tts_voice_session(guild_id) if db is not None else None
        legacy = (int(channel_id), None)
        return legacy if cached is None or cached == legacy else None

    def _matches_voice_binding(self, guild, vc, expected_session) -> bool:
        """O Discord pode trocar o cliente ou a sessão antes de executar o listener."""
        if guild.id in self._chatbot_temporary_voice_channels:
            return False
        binding = self._voice_bindings.get(guild.id)
        if binding is None or binding.session != expected_session:
            return False
        state = getattr(getattr(guild, "me", None), "voice", None)
        if vc is None:
            # Não basta o canal. O gateway precisa confirmar a mesma sessão.
            if not binding.gateway_id or getattr(state, "session_id", None) != binding.gateway_id:
                return False
        elif binding.client is not None and binding.client is not vc:
            return False
        for source in (vc, state):
            channel = getattr(source, "channel", None)
            if channel is not None and channel.id != expected_session[0]:
                return False
            gateway_id = getattr(source, "session_id", None)
            if binding.gateway_id and gateway_id and gateway_id != binding.gateway_id:
                return False
        return True

    def _forget_voice_exit(self, guild_id: int) -> None:
        pending = self._pending_voice_exits.pop(guild_id, None)
        if pending:
            pending.expiry.cancel()

    def _release_voice_binding(self, guild_id: int, expected_session, *, uncertain: bool = False) -> None:
        """Retirar só a conexão encerrada, sem manter o cliente durante reentregas."""
        binding = self._voice_bindings.get(guild_id)
        if binding and binding.session == expected_session:
            self._voice_bindings.pop(guild_id)
            if uncertain:
                expiry = asyncio.get_running_loop().call_later(
                    _VOICE_LEAVE_RETRY_SECONDS, self._forget_voice_exit, guild_id,
                )
                self._pending_voice_exits[guild_id] = _PendingVoiceExit(binding.session, binding.gateway_id, expiry)
                while len(self._pending_voice_exits) > _VOICE_EXIT_RETRY_LIMIT:
                    _, expired = self._pending_voice_exits.popitem(last=False)
                    expired.expiry.cancel()
        pending = self._pending_voice_exits.get(guild_id)
        if not uncertain and pending and pending.session == expected_session:
            self._forget_voice_exit(guild_id)
        if not uncertain and self._voice_restore_origins.get(guild_id) == expected_session:
            self._voice_restore_origins.pop(guild_id, None)

    def _reserve_voice_binding(
        self, guild_id, channel_id, client, gateway_id, *, original=None, only_if_absent=False,
    ) -> _VoiceBinding:
        """Reservar uma única identidade para connect() e o evento de voz."""
        binding = _VoiceBinding(
            (channel_id, uuid.uuid4().hex), client, gateway_id, retry=True,
            original=original, only_if_absent=only_if_absent,
        )
        self._forget_voice_exit(guild_id)
        self._voice_restore_origins.pop(guild_id, None)
        self._voice_bindings[guild_id] = binding
        return binding

    async def _set_remembered_voice_channel(
        self, guild_id: int, channel_id: int, vc=None, *, voice_state=None, expected_session=None,
        only_if_absent: bool = False,
    ) -> None:
        temporary = getattr(self, "_chatbot_temporary_voice_channels", {})
        if int(guild_id) in temporary:
            if channel_id is None or int(channel_id) == temporary[int(guild_id)]:
                return
            temporary.pop(int(guild_id), None)
        db = self._get_db()
        if not channel_id or db is None or not hasattr(db, "set_tts_voice_channel_id"):
            return
        # O gateway e connect() confirmam a mesma conexão, em qualquer ordem.
        # A identidade do Discord serve apenas para comparar eventos locais.
        gateway_id = getattr(voice_state, "session_id", None) or getattr(vc, "session_id", None)
        guild = getattr(vc, "guild", None)
        if guild is not None and self._get_voice_client_for_guild(guild) is not vc:
            return
        if not _voice_identity_matches(vc, channel_id, gateway_id):
            return
        revoked = self._revoked_voice_restores.get(guild_id)
        if revoked and revoked.matches(channel_id, vc, gateway_id):
            return
        binding = self._voice_bindings.get(guild_id)
        # Uma presença atrasada pode chegar antes do ID do cliente novo.
        # Esperar o próprio cliente confirmar o ID evita trocar seu UUID
        # quando o gateway entregar a presença correta.
        if (binding and binding.session[0] == channel_id and vc is not None
                and binding.client is vc and gateway_id and gateway_id != binding.gateway_id
                and not getattr(vc, "session_id", None)):
            return
        # Entre a remoção local e o fim da saída, uma presença em X sem
        # cliente não autoriza substituir a gravação de outra instância.
        if (binding and binding.only_if_absent and binding.session[0] == channel_id
                and vc is None and gateway_id != binding.gateway_id):
            return
        if (binding and binding.session[0] == channel_id
                and (vc is None or binding.client is None or binding.client is vc
                     or (voice_state and gateway_id and gateway_id == binding.gateway_id))
                and (not gateway_id or not binding.gateway_id or gateway_id == binding.gateway_id)):
            binding.client = vc or binding.client
            binding.gateway_id = gateway_id or binding.gateway_id
            if not binding.retry:
                return
            # Primeira publicação reservada ou repetição após resposta perdida.
            # Uma escrita já aplicada ou concorrente apenas recarrega.
            kwargs = {"expected_session": binding.original}
        else:
            restoring = self._voice_restore_targets.get(guild_id)
            if self._owns_voice_restore(guild_id, restoring) and restoring[0] == channel_id:
                expected_session = expected_session or restoring
            kwargs = {"expected_session": expected_session} if expected_session is not None else {}
            original = expected_session or db.get_tts_voice_session(guild_id)
            if only_if_absent:
                # Uma confirmação adiada não pode substituir a sessão de outra instância.
                kwargs = {"expected_session": None}
                original = None
            binding = self._reserve_voice_binding(
                guild_id, channel_id, vc, gateway_id, original=original, only_if_absent=only_if_absent,
            )
        binding.retry = False
        try:
            await db.set_tts_voice_channel_id(guild_id, channel_id, session_id=binding.session[1], **kwargs)
            binding.original = None
        except asyncio.CancelledError:
            binding.retry = True
            raise
        except Exception as e:
            binding.retry = True
            print(f"[tts_voice] erro ao salvar canal de voz lembrado da guild {guild_id}: {e}")

    async def _clear_remembered_voice_channel(self, guild_id: int, *, expected_session) -> bool:
        if expected_session is None:
            return True
        # Um cancelamento ou timeout durante a escrita mantém apenas o par
        # original disponível para uma nova entrega do mesmo evento.
        self._release_voice_binding(guild_id, expected_session, uncertain=True)
        db = self._get_db()
        if db is None:
            return False
        try:
            await db.set_tts_voice_channel_id(guild_id, None, expected_session=expected_session)
        except Exception as e:
            print(f"[tts_voice] erro ao remover canal de voz lembrado da guild {guild_id}: {e}")
            return False
        # Uma condição perdida também encerra a operação. A vencedora já mudou.
        self._release_voice_binding(guild_id, expected_session)
        return True

    def _reserve_voice_restore(self, guild_id: int, session: tuple[int, str | None]) -> tuple[int, str | None]:
        # Cada tentativa possui seu próprio par, mesmo ao retomar o mesmo
        # registro. A conclusão de uma tentativa antiga não libera a nova.
        target = (session[0], session[1])
        self._voice_restore_reservations[guild_id] = target
        return target

    def _owns_voice_restore(self, guild_id: int, target) -> bool:
        return target is not None and self._voice_restore_reservations.get(guild_id) is target

    def _finish_voice_restore(self, guild_id: int, target) -> None:
        if self._owns_voice_restore(guild_id, target):
            self._voice_restore_reservations.pop(guild_id)

    async def _voice_restore_is_current(self, guild_id: int, expected_session) -> bool:
        if not self._owns_voice_restore(guild_id, expected_session):
            return False
        db = self._get_db()
        try:
            await db.reload_guild_cache(guild_id)
            return (self._owns_voice_restore(guild_id, expected_session)
                    and db.get_tts_voice_session(guild_id) == expected_session)
        except Exception as e:
            print(f"[tts_voice] erro ao conferir sessão para restauração da guild {guild_id}: {e}")
            return False

    async def _get_remembered_voice_channel_id(self, guild_id: int) -> int:
        db = self._get_db()
        if db is None or not hasattr(db, "get_tts_voice_channel_id"):
            return 0
        try:
            value = db.get_tts_voice_channel_id(guild_id)
            value = await self._maybe_await(value)
            return max(0, int(value or 0))
        except Exception as e:
            print(f"[tts_voice] erro ao ler canal de voz lembrado da guild {guild_id}: {e}")
            return 0

    def _get_bot_voice_state_channel(self, guild: discord.Guild | None):
        if guild is None:
            return None
        me = getattr(guild, "me", None)
        me_voice = getattr(me, "voice", None)
        return getattr(me_voice, "channel", None)

    def _voice_client_owned_by_music(self, vc) -> bool:
        return cliente_voz_pertence_musica(vc)

    def _voice_client_is_connected(self, vc) -> bool:
        if vc is None:
            return False
        music_state = estado_cliente_voz_musical(vc, "connected")
        if music_state is not None:
            return music_state
        checker = getattr(vc, "is_connected", None)
        try:
            return bool(checker() if callable(checker) else getattr(vc, "connected", False))
        except Exception:
            return False

    def _voice_client_channel(self, vc):
        return getattr(vc, "channel", None) if vc is not None else None

    def _voice_client_is_playing(self, vc) -> bool:
        if vc is None:
            return False
        music_state = estado_cliente_voz_musical(vc, "playing")
        if music_state is not None:
            return music_state
        checker = getattr(vc, "is_playing", None)
        try:
            return bool(checker() if callable(checker) else getattr(vc, "playing", False))
        except Exception:
            return False

    def _voice_client_is_paused(self, vc) -> bool:
        if vc is None:
            return False
        music_state = estado_cliente_voz_musical(vc, "paused")
        if music_state is not None:
            return music_state
        checker = getattr(vc, "is_paused", None)
        try:
            return bool(checker() if callable(checker) else getattr(vc, "paused", False))
        except Exception:
            return False

    def _voice_client_is_playing_or_paused(self, vc) -> bool:
        return self._voice_client_is_playing(vc) or self._voice_client_is_paused(vc)

    def _is_voice_client_stale(self, guild: discord.Guild, vc: discord.VoiceClient | None) -> bool:
        actual_channel = self._get_bot_voice_state_channel(guild)
        if vc is None:
            return actual_channel is not None

        try:
            connected = self._voice_client_is_connected(vc)
        except Exception:
            connected = False

        vc_channel = getattr(vc, "channel", None)
        if not connected:
            # Um VoiceClient ainda registrado, mas desconectado, sempre é
            # obsoleto. Mesmo com ambos os canais em None ele pode continuar em
            # bot.voice_clients por alguns instantes e bloquear a conexão nova
            # com "Already connected".
            return True

        if actual_channel is not None and vc_channel is not None:
            return getattr(vc_channel, "id", None) != getattr(actual_channel, "id", None)

        return False

    async def _clear_ghost_voice_state(self, guild: discord.Guild, *, reason: str) -> None:
        actual_channel = self._get_bot_voice_state_channel(guild)
        if actual_channel is None:
            return
        try:
            await guild.change_voice_state(channel=None)
            await asyncio.sleep(0.5)
            print(f"[tts_voice] estado fantasma limpo | guild={guild.id} reason={reason} channel={getattr(actual_channel, 'id', None)}")
        except Exception as e:
            print(f"[tts_voice] falha ao limpar estado fantasma | guild={guild.id} reason={reason} error={e}")

    async def _recover_stale_voice_client(self, guild: discord.Guild, *, reason: str, clear_ghost: bool = True) -> None:
        vc = self._get_voice_client_for_guild(guild)
        stale = self._is_voice_client_stale(guild, vc)
        if not stale:
            return
        if self._voice_client_owned_by_music(vc):
            print(f"[tts_voice] recuperação de voice state ignorada | player de música ativo | guild={guild.id} reason={reason}")
            return
        expected = self._capture_voice_session(guild.id)
        try:
            if vc is not None:
                try:
                    if self._voice_client_is_playing_or_paused(vc):
                        vc.stop()
                except Exception:
                    pass
                try:
                    await vc.disconnect(force=True)
                except Exception:
                    pass
        finally:
            current = self._get_voice_client_for_guild(guild)
            if clear_ghost and (current is None or current is vc) and self._capture_voice_session(guild.id) == expected:
                await self._clear_ghost_voice_state(guild, reason=reason)

    async def _restore_voice_sessions_after_ready(self) -> None:
        if not self._voice_auto_restore_enabled:
            return
        await self.bot.wait_until_ready()
        db = self._get_db()
        if db is None or not hasattr(db, "iter_tts_voice_channel_ids"):
            return

        try:
            remembered = db.iter_tts_voice_channel_ids()
            remembered = await self._maybe_await(remembered)
        except Exception as e:
            print(f"[tts_voice] erro ao listar canais de voz lembrados: {e}")
            return

        # Uma saída explícita precisa poder revogar qualquer guilda já no
        # intervalo de boot, inclusive enquanto outra guilda aguarda o Discord.
        sessions = {}
        for gid, channel_id in dict(remembered or {}).items():
            guild_id = int(gid)
            expected = db.get_tts_voice_session(guild_id)
            if (not expected or expected[0] != channel_id or guild_id in self._voice_bindings
                    or guild_id in self._voice_restore_reservations
                    or guild_id in self._chatbot_temporary_voice_channels
                    or self._is_manual_voice_disconnect_recent(guild_id)):
                continue
            sessions[guild_id] = self._reserve_voice_restore(guild_id, expected)
        if not sessions:
            print("[tts_voice] restore pós-boot sem canais lembrados")
            return

        try:
            await asyncio.sleep(6.0)
            await self._restore_boot_sessions(sessions)
        finally:
            for guild_id, target in sessions.items():
                self._finish_voice_restore(guild_id, target)

    async def _restore_boot_sessions(self, sessions) -> None:
        pending = {gid: target[0] for gid, target in sessions.items()}
        print(f"[tts_voice] restore pós-boot iniciado | guilds={len(pending)}")

        for attempt in range(4):
            if not pending or self.bot.is_closed():
                break

            remaining: dict[int, int] = {}
            for guild_id, channel_id in list(pending.items()):
                guild = self.bot.get_guild(guild_id)
                if guild is None:
                    continue

                expected = sessions[guild_id]
                if not self._owns_voice_restore(guild_id, expected) or self._get_bot_voice_state_channel(guild) is not None:
                    continue
                channel = guild.get_channel(channel_id) or self.bot.get_channel(channel_id)
                if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
                    await self._clear_remembered_voice_channel(guild_id, expected_session=expected)
                    continue

                auto_leave_enabled = True
                try:
                    auto_leave_enabled = bool(await self._get_guild_toggle_value(
                        guild_id,
                        public_key="auto_leave",
                        raw_key="auto_leave_enabled",
                        default=True,
                    ))
                except Exception:
                    auto_leave_enabled = True

                if not self._owns_voice_restore(guild_id, expected):
                    continue
                humans_present = any(not getattr(member, "bot", False) for member in getattr(channel, "members", []))
                if auto_leave_enabled and not humans_present:
                    remaining[guild_id] = channel_id
                    continue

                current_vc = self._get_voice_client_for_guild(guild)
                if current_vc is not None and not self._is_voice_client_stale(guild, current_vc):
                    current_channel = getattr(current_vc, "channel", None)
                    if getattr(current_channel, "id", None) == channel_id:
                        self._remember_expected_voice_channel(guild_id, channel_id)
                    continue

                try:
                    if not await self._voice_restore_is_current(guild_id, expected):
                        continue
                    # O gateway pode ver outra conexão antes de o listener
                    # registrar o cliente. A restauração não pode removê-la.
                    if self._get_bot_voice_state_channel(guild) is not None:
                        continue
                    await self._recover_stale_voice_client(guild, reason="startup_restore", clear_ghost=False)
                    if not self._owns_voice_restore(guild_id, expected):
                        continue
                    vc = await self._ensure_connected(
                        guild,
                        channel,
                        restore_session=expected,
                        report_failure=True,
                        failure_context=f"restore automático após reinício · tentativa {attempt + 1}/4",
                    )
                    if not self._owns_voice_restore(guild_id, expected):
                        continue
                    if vc is not None and self._voice_client_is_connected(vc):
                        self._remember_expected_voice_channel(guild_id, channel_id)
                        self._runtime_voice_restore_failures[guild_id] = 0
                        self._runtime_voice_restore_next_allowed_at[guild_id] = 0.0
                        print(f"[tts_voice] call restaurada após boot | guild={guild_id} channel={channel_id}")
                        continue
                except Exception as e:
                    if not self._owns_voice_restore(guild_id, expected):
                        continue
                    print(f"[tts_voice] falha ao restaurar call após boot | guild={guild_id} channel={channel_id} error={e}")
                    self._schedule_voice_failure_report(
                        guild,
                        channel,
                        reason=self._classify_voice_connect_exception(e),
                        exc=e,
                        context=f"restore automático após reinício · tentativa {attempt + 1}/4",
                    )

                remaining[guild_id] = channel_id

            for gid in pending.keys() - remaining.keys():
                self._finish_voice_restore(gid, sessions[gid])
            pending = {gid: channel for gid, channel in remaining.items()
                       if self._owns_voice_restore(gid, sessions[gid])}
            if pending and attempt < 3:
                await asyncio.sleep(8.0 + (attempt * 4.0))

    async def _get_voice_moderation_settings(self, guild_id: int) -> dict:
        return {}

    async def _voice_should_self_deaf(self, guild_id: int) -> bool:
        return True

    async def _should_use_receive_voice_client(self, guild_id: int) -> bool:
        return False

    async def _notify_voice_moderation_ready(self, guild: discord.Guild, vc: discord.VoiceClient | None = None) -> None:
        return

    async def _notify_voice_moderation_playback_start(self, guild: discord.Guild, vc: discord.VoiceClient | None = None) -> None:
        return

    async def _notify_voice_moderation_playback_end(self, guild: discord.Guild, vc: discord.VoiceClient | None = None) -> None:
        return


    async def _set_user_tts_and_refresh(
        self, guild_id: int, user_id: int, *, background_refresh: bool = False, **kwargs
    ):
        db = self._get_db()
        if db is None:
            raise RuntimeError("settings db unavailable")
        result = await self._maybe_await(db.set_user_tts(guild_id, user_id, **kwargs))
        if background_refresh:
            await self._notify_status_views_changed(guild_id, user_id, background=True)
        else:
            await self._notify_status_views_changed(guild_id, user_id)
        return result

    async def _reset_user_tts_and_refresh(self, guild_id: int, user_id: int):
        db = self._get_db()
        if db is None:
            raise RuntimeError("settings db unavailable")
        result = await self._maybe_await(db.reset_user_tts(guild_id, user_id))
        await self._notify_status_views_changed(guild_id, user_id)
        return result

    def _register_status_view(self, view: TTSStatusView) -> None:
        if view.message is None:
            return
        target_user_id = int(view.target_user_id or view.owner_id or 0)
        if not target_user_id:
            return
        key = (int(view.guild_id), target_user_id)
        views = self._status_views_by_target.get(key)
        if views is None:
            views = weakref.WeakSet()
            self._status_views_by_target[key] = views
        views.add(view)

    def _unregister_status_view(self, view: TTSStatusView) -> None:
        target_user_id = int(view.target_user_id or view.owner_id or 0)
        if not target_user_id:
            return
        key = (int(view.guild_id), target_user_id)
        views = self._status_views_by_target.get(key)
        if not views:
            return
        views.discard(view)
        if not list(views):
            self._status_views_by_target.pop(key, None)
            self._status_refresh_locks.pop(key, None)

    async def _notify_status_views_changed(
        self, guild_id: int, user_id: int, *, background: bool = False
    ) -> None:
        key = (int(guild_id), int(user_id))
        views = self._status_views_by_target.get(key)
        if not views:
            return
        if background:
            self._status_refresh_pending.add(key)
            task = self._status_refresh_tasks.get(key)
            if task is not None and not task.done():
                return

            async def refresh() -> None:
                try:
                    # Mudanças admitidas juntas compartilham o mesmo refresh.
                    await asyncio.sleep(0)
                    while key in self._status_refresh_pending:
                        self._status_refresh_pending.discard(key)
                        await self._notify_status_views_changed(guild_id, user_id)
                except Exception:
                    logger.exception("[tts_status_refresh] falha no refresh agrupado | guild=%s user=%s", guild_id, user_id)

            task = self._schedule_tts_background(refresh())
            if task is not None:
                self._status_refresh_tasks[key] = task

                def completed(done: asyncio.Task) -> None:
                    if self._status_refresh_tasks.get(key) is done:
                        self._status_refresh_tasks.pop(key, None)
                        self._status_refresh_pending.discard(key)

                task.add_done_callback(completed)
            else:
                self._status_refresh_pending.discard(key)
            return
        active_views = [view for view in list(views) if getattr(view, "message", None) is not None and not view.is_finished()]
        if not active_views:
            self._status_views_by_target.pop(key, None)
            self._status_refresh_locks.pop(key, None)
            return
        lock = self._status_refresh_locks.setdefault(key, asyncio.Lock())
        async with lock:
            for view in list(active_views):
                await view.refresh_from_config_change()

    def _cancel_runtime_voice_restore(self, guild_id: int, *, allow_late_return: bool = False) -> None:
        if allow_late_return and guild_id in self._voice_restore_targets:
            # A reserva já foi revogada. Deixar connect devolver o próprio
            # cliente permite encerrar só ele se ainda não estava visível.
            return
        task = self._runtime_voice_restore_tasks.get(int(guild_id))
        if task is not None and task is asyncio.current_task():
            return
        self._runtime_voice_restore_tasks.pop(int(guild_id), None)
        if task is not None and not task.done():
            task.cancel()

    def _suppress_runtime_voice_restore(self, guild_id: int, *, seconds: float = 15.0) -> None:
        self._runtime_voice_restore_suppressed_until[int(guild_id)] = time.monotonic() + max(0.0, float(seconds))

    def _runtime_voice_restore_is_suppressed(self, guild_id: int) -> bool:
        until = float(self._runtime_voice_restore_suppressed_until.get(int(guild_id), 0.0) or 0.0)
        return until > time.monotonic()

    async def _runtime_should_restore_voice(self, guild_id: int) -> bool:
        if int(guild_id) in getattr(self, "_chatbot_temporary_voice_channels", {}):
            return False
        if not self._voice_auto_restore_enabled:
            return False
        try:
            auto_leave_enabled = bool(await self._get_guild_toggle_value(
                guild_id,
                public_key="auto_leave",
                raw_key="auto_leave_enabled",
                default=True,
            ))
        except Exception:
            auto_leave_enabled = True
        return not auto_leave_enabled

    def _remember_expected_voice_channel(self, guild_id: int, channel_id: int | None) -> None:
        try:
            parsed = max(0, int(channel_id or 0))
        except Exception:
            parsed = 0
        if parsed > 0:
            self._expected_voice_channel_ids[int(guild_id)] = parsed
            if self._chatbot_temporary_voice_channels.get(guild_id) == parsed:
                # Um movimento temporário confirmado encerra o vínculo local
                # anterior, sem apagar o canal permanente no banco.
                self._voice_bindings.pop(guild_id, None)
                self._forget_voice_exit(guild_id)
        else:
            self._expected_voice_channel_ids.pop(int(guild_id), None)

    def _mark_manual_voice_disconnect(self, guild_id: int, *, seconds: float = 45.0) -> None:
        self._voice_post_connect_pending.pop(int(guild_id), None)
        self._manual_voice_disconnect_until[int(guild_id)] = time.monotonic() + max(5.0, float(seconds))

    def _clear_manual_voice_disconnect(self, guild_id: int) -> None:
        self._manual_voice_disconnect_until.pop(int(guild_id), None)

    def _is_manual_voice_disconnect_recent(self, guild_id: int) -> bool:
        until = float(self._manual_voice_disconnect_until.get(int(guild_id), 0.0) or 0.0)
        if until <= time.monotonic():
            self._manual_voice_disconnect_until.pop(int(guild_id), None)
            return False
        return True

    async def suppress_runtime_voice_restore(self, guild_id: int, *, seconds: float = 20.0, expected_channel_id: int | None = None) -> None:
        guild_id = int(guild_id)
        self._suppress_runtime_voice_restore(guild_id, seconds=seconds)
        self._cancel_runtime_voice_restore(guild_id)
        if expected_channel_id is not None:
            self._remember_expected_voice_channel(guild_id, expected_channel_id)


    async def _schedule_runtime_voice_restore(
        self,
        guild: discord.Guild,
        *,
        channel_id: int | None = None,
        expected_session,
        reason: str,
        initial_delay: float = 4.0,
    ) -> None:
        guild_id = int(guild.id)
        if self.bot.is_closed() or self._runtime_voice_restore_is_suppressed(guild_id):
            return
        if expected_session is None:
            return
        target_channel_id = expected_session[0]
        if (guild_id in self._voice_bindings or guild_id in self._voice_post_connect_pending
                or (channel_id and channel_id != target_channel_id)):
            return

        current_task = self._runtime_voice_restore_tasks.get(guild_id)
        if current_task is not None and not current_task.done():
            return

        expected_session = self._reserve_voice_restore(guild_id, expected_session)
        allowed = False
        try:
            allowed = await self._runtime_should_restore_voice(guild_id)
        finally:
            if not allowed:
                self._finish_voice_restore(guild_id, expected_session)
        if not self._owns_voice_restore(guild_id, expected_session):
            return
        self._expected_voice_channel_ids[guild_id] = target_channel_id

        async def _runner() -> None:
            delay = max(1.5, float(initial_delay))
            attempt = 0
            try:
                while not self.bot.is_closed() and self._owns_voice_restore(guild_id, expected_session):
                    if self._runtime_voice_restore_is_suppressed(guild_id):
                        return

                    now = time.monotonic()
                    next_allowed_at = float(self._runtime_voice_restore_next_allowed_at.get(guild_id, 0.0) or 0.0)
                    wait_for = max(delay, max(0.0, next_allowed_at - now))
                    if wait_for > 0.0:
                        await asyncio.sleep(wait_for)

                    if (not self._owns_voice_restore(guild_id, expected_session)
                            or self._runtime_voice_restore_is_suppressed(guild_id)):
                        return
                    if not await self._runtime_should_restore_voice(guild_id):
                        return

                    current_guild = self.bot.get_guild(guild_id) or guild
                    if current_guild is None:
                        return

                    desired_channel_id = target_channel_id
                    if not await self._voice_restore_is_current(guild_id, expected_session):
                        return
                    if self._get_bot_voice_state_channel(current_guild) is not None:
                        return

                    current_vc = self._get_voice_client_for_guild(current_guild)
                    if current_vc is not None and not self._is_voice_client_stale(current_guild, current_vc):
                        current_channel = getattr(current_vc, "channel", None)
                        if getattr(current_channel, "id", None) == desired_channel_id:
                            self._runtime_voice_restore_failures[guild_id] = 0
                            self._runtime_voice_restore_next_allowed_at[guild_id] = 0.0
                        return

                    desired_channel = current_guild.get_channel(desired_channel_id) or self.bot.get_channel(desired_channel_id)
                    if not isinstance(desired_channel, (discord.VoiceChannel, discord.StageChannel)):
                        self._expected_voice_channel_ids.pop(guild_id, None)
                        await self._clear_remembered_voice_channel(guild_id, expected_session=expected_session)
                        return

                    try:
                        await self._recover_stale_voice_client(
                            current_guild, reason=f"runtime_restore:{reason}:{attempt}", clear_ghost=False,
                        )
                        if not self._owns_voice_restore(guild_id, expected_session):
                            return
                        vc = await self._ensure_connected(
                            current_guild,
                            desired_channel,
                            restore_session=expected_session,
                            report_failure=True,
                            failure_context=f"restore em runtime ({reason}) · tentativa {attempt + 1}",
                        )
                        if not self._owns_voice_restore(guild_id, expected_session):
                            return
                        if vc is not None and self._voice_client_is_connected(vc) and getattr(getattr(vc, "channel", None), "id", None) == desired_channel_id:
                            self._runtime_voice_restore_failures[guild_id] = 0
                            self._runtime_voice_restore_next_allowed_at[guild_id] = time.monotonic() + 10.0
                            print(f"[tts_voice] call restaurada em runtime | guild={guild_id} channel={desired_channel_id} reason={reason}")
                            return
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        if not self._owns_voice_restore(guild_id, expected_session):
                            return
                        print(f"[tts_voice] falha ao restaurar call em runtime | guild={guild_id} channel={desired_channel_id} reason={reason} error={e}")
                        self._schedule_voice_failure_report(
                            current_guild,
                            desired_channel,
                            reason=self._classify_voice_connect_exception(e),
                            exc=e,
                            context=f"restore em runtime ({reason}) · tentativa {attempt + 1}",
                        )

                    attempt += 1
                    self._runtime_voice_restore_failures[guild_id] = attempt
                    delay = min(45.0, 4.0 + (attempt * 5.0))
                    self._runtime_voice_restore_next_allowed_at[guild_id] = time.monotonic() + delay
            finally:
                task = self._runtime_voice_restore_tasks.get(guild_id)
                if task is asyncio.current_task():
                    self._runtime_voice_restore_tasks.pop(guild_id, None)

        task = asyncio.create_task(_runner())
        # Também libera se a tarefa for cancelada antes de iniciar.
        task.add_done_callback(lambda _: self._finish_voice_restore(guild_id, expected_session))
        self._runtime_voice_restore_tasks[guild_id] = task

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild):
        self._cleanup_guild_runtime_state(guild.id)

    def _cleanup_guild_runtime_state(self, guild_id: int) -> None:
        command = self._voice_leave_commands.pop(int(guild_id), None)
        if command is not None:
            command.clear_retry()
        self._last_announced_author_by_guild.pop(int(guild_id), None)
        self._cancel_runtime_voice_restore(guild_id)
        self._runtime_voice_restore_failures.pop(int(guild_id), None)
        self._runtime_voice_restore_next_allowed_at.pop(int(guild_id), None)
        self._runtime_voice_restore_suppressed_until.pop(int(guild_id), None)
        self._expected_voice_channel_ids.pop(int(guild_id), None)
        self._manual_voice_disconnect_until.pop(int(guild_id), None)
        self._voice_bindings.pop(int(guild_id), None)
        self._forget_voice_exit(int(guild_id))
        self._chatbot_temporary_voice_channels.pop(int(guild_id), None)
        self._voice_post_connect_pending.pop(int(guild_id), None)
        self._voice_restore_origins.pop(int(guild_id), None)
        self._voice_restore_reservations.pop(int(guild_id), None)
        self._voice_disconnecting.pop(int(guild_id), None)
        self._voice_restore_targets.pop(int(guild_id), None)
        self._voice_restore_finished.pop(int(guild_id), None)
        self._voice_restore_arrivals.pop(int(guild_id), None)
        self._revoked_voice_restores.pop(int(guild_id), None)
        for key in [key for key in self._voice_failure_events_by_guild if key[0] == int(guild_id)]:
            self._voice_failure_events_by_guild.pop(key, None)
        recovery_task = self._voice_incident_recovery_tasks.pop(int(guild_id), None)
        if recovery_task is not None and not recovery_task.done():
            recovery_task.cancel()
        for category, values in list(self._voice_failure_events_global.items()):
            kept = [(stamp, gid) for stamp, gid in values if gid != int(guild_id)]
            if kept:
                self._voice_failure_events_global[category] = kept
            else:
                self._voice_failure_events_global.pop(category, None)

    def _guild_announce_author_enabled(self, guild_defaults: dict | None) -> bool:
        return bool((guild_defaults or {}).get("announce_author", False))

    def _get_ignored_tts_role_id(self, guild_id: int, *, guild_defaults: dict | None = None) -> int:
        return obter_id_cargo_ignorado_tts(
            self._get_db(),
            guild_id,
            guild_defaults=guild_defaults,
        )

    def _ignored_tts_role_enabled(self, guild_id: int, *, guild_defaults: dict | None = None) -> bool:
        return cargo_ignorado_tts_ativo(
            self._get_db(),
            guild_id,
            guild_defaults=guild_defaults,
            obter_id_cargo=self._get_ignored_tts_role_id,
        )

    def _get_ignored_tts_role(self, guild: discord.Guild | None, *, guild_defaults: dict | None = None) -> discord.Role | None:
        return obter_cargo_ignorado_tts(
            guild,
            guild_defaults=guild_defaults,
            obter_id_cargo=self._get_ignored_tts_role_id,
        )

    def _ignored_tts_role_text(self, guild_id: int, *, guild_defaults: dict | None = None) -> str:
        return texto_cargo_ignorado_tts(
            self.bot,
            guild_id,
            guild_defaults=guild_defaults,
            obter_id_cargo=self._get_ignored_tts_role_id,
            cargo_ativo=self._ignored_tts_role_enabled,
        )

    def _member_has_ignored_tts_role(self, member: discord.Member | None, *, guild_defaults: dict | None = None) -> bool:
        return membro_tem_cargo_ignorado_tts(
            member,
            guild_defaults=guild_defaults,
            obter_id_cargo=self._get_ignored_tts_role_id,
            cargo_ativo=self._ignored_tts_role_enabled,
        )

    def _spoken_name_suffix(self, member: discord.Member | None, *, guild_defaults: dict | None = None) -> str:
        return sufixo_apelido_membro_tts(
            member,
            guild_defaults=guild_defaults,
            membro_tem_cargo_ignorado=self._member_has_ignored_tts_role,
        )

    def _apply_author_prefix_if_needed(self, guild_id: int, author: discord.abc.User | None, text: str, *, enabled: bool) -> str:
        text = str(text or "").strip()
        if not enabled or not text:
            return text
        author_id = int(getattr(author, "id", 0) or 0)
        if not author_id:
            return text
        last_author_id = int(self._last_announced_author_by_guild.get(int(guild_id), 0) or 0)
        self._last_announced_author_by_guild[int(guild_id)] = author_id
        if last_author_id == author_id:
            return text
        speaker = self._tts_user_reference(author, guild_id=guild_id)
        return f"{speaker} disse, {text}" if speaker else text


    def _resolve_public_panel_message(self, interaction: discord.Interaction, source_panel_message: discord.Message | None = None) -> tuple[discord.Message | None, int | None]:
        direct_message = getattr(interaction, "message", None)
        direct_id = getattr(direct_message, "id", None)
        if direct_id in self._public_panel_states:
            return direct_message, direct_id

        source_id = getattr(source_panel_message, "id", None)
        if source_id in self._public_panel_states:
            return source_panel_message, source_id

        if source_panel_message is not None:
            return source_panel_message, source_id

        return direct_message, direct_id

    async def _maybe_await(self, value):
        if inspect.isawaitable(value):
            return await value
        return value

    def _get_voice_connect_lock(self, guild_id: int) -> asyncio.Lock:
        lock = self._voice_connect_locks.get(guild_id)
        if lock is None:
            lock = asyncio.Lock()
            self._voice_connect_locks[guild_id] = lock
        return lock


    def _prefix_panel_key(self, guild_id: int, user_id: int, panel_kind: str) -> tuple[int, int, str]:
        return (guild_id, user_id, panel_kind)

    async def _delete_prefix_panel(self, guild_id: int, user_id: int, panel_kind: str):
        key = self._prefix_panel_key(guild_id, user_id, panel_kind)
        if panel_kind == 'cd':
            previous_view = getattr(self, '_cd_panel_views', {}).pop(key, None)
            if previous_view is not None:
                previous_view.expires_at_monotonic = 0
                previous_view.stop()
        message = self._active_prefix_panels.pop(key, None)
        if not message:
            return
        self._public_panel_states.pop(getattr(message, "id", None), None)
        try:
            await message.delete()
        except Exception:
            pass

    async def _check_prefix_panel_cooldown(self, message: discord.Message, panel_kind: str) -> bool:
        if not message.guild:
            return False

        now = time.monotonic()
        key = self._prefix_panel_key(message.guild.id, message.author.id, panel_kind)
        expires_at = self._prefix_panel_cooldowns.get(key, 0.0)

        if expires_at > now:
            remaining = max(1, int(expires_at - now + 0.999))
            embed = discord.Embed(
                title="Calma aí",
                description=f"Você precisa esperar **{remaining}s** para usar esse comando de painel novamente",
                color=discord.Color.red(),
            )
            await message.channel.send(embed=embed)
            return True

        self._prefix_panel_cooldowns[key] = now + 5.0

        stale = [k for k, ts in self._prefix_panel_cooldowns.items() if ts < now - 60.0]
        for stale_key in stale:
            self._prefix_panel_cooldowns.pop(stale_key, None)

        return False

    async def _send_prefix_panel(
        self,
        message: discord.Message,
        *,
        panel_kind: str,
        embed: discord.Embed,
        view: discord.ui.View,
    ):
        if not message.guild:
            return

        if await self._check_prefix_panel_cooldown(message, panel_kind):
            return

        await self._delete_prefix_panel(message.guild.id, message.author.id, panel_kind)

        content, send_embed, send_view = self._prepare_panel_payload(embed=embed, view=view)
        sent = await message.channel.send(
            content=content,
            embed=send_embed,
            view=send_view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        view.message = sent
        self._public_panel_states[sent.id] = {"panel_kind": panel_kind, "owner_id": message.author.id}
        self._active_prefix_panels[self._prefix_panel_key(message.guild.id, message.author.id, panel_kind)] = sent

    def _mark_tts_message_seen(self, message_id: int) -> None:
        now = time.monotonic()
        recent = self._recent_tts_message_ids
        recent.pop(message_id, None)
        recent[message_id] = now
        while recent:
            first = next(iter(recent))
            if recent[first] >= now - 30.0 and len(recent) <= 4096:
                break
            recent.pop(first, None)

    def _was_tts_message_seen(self, message_id: int) -> bool:
        ts = self._recent_tts_message_ids.get(message_id)
        if ts is None:
            return False
        if time.monotonic() - ts > 30.0:
            self._recent_tts_message_ids.pop(message_id, None)
            return False
        return True

    def _record_tts_message_gate(self, message: discord.Message, reason: str, *, matched: bool = False) -> None:
        try:
            metrics = self._get_metrics_store()
            metrics["message_gate_seen"] = int(metrics.get("message_gate_seen", 0) or 0) + 1
            if matched:
                metrics["message_gate_matched"] = int(metrics.get("message_gate_matched", 0) or 0) + 1
            else:
                metrics["message_gate_ignored"] = int(metrics.get("message_gate_ignored", 0) or 0) + 1
            metrics["last_message_gate_reason"] = str(reason or "")[:80]
            metrics["last_message_gate_guild_id"] = int(getattr(getattr(message, "guild", None), "id", 0) or 0)
            metrics["last_message_gate_channel_id"] = int(getattr(getattr(message, "channel", None), "id", 0) or 0)
            metrics["last_message_gate_author_id"] = int(getattr(getattr(message, "author", None), "id", 0) or 0)
            metrics["last_message_gate_seen_at"] = time.time()
        except Exception:
            pass

    async def _notify_tts_failure(self, item, reason_code: str, error: Exception | None = None) -> None:
        try:
            await asyncio.wait_for(notify_tts_failure(self, item, reason_code, error), timeout=3.0)
        except asyncio.TimeoutError:
            logger.warning("[tts_voice] aviso de falha excedeu o prazo")

    async def _notify_tts_gate_failure(self, message, gate, reason_code: str) -> None:
        # Uma mensagem comum continua silenciosa. Só avisar quando o conteúdo
        # corresponde a um prefixo de fala configurado, sem copiar esse texto.
        if (message.guild is None or getattr(message.author, "bot", False)
                or getattr(message, "webhook_id", None)):
            return
        guard = getattr(self.bot, "antibot_should_block_message", None)
        if callable(guard) and guard(message):
            return
        engine, prefix = gate.forced_engine, gate.active_prefix
        if not engine or not prefix:
            defaults = gate.guild_defaults
            if reason_code == "tts_disabled":
                # A triagem global sai antes de consultar a configuração.
                # SettingsDB fornece estes prefixos pelo cache da guild.
                try:
                    db = self._get_db()
                    getter = getattr(db, "get_guild_tts_defaults", None)
                    if callable(getter):
                        value = getter(message.guild.id)
                        defaults = (await value if inspect.isawaitable(value) else value) or {}
                except Exception as exc:
                    logger.warning("[tts_voice] prefixos indisponíveis para aviso | type=%s", type(exc).__name__)
                    return
            routing = build_prefix_routing_config(
                defaults,
                bot_prefix_default=str(getattr(config, "BOT_PREFIX", "_") or "_"),
                atts_prefix_default=str(getattr(config, "TTS_ATTS_PREFIX", "%") or "%"),
                teto_prefix_default=str(getattr(config, "TTS_TETO_PREFIX", "'") or "'"),
            )
            engine, prefix = match_engine_prefix(
                str(getattr(message, "content", "") or ""),
                atts_prefix=routing.atts_prefix, teto_prefix=routing.teto_prefix,
                edge_prefix=routing.edge_prefix, gtts_prefix=routing.gtts_prefix,
            )
            if not prefix:
                for legacy in (defaults.get("tts_prefix"), getattr(config, "TTS_PREFIX", "")):
                    legacy = str(legacy or "").strip()[:8]
                    if legacy and legacy != routing.bot_prefix and str(message.content).startswith(legacy):
                        engine, prefix = "tts", legacy
                        break
        if not prefix or message.guild is None or not has_speech_after_prefix(message, prefix):
            return
        item = QueueItem(
            guild_id=message.guild.id,
            channel_id=int(getattr(getattr(getattr(message.author, "voice", None), "channel", None), "id", 0) or 0),
            author_id=message.author.id,
            text="", engine=engine, voice="", language="", rate="", pitch="",
            message_id=message.id, text_channel_id=message.channel.id,
        )
        await self._notify_tts_failure(item, reason_code)

    async def handle_message_from_bot_on_message(self, message: discord.Message) -> None:
        # Ponte explícita usada por bot.py. Mesmo que o dispatcher de listeners do
        # discord.py mude/atrase, o TTS continua recebendo mensagens. O cache
        # `_recent_tts_message_ids` evita enqueue duplicado quando o listener do
        # Cog também roda normalmente.
        await self.on_message(message)

    async def _load_cached_edge_voices(self) -> None:
        def read():
            with open(os.path.join(TTS_TEMP_DIR, 'edge-voices.json'), encoding='utf-8') as handle:
                payload = json.load(handle)
            names = payload.get('voices', [])
            return sorted({str(name) for name in names if isinstance(name, str) and len(name) <= 120})
        try:
            names = await asyncio.to_thread(read)
            if names:
                self.edge_voice_cache = names
                self.edge_voice_names = set(names)
        except (OSError, ValueError, TypeError, AttributeError):
            pass

    async def _load_edge_voices(self):
        try:
            from . import providers_rust
            if providers_rust.enabled():
                voices = await asyncio.wait_for(providers_rust.voices(), timeout=5.0)
            else:
                import edge_tts
                voices = await asyncio.wait_for(edge_tts.list_voices(), timeout=5.0)
            names = sorted({v['ShortName'] for v in voices if isinstance(v, dict) and v.get('ShortName')})
            if not names:
                raise RuntimeError('catálogo Edge vazio')
            self.edge_voice_cache = names
            self.edge_voice_names = set(names)
            def save():
                fd, path = tempfile.mkstemp(prefix='edge-voices-', suffix='.json.tmp', dir=TTS_TEMP_DIR)
                try:
                    with os.fdopen(fd, 'w', encoding='utf-8') as output:
                        json.dump({'updated_at': time.time(), 'voices': names}, output, ensure_ascii=False)
                    os.replace(path, os.path.join(TTS_TEMP_DIR, 'edge-voices.json'))
                finally:
                    with contextlib.suppress(OSError):
                        os.remove(path)
            await asyncio.to_thread(save)
            logger.info('[tts_voice] catálogo Edge atualizado: %s vozes', len(names))
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.warning('[tts_voice] catálogo Edge indisponível; preservando vozes conhecidas: %s', error)

    def _make_embed(self, title: str, description: str, *, ok: bool = True) -> discord.Embed:
        return make_embed(title, description, ok=ok)

    @staticmethod
    def _compact_tts_notice_description(description: object) -> str:
        parts: list[str] = []
        for raw_line in str(description or "").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            line = re.sub(r"^[•\-]\s*", "", line)
            if ": " in line and " · " not in line:
                label, value = line.split(": ", 1)
                line = f"{label.strip()} · {value.strip()}"
            parts.append(line.rstrip("."))
        return " · ".join(part for part in parts if part)

    def _build_tts_notice_view(self, title: str, description: str, *, ok: bool = True):
        layout_cls = getattr(discord.ui, "LayoutView", None)
        container_cls = getattr(discord.ui, "Container", None)
        text_display_cls = getattr(discord.ui, "TextDisplay", None)
        if layout_cls is None or container_cls is None or text_display_cls is None:
            return None

        compact_description = self._compact_tts_notice_description(description)
        marker = "✓" if ok else "✕"
        lines = [f"**{marker} {str(title or '').strip()}**"]
        if compact_description:
            lines.append(f"-# {compact_description}")

        view = layout_cls(timeout=None)
        view.add_item(
            container_cls(
                text_display_cls("\n".join(lines)),
                accent_color=discord.Color.green() if ok else discord.Color.red(),
            )
        )
        return view

    async def _send_tts_notice(
        self,
        interaction: discord.Interaction,
        *,
        title: str,
        description: str,
        ok: bool = True,
    ) -> None:
        view = self._build_tts_notice_view(title, description, ok=ok)
        common = {
            "ephemeral": True,
            "allowed_mentions": discord.AllowedMentions.none(),
        }
        if view is not None:
            if interaction.response.is_done():
                await interaction.followup.send(view=view, **common)
            else:
                await interaction.response.send_message(view=view, **common)
            return

        embed = self._make_embed(title, description, ok=ok)
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, **common)
        else:
            await interaction.response.send_message(embed=embed, **common)

    def _is_components_v2_panel_view(self, view: discord.ui.View | None) -> bool:
        checker = getattr(view, "is_components_v2_panel", None)
        if not callable(checker):
            return False
        try:
            return bool(checker())
        except Exception:
            return False

    def _prepare_panel_payload(
        self,
        *,
        content: str | None = None,
        embed: discord.Embed | None = None,
        view: discord.ui.View | None = None,
    ) -> tuple[str | None, discord.Embed | None, discord.ui.View | None]:
        if self._is_components_v2_panel_view(view):
            setter = getattr(view, "set_panel_embed", None)
            if callable(setter):
                try:
                    setter(embed)
                except Exception as e:
                    print(f"[tts_panel] falha ao preparar payload v2: {e!r}")
                    return content, embed, view
            # Components V2 não deve ser enviado junto de embed/content tradicional.
            return None, None, view
        return content, embed, view

    async def _edit_panel_message_payload(
        self,
        message: discord.Message,
        *,
        embed: discord.Embed | None = None,
        view: discord.ui.View | None = None,
        content: str | None = None,
    ):
        content, embed, view = self._prepare_panel_payload(content=content, embed=embed, view=view)
        return await message.edit(
            content=content,
            embed=embed,
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _respond(
        self,
        interaction: discord.Interaction,
        *,
        content: str | None = None,
        embed: discord.Embed | None = None,
        view: discord.ui.View | None = None,
        ephemeral: bool = True,
    ):
        content, embed, view = self._prepare_panel_payload(content=content, embed=embed, view=view)
        if interaction.response.is_done():
            response_type = getattr(interaction.response, "type", None)
            if response_type == discord.InteractionResponseType.deferred_channel_message:
                await interaction.edit_original_response(
                    content=content,
                    embed=embed,
                    view=view,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                try:
                    return await interaction.original_response()
                except Exception:
                    return None

            return await interaction.followup.send(
                content=content,
                embed=embed,
                view=view,
                ephemeral=ephemeral,
                wait=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        await interaction.response.send_message(
            content=content,
            embed=embed,
            view=view,
            ephemeral=ephemeral,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        try:
            return await interaction.original_response()
        except Exception:
            return None

    async def _defer_ephemeral(self, interaction: discord.Interaction):
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

    async def _require_guild(self, interaction: discord.Interaction) -> bool:
        if interaction.guild:
            return True
        await self._respond(interaction, embed=self._make_embed("Comando indisponível", "Esse comando só pode ser usado dentro de um servidor.", ok=False), ephemeral=True)
        return False

    async def _require_manage_guild(self, interaction: discord.Interaction) -> bool:
        if interaction.user.guild_permissions.manage_guild:
            return True
        await self._respond(interaction, embed=self._make_embed("Sem permissão", "Você precisa da permissão `Gerenciar Servidor` para alterar as configurações do servidor.", ok=False), ephemeral=True)
        return False

    async def _require_kick_members(self, interaction: discord.Interaction) -> bool:
        if interaction.user.guild_permissions.kick_members:
            return True
        await self._respond(interaction, embed=self._make_embed("Sem permissão", "Você precisa da permissão `Expulsar Membros` para usar esse comando.", ok=False), ephemeral=True)
        return False

    async def _require_staff_or_kick_members(self, interaction: discord.Interaction) -> bool:
        perms = getattr(interaction.user, "guild_permissions", None)
        if perms and (perms.kick_members or perms.manage_guild or perms.administrator):
            return True
        await self._respond(interaction, embed=self._make_embed("Sem permissão", "Você precisa ser staff ou ter a permissão `Expulsar Membros` para usar esse comando.", ok=False), ephemeral=True)
        return False

    def _format_metric_ms(self, value) -> str:
        try:
            return f"{float(value):.2f} ms"
        except Exception:
            return "n/a"

    def _format_bytes_human(self, value: int | float) -> str:
        try:
            size = float(value)
        except Exception:
            return "0 B"
        units = ["B", "KB", "MB", "GB", "TB"]
        idx = 0
        while size >= 1024.0 and idx < len(units) - 1:
            size /= 1024.0
            idx += 1
        if idx == 0:
            return f"{int(size)} {units[idx]}"
        return f"{size:.2f} {units[idx]}"

    def _build_tts_perf_embeds(self, guild: discord.Guild | None) -> list[discord.Embed]:
        snapshot = {}
        get_snapshot = getattr(self.bot, "get_health_snapshot", None)
        if callable(get_snapshot):
            try:
                snapshot = get_snapshot() or {}
            except Exception:
                snapshot = {}

        tts_metrics = dict(snapshot.get("tts_metrics") or {})
        engine_metrics = dict(tts_metrics.get("engines") or {})

        total_tmp_bytes = 0
        runtime_count = 0
        cache_count = 0
        tmp_files = []
        try:
            tmp_files = self._list_tmp_audio_files()
        except Exception:
            tmp_files = []
        for _, _, size, path in tmp_files:
            total_tmp_bytes += int(size or 0)
            parent_name = os.path.basename(os.path.dirname(path)).lower()
            if parent_name == "runtime":
                runtime_count += 1
            elif parent_name == "cache":
                cache_count += 1

        uptime_seconds = snapshot.get("uptime_seconds")
        try:
            uptime_seconds = int(float(uptime_seconds or 0))
        except Exception:
            uptime_seconds = 0
        days, rem = divmod(uptime_seconds, 86400)
        hours, rem = divmod(rem, 3600)
        minutes, seconds = divmod(rem, 60)
        uptime_parts = []
        if days:
            uptime_parts.append(f"{days}d")
        if hours:
            uptime_parts.append(f"{hours}h")
        if minutes:
            uptime_parts.append(f"{minutes}m")
        if seconds or not uptime_parts:
            uptime_parts.append(f"{seconds}s")
        uptime_text = " ".join(uptime_parts)

        cache_hits = int(tts_metrics.get("cache_hits", 0) or 0)
        cache_misses = int(tts_metrics.get("cache_misses", 0) or 0)
        total_cache_lookups = cache_hits + cache_misses
        cache_hit_rate = (cache_hits / total_cache_lookups * 100.0) if total_cache_lookups else 0.0

        embed = discord.Embed(
            title="🛠️ Status técnico do TTS",
            description="Métricas internas do TTS e saúde atual do bot para diagnóstico rápido.",
            color=discord.Color.blurple(),
            timestamp=discord.utils.utcnow(),
        )
        embed.add_field(
            name="Saúde geral",
            value=(
                f"**Status:** `{snapshot.get('status', 'unknown')}`\n"
                f"**Healthy:** `{snapshot.get('healthy', False)}`\n"
                f"**Discord pronto:** `{snapshot.get('discord_ready', False)}`\n"
                f"**Mongo:** `{snapshot.get('mongo_ok', False)}`\n"
                f"**Uptime:** `{uptime_text}`\n"
                f"**Latência:** `{snapshot.get('latency_ms', 'n/a')} ms`"
            ),
            inline=False,
        )
        embed.add_field(
            name="Fila e despacho",
            value=(
                f"**Na fila agora:** `{tts_metrics.get('queued_items_current', 0)}`\n"
                f"**Guild states:** `{tts_metrics.get('guild_states_current', 0)}`\n"
                f"**Enfileiradas:** `{tts_metrics.get('queue_enqueued', 0)}`\n"
                f"**Deduplicadas:** `{tts_metrics.get('queue_deduplicated', 0)}`\n"
                f"**Descartadas:** `{tts_metrics.get('queue_dropped', 0)}`\n"
                f"**Espera média:** `{self._format_metric_ms(tts_metrics.get('avg_queue_wait_ms'))}`\n"
                f"**Dispatch médio:** `{self._format_metric_ms(tts_metrics.get('avg_dispatch_ms'))}`\n"
                f"**Source setup:** `{self._format_metric_ms(tts_metrics.get('avg_source_setup_ms'))}`\n"
                f"**Play call:** `{self._format_metric_ms(tts_metrics.get('avg_play_call_ms'))}`\n"
                f"**Total até tocar:** `{self._format_metric_ms(tts_metrics.get('avg_total_to_playback_ms'))}`\n"
                f"**Playback médio:** `{self._format_metric_ms(tts_metrics.get('avg_playback_ms'))}`"
            ),
            inline=False,
        )
        embed.add_field(
            name="Cache e armazenamento",
            value=(
                f"**Cache hits:** `{cache_hits}`\n"
                f"**Cache misses:** `{cache_misses}`\n"
                f"**Hit rate:** `{cache_hit_rate:.1f}%`\n"
                f"**Cache stores:** `{tts_metrics.get('cache_stores', 0)}`\n"
                f"**tmp_audio:** `{self._format_bytes_human(total_tmp_bytes)}`\n"
                f"**Arquivos runtime:** `{runtime_count}`\n"
                f"**Arquivos cache:** `{cache_count}`"
            ),
            inline=False,
        )
        embed.add_field(
            name="Warmup",
            value=(
                f"**Warmups no boot:** `{tts_metrics.get('boot_warmups', 0)}`\n"
                f"**Último warmup:** `{self._format_metric_ms(tts_metrics.get('last_warmup_duration_ms'))}`"
            ),
            inline=False,
        )
        if guild is not None:
            try:
                state = self.guild_states.get(guild.id)
                guild_queue = state.queue.qsize() if state else 0
            except Exception:
                guild_queue = 0
            embed.add_field(
                name="Servidor atual",
                value=(
                    f"**Servidor:** `{guild.name}`\n"
                    f"**Fila deste servidor:** `{guild_queue}`"
                ),
                inline=False,
            )
        if self.bot.user and self.bot.user.display_avatar:
            embed.set_thumbnail(url=self.bot.user.display_avatar.url)
        embed.set_footer(text="Visão técnica para staff/admin")

        engine_embed = discord.Embed(
            title="⚙️ Engines do TTS",
            description="Contadores e médias por engine desde o boot atual do bot.",
            color=discord.Color.dark_teal(),
            timestamp=discord.utils.utcnow(),
        )
        if engine_metrics:
            for engine_name, data in sorted(engine_metrics.items()):
                engine_embed.add_field(
                    name=f"{engine_name}",
                    value=(
                        f"**Synths:** `{int(data.get('synth_count', 0) or 0)}`\n"
                        f"**Falhas:** `{int(data.get('synth_failures', 0) or 0)}`\n"
                        f"**Falhas consecutivas:** `{int(data.get('consecutive_failures', 0) or 0)}`\n"
                        f"**Hits cache:** `{int(data.get('cache_hits', 0) or 0)}`\n"
                        f"**Misses cache:** `{int(data.get('cache_misses', 0) or 0)}`\n"
                        f"**Média synth:** `{self._format_metric_ms(data.get('avg_synth_ms'))}`\n"
                        f"**Última synth:** `{self._format_metric_ms(data.get('last_synth_ms'))}`\n"
                        f"**Slow alerts:** `{int(data.get('slow_alerts', 0) or 0)}`\n"
                        f"**Último erro:** `{str(data.get('last_error') or 'nenhum')[:120]}`"
                    ),
                    inline=False,
                )
        else:
            engine_embed.description = "Ainda não há métricas de engine suficientes para mostrar aqui."
        if self.bot.user and self.bot.user.display_avatar:
            engine_embed.set_thumbnail(url=self.bot.user.display_avatar.url)
        engine_embed.set_footer(text="Use isto para diagnosticar lentidão, cache e falhas por engine")

        return [embed, engine_embed]

    async def _require_toggle_allowed_guild(self, interaction: discord.Interaction) -> bool:
        guild_ids = getattr(config, "GUILD_IDS", []) or []
        if not guild_ids:
            return True
        guild = getattr(interaction, "guild", None)
        if guild and guild.id in guild_ids:
            return True
        await self._respond(interaction, embed=self._make_embed("Indisponível aqui", "Esse comando só está habilitado nos servidores definidos na env.", ok=False), ephemeral=True)
        return False

    def _normalize_rate_value(self, raw: str) -> str | None:
        return normalize_rate_value(raw)

    def _normalize_pitch_value(self, raw: str) -> str | None:
        return normalize_pitch_value(raw)

    def _coerce_setting_bool(self, value, default: bool) -> bool:
        if value is None:
            return default
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        text = str(value).strip().lower()
        if text in {"true", "1", "yes", "y", "on", "ativado", "ativo", "sim"}:
            return True
        if text in {"false", "0", "no", "n", "off", "desativado", "inativo", "nao", "não"}:
            return False
        return default

    async def _get_guild_toggle_value(self, guild_id: int, *, public_key: str, raw_key: str, default: bool) -> bool:
        # Legacy values cannot disable departure from empty calls. All TTS,
        # music integration and worker payloads share this accessor.
        if public_key == "auto_leave" or raw_key == "auto_leave_enabled":
            return True
        db = self._get_db()
        if db is None:
            return default
        try:
            raw_doc = getattr(db, "guild_cache", {}).get(guild_id, {}) or {}
            if raw_key in raw_doc:
                return self._coerce_setting_bool(raw_doc.get(raw_key), default)
            data = db.get_guild_tts_defaults(guild_id)
            data = await self._maybe_await(data)
            return self._coerce_setting_bool((data or {}).get(public_key), default)
        except Exception as e:
            print(f"[tts_voice] Erro ao ler {public_key} da guild {guild_id}: {e}")
            return default

    def _get_voice_client_for_guild(self, guild: discord.Guild | None) -> Optional[discord.VoiceClient]:
        if guild is None:
            return None

        for vc in self.bot.voice_clients:
            try:
                if vc.guild and vc.guild.id == guild.id:
                    return vc
            except Exception:
                continue

        return guild.voice_client

    async def _should_block_for_voice_bot(self, guild: discord.Guild, voice_channel) -> bool:
        # Legacy toggle removed: nunca mais bloquear o TTS por presença de outro bot na call.
        return False

    def _music_player_is_active(self, guild_id: int) -> bool:
        return musica_ativa(getattr(self, "bot", None), guild_id)

    def _music_should_own_voice(
        self,
        guild: discord.Guild | None,
        *,
        confirmed_agent_offline: bool = False,
    ) -> bool:
        if guild is None:
            return False
        blocked = deve_bloquear_voz_tts_local(self.bot, guild.id)
        if not blocked or not confirmed_agent_offline:
            return blocked
        # The music router may keep an obsolete 'agent owns voice' flag after
        # its worker explicitly reported no available device. Only bypass that
        # precise stale claim for this TTS request; never bypass Lavalink or a
        # real music-owned VoiceClient.
        vc = self._get_voice_client_for_guild(guild)
        if cliente_voz_pertence_musica(vc):
            return True
        router = getattr(self.bot, "audio_router", None)
        get_state = getattr(router, "get_state", None)
        if callable(get_state):
            try:
                music_state = get_state(guild.id)
                if str(getattr(music_state, "current_backend", "") or "").lower() == "agent":
                    logger.info(
                        "[tts_voice] ignorando posse remota obsoleta; TTS local liberado | guild=%s",
                        guild.id,
                    )
                    return False
            except Exception:
                pass
        return blocked

    async def _voice_leave_result(self, guild, vc, expected) -> _VoiceLeaveResult:
        # Uma remoção condicional já releu a guilda, mesmo em conflito.
        # Sem par local a leitura serve só para decidir a resposta.
        db = self._get_db()
        if db is None:
            return _VoiceLeaveResult.UNCONFIRMED
        if expected is None:
            try:
                await db.reload_guild_cache(guild.id)
            except Exception:
                return _VoiceLeaveResult.UNCONFIRMED

        # Revalidar também depois da última leitura, pois o gateway pode
        # mostrar uma entrada nova antes de o listener persistir seu UUID.
        # O registro local pode anteceder a primeira presença no gateway.
        # A revogação sobrevive até uma saída comprovada ou nova sessão.
        if (guild.id in self._revoked_voice_restores
                or (guild.id in self._voice_restore_targets and vc is None)):
            return _VoiceLeaveResult.UNCONFIRMED
        if (db.get_tts_voice_session(guild.id) is not None
                or self._get_bot_voice_state_channel(guild) is not None
                or self._voice_client_is_connected(self._get_voice_client_for_guild(guild))):
            return _VoiceLeaveResult.OTHER_SESSION
        return _VoiceLeaveResult.CONFIRMED

    async def _disconnect_and_clear(
        self, guild: discord.Guild, *, command_id: int | None = None,
    ) -> _VoiceLeaveResult | None:
        """Uma reentrega sem nova resposta devolve None."""
        vc = self._get_voice_client_for_guild(guild)
        channel = self._voice_client_channel(vc) or self._get_bot_voice_state_channel(guild)
        channel_id = getattr(channel, "id", None)
        command = None
        retry = None
        if command_id:
            # Os IDs de mensagem e interação do Discord são snowflakes. Um pedido
            # anterior não pode agir sobre uma conexão posterior à última saída.
            previous = self._voice_leave_commands.get(guild.id)
            if previous is not None:
                if command_id < previous.message_id:
                    return None
                if command_id == previous.message_id:
                    retry = previous.retry
                    if retry is None:  # em curso ou já concluído
                        return None
                previous.clear_retry()
            command = _VoiceLeaveCommand(command_id)
            self._voice_leave_commands[guild.id] = command

        # Só uma decisão nova revoga o boot ou a tentativa de reconexão. Uma
        # repetição antiga nunca recebe autoridade sobre o alvo seguinte.
        restoring = None
        expected = retry
        if retry is None:
            restoring = self._voice_restore_reservations.pop(guild.id, None)
            pending = self._pending_voice_exits.get(guild.id)
            binding = self._voice_bindings.get(guild.id)
            revoked = self._revoked_voice_restores.get(guild.id)
            if revoked and revoked.disconnecting:
                return _VoiceLeaveResult.UNCONFIRMED
            if restoring is not None and self._voice_restore_targets.get(guild.id) is restoring:
                # Fixar o cliente antes de esperar a fila. connect() pode
                # terminar inclusive durante o cancelamento do worker.
                revoked = _RevokedVoiceRestore(restoring)
                if channel_id == restoring[0]:
                    revoked.observe(vc, getattr(getattr(guild.me, "voice", None), "session_id", None))
                self._revoked_voice_restores[guild.id] = revoked
            if guild.id not in self._chatbot_temporary_voice_channels:
                expected = (
                    (binding.session if binding else None)
                    or restoring
                    or self._voice_restore_origins.get(guild.id)
                    or (pending.session if pending else None)
                    or (revoked.target if revoked else None)
                    or self._capture_voice_session(guild.id, channel_id)
                )
                if expected is not None:
                    self._voice_restore_origins[guild.id] = expected
                elif vc is not None and self._voice_client_is_connected(vc):
                    # Sem vínculo, um cliente recém-chegado não é alvo do
                    # UUID visto no cache. Preservar também a fila dele.
                    return _VoiceLeaveResult.UNCONFIRMED
        resolved = False
        try:
            if retry and (channel_id != retry[0] or not self._matches_voice_binding(guild, vc, retry)):
                # A desconexão já aconteceu. A reentrega só pode reconciliar o
                # par antigo no banco, sem tocar no cliente ou na fila atual.
                resolved = await self._clear_remembered_voice_channel(guild.id, expected_session=retry)
                return None
            self._voice_disconnecting[guild.id] = vc
            try:
                resolved = await self._disconnect_captured_voice(guild, vc, channel_id, expected, restoring)
            finally:
                if self._voice_disconnecting.get(guild.id) is vc:
                    self._voice_disconnecting.pop(guild.id, None)

            if not resolved:
                return _VoiceLeaveResult.UNCONFIRMED
            return await self._voice_leave_result(guild, vc, expected)
        except asyncio.CancelledError:
            current = self._get_voice_client_for_guild(guild)
            if current is None or current is not vc or not self._voice_client_is_connected(vc):
                # A fila pode ter sido cancelada antes de pedir a saída física.
                # Se o gateway ainda comprova a sessão, o próximo comando precisa
                # desse vínculo, mesmo sem o objeto VoiceClient.
                state = getattr(guild.me, "voice", None)
                binding = self._voice_bindings.get(guild.id)
                if (binding and binding.session == expected and binding.gateway_id
                        and binding.gateway_id == getattr(state, "session_id", None)
                        and getattr(getattr(state, "channel", None), "id", None) == expected[0]):
                    if current is None:
                        binding.client = None
                else:
                    self._release_voice_binding(guild.id, expected, uncertain=True)
            raise
        finally:
            if (not resolved and expected is not None and command is not None
                    and self._voice_leave_commands.get(guild.id) is command):
                command.retry = expected
                command.expiry = asyncio.get_running_loop().call_later(
                    _VOICE_LEAVE_RETRY_SECONDS, command.clear_retry,
                )

    async def _disconnect_captured_voice(self, guild, vc, channel_id, expected, restoring) -> bool | None:
        """Retornar a confirmação do banco ou None se a conexão continuar ativa."""
        gateway_id = getattr(getattr(guild.me, "voice", None), "session_id", None)
        had_presence = self._get_bot_voice_state_channel(guild) is not None
        revoked = self._revoked_voice_restores.get(guild.id)

        def still_current(*, gateway=False):
            current = self._get_voice_client_for_guild(guild)
            if current is not vc and not (gateway and current is None):
                return False
            state = getattr(guild.me, "voice", None)
            channel = getattr(state, "channel", None)
            if channel is not None and (channel.id != channel_id or getattr(state, "session_id", None) != gateway_id):
                return False
            if getattr(self._voice_client_channel(current) or channel, "id", None) != channel_id:
                return False
            if revoked and expected == revoked.target and guild.id not in self._voice_bindings:
                if (self._revoked_voice_restores.get(guild.id) is not revoked
                        or not revoked.matches(channel_id, current, gateway_id)):
                    return False
                if gateway or current is None:
                    return bool(gateway_id) and gateway_id == revoked.gateway_id
                return revoked.client is not None and revoked.client() is current and revoked.matches(
                    channel_id, current, getattr(current, "session_id", None),
                )
            if gateway:
                binding = self._voice_bindings.get(guild.id)
                if not gateway_id or binding is None or binding.gateway_id != gateway_id:
                    return False
            if expected and expected[1]:
                return self._matches_voice_binding(guild, current, expected)
            return vc is not None and self._capture_voice_session(guild.id, channel_id) == expected

        self._mark_manual_voice_disconnect(guild.id, seconds=60.0)
        self._suppress_runtime_voice_restore(guild.id, seconds=60.0)
        self._cancel_runtime_voice_restore(guild.id, allow_late_return=True)
        self._remember_expected_voice_channel(guild.id, None)
        await self._clear_queue_only(guild, stop_playback=not self._music_player_is_active(guild.id))
        if self._music_player_is_active(guild.id):
            print(f"[tts_voice] desconexão do TTS ignorada | player de música ativo | guild={guild.id}")
            return None
        if revoked is not None and revoked.target is restoring:
            # A ausência de confirmação física não autoriza o próximo boot
            # a refazer a entrada. Só o par capturado pode ser removido.
            await self._finish_revoked_restore(guild, restoring, vc)
            cleared = await self._clear_remembered_voice_channel(guild.id, expected_session=expected)
            if cleared and expected != restoring:
                # O listener já criou o UUID local, mas a publicação pode
                # ter falhado antes de substituir o par da restauração.
                db = self._get_db()
                if db is not None and db.get_tts_voice_session(guild.id) == restoring:
                    self._voice_restore_origins[guild.id] = restoring
                    cleared = await self._clear_remembered_voice_channel(guild.id, expected_session=restoring)
            return cleared
        disconnected = False
        if still_current():
            self._last_announced_author_by_guild.pop(int(guild.id), None)
        if vc and still_current() and self._voice_client_is_connected(vc):
            try:
                if self._voice_client_is_playing(vc):
                    stopper = getattr(vc, "stop", None)
                    if callable(stopper):
                        result = stopper()
                        if asyncio.iscoroutine(result):
                            await result
            except Exception:
                pass
            try:
                if still_current():
                    await vc.disconnect(force=False)
                    disconnected = True
            except Exception as e:
                print(f"[tts_voice] erro ao desconectar guild {guild.id}: {e}")
        if not disconnected and self._get_bot_voice_state_channel(guild) is not None:
            # O cliente pode ter desaparecido ao cancelar a fila. Nunca usar
            # apenas o canal ou o ID de um cliente já desconectado como prova.
            if not still_current(gateway=True):
                return None
            await self._clear_ghost_voice_state(guild, reason="disconnect_and_clear")
        if not disconnected and (self._get_bot_voice_state_channel(guild) is not None
                                 or (still_current() and self._voice_client_is_connected(vc))):
            return None
        if revoked and had_presence:
            self._release_revoked_restore(guild, revoked)
        return await self._clear_remembered_voice_channel(guild.id, expected_session=expected)

    async def _disconnect_if_blocked(self, guild: discord.Guild):
        await self._disconnect_and_clear(guild)

    def _voice_channel_has_only_bots_or_is_empty(self, voice_channel) -> bool:
        if voice_channel is None:
            return True
        members = list(getattr(voice_channel, "members", []))
        return not any(not m.bot for m in members)

    async def _disconnect_if_alone_or_only_bots(self, guild: discord.Guild):
        vc = self._get_voice_client_for_guild(guild)
        channel = self._voice_client_channel(vc)
        if channel is None or not self._voice_client_is_connected(vc):
            return
        expected = self._capture_voice_session(guild.id, channel.id)
        auto_leave_enabled = await self._get_guild_toggle_value(
            guild.id,
            public_key="auto_leave",
            raw_key="auto_leave_enabled",
            default=True,
        )
        if not auto_leave_enabled:
            return

        if vc is not self._get_voice_client_for_guild(guild):
            return

        only_bots_or_empty = self._voice_channel_has_only_bots_or_is_empty(channel)

        if await atualizar_ocupacao_ou_agendar_idle(
            self.bot,
            guild.id,
            auto_leave_enabled=True,
            apenas_bots_ou_vazio=only_bots_or_empty,
        ):
            if only_bots_or_empty:
                print(f"[tts_voice] auto-leave adiado | sessão de música em contagem AFK | guild={guild.id}")
            return

        if self._music_player_is_active(guild.id):
            if only_bots_or_empty:
                await agendar_idle_musica(self.bot, guild.id)
                print(f"[tts_voice] auto-leave adiado | player de música ativo em contagem AFK | guild={guild.id}")
            return

        if only_bots_or_empty:
            # TTS puro: não sai mais imediatamente. Dá 2s para estabilizar voice
            # state/reconexões rápidas e só então confirma se ainda está sozinho.
            await asyncio.sleep(2.0)
            auto_leave_enabled = await self._get_guild_toggle_value(
                guild.id,
                public_key="auto_leave",
                raw_key="auto_leave_enabled",
                default=True,
            )
            if not auto_leave_enabled:
                return
            if (vc is not self._get_voice_client_for_guild(guild)
                    or not self._voice_client_is_connected(vc)
                    or getattr(self._voice_client_channel(vc), "id", None) != channel.id
                    or self._capture_voice_session(guild.id, channel.id) != expected
                    or (expected and expected[1] and not self._matches_voice_binding(guild, vc, expected))):
                return
            if self._music_player_is_active(guild.id):
                return
            if not self._voice_channel_has_only_bots_or_is_empty(self._voice_client_channel(vc)):
                return
            print(f"[tts_voice] saindo da call | sozinho ou só com bots | guild={guild.id} channel={getattr(self._voice_client_channel(vc), 'id', None)}")
            await self._disconnect_and_clear(guild)

    def _release_revoked_restore(self, guild, revoked) -> None:
        # disconnect() pode retirar o cliente do registro sem que o gateway
        # tenha confirmado a saída. Nesse caso ainda precisamos da identidade.
        if (self._revoked_voice_restores.get(guild.id) is revoked
                and self._get_bot_voice_state_channel(guild) is None
                and not self._voice_client_is_connected(self._get_voice_client_for_guild(guild))):
            self._revoked_voice_restores.pop(guild.id)

    async def _finish_revoked_restore(self, guild, target, client) -> None:
        revoked = self._revoked_voice_restores.get(guild.id)
        if (not revoked or revoked.target is not target or revoked.disconnect_started
                or client is None or guild.id in self._voice_restore_reservations
                or guild.id in self._chatbot_temporary_voice_channels
                or self._music_player_is_active(guild.id)):
            return
        state = getattr(guild.me, "voice", None)
        current = self._get_voice_client_for_guild(guild)
        channel_id = getattr(getattr(state, "channel", None), "id", None)
        gateway_id = getattr(state, "session_id", None)
        revoked.observe(client)
        if current is not client:
            # Se o cliente ainda não era visível ao revogar, só agora podemos
            # distinguir a chegada de outro cliente no mesmo canal.
            arrival = self._voice_restore_arrivals.get(guild.id)
            if (arrival and arrival[0] is current and arrival[1] == gateway_id
                    and not revoked.matches(channel_id, current, gateway_id)
                    and self._voice_client_is_connected(current)
                    and getattr(current, "session_id", None) == gateway_id
                    and getattr(self._voice_client_channel(current), "id", None) == channel_id == target[0]):
                self._revoked_voice_restores.pop(guild.id)
                self._remember_expected_voice_channel(guild.id, channel_id)
                self._clear_manual_voice_disconnect(guild.id)
                await self._set_remembered_voice_channel(
                    guild.id, channel_id, current, voice_state=state, only_if_absent=True,
                )
            return
        client_gateway = getattr(client, "session_id", None)
        if (not self._voice_client_is_connected(client)
                or (revoked.client is not None and revoked.client() is not client)
                or not revoked.matches(getattr(self._voice_client_channel(client), "id", None), client, client_gateway)
                or (state is not None and (channel_id != target[0] or gateway_id != client_gateway))):
            return
        # O comando e o retorno de connect() podem chegar aqui em qualquer
        # ordem. Reservar uma única tentativa antes de aguardar o Discord.
        revoked.observe(client, gateway_id)
        revoked.disconnect_started = True
        revoked.disconnecting = True
        try:
            await client.disconnect(force=False)
        except Exception as exc:
            print(f"[tts_voice] falha ao encerrar restauração revogada | guild={guild.id} error={exc}")
        finally:
            revoked.disconnecting = False
            # Sem presença anterior, me.voice=None pode significar que o
            # primeiro evento do gateway ainda nem chegou ao cog.
            if channel_id is not None:
                self._release_revoked_restore(guild, revoked)

    async def _ensure_connected(
        self,
        guild: discord.Guild,
        voice_channel,
        *,
        report_failure: bool = False,
        notify_owner_on_failure: bool | None = None,
        failure_context: str = "entrada na call",
        defer_post_connect: bool = False,
        tts_music_worker_unavailable: bool = False,
        chatbot_target_user_id: int | None = None,
        chatbot_before_effect: Callable[[], Awaitable[None]] | None = None,
        only_if_disconnected: bool = False,
        restore_session: tuple[int, str | None] | None = None,
        explicit_join: bool = False,
    ) -> Optional[discord.VoiceClient]:
        # Compatibilidade com callers anteriores ao sistema de incidentes.
        # O worker de áudio vive em outro módulo e uma troca unilateral do nome
        # deste keyword quebra somente o auto-join (o comando _join continua
        # funcionando), portanto mantenha o alias até todos os callers antigos
        # deixarem de existir. O nome canônico novo é report_failure.
        if notify_owner_on_failure is not None:
            report_failure = bool(report_failure or notify_owner_on_failure)
        if voice_channel is None:
            print(f"[tts_voice] _ensure_connected recebeu canal None | guild={guild.id}")
            if report_failure:
                self._schedule_voice_failure_report(
                    guild,
                    voice_channel,
                    reason="canal de voz ausente antes da conexão",
                    context=failure_context,
                )
            return None

        precheck_reason = self._diagnose_voice_connect_precheck(guild, voice_channel)
        if precheck_reason:
            print(f"[tts_voice] pré-checagem bloqueou conexão | guild={guild.id} channel={getattr(voice_channel, 'id', None)} reason={precheck_reason}")
            if report_failure:
                self._schedule_voice_failure_report(
                    guild,
                    voice_channel,
                    reason=precheck_reason,
                    context=failure_context,
                )
            return None

        if self._music_should_own_voice(
            guild, confirmed_agent_offline=tts_music_worker_unavailable
        ):
            print(f"[tts_voice] conexão local do TTS ignorada | player de música controlando voz | guild={guild.id}")
            return None

        async def _desired_self_deaf() -> bool:
            try:
                return bool(await self._voice_should_self_deaf(guild.id))
            except Exception:
                return True

        async def _ensure_expected_voice_state(still_current) -> None:
            if chatbot_target_user_id is not None:
                # Uma entrada aprovada não altera uma sessão que já estava
                # conectada; a conexão nova recebe self_deaf no handshake.
                return
            should_self_deaf = await _desired_self_deaf()
            last_error = None
            for _ in range(3):
                if not still_current():
                    return
                try:
                    me = getattr(guild, "me", None)
                    me_voice = getattr(me, "voice", None)
                    target_channel = getattr(me_voice, "channel", None) or voice_channel
                    current_self_deaf = bool(getattr(me_voice, "self_deaf", False)) if me_voice else None
                    if me_voice and current_self_deaf == should_self_deaf:
                        return
                    await guild.change_voice_state(channel=target_channel, self_deaf=should_self_deaf)
                    await asyncio.sleep(0.35)
                    me = getattr(guild, "me", None)
                    me_voice = getattr(me, "voice", None)
                    current_self_deaf = bool(getattr(me_voice, "self_deaf", False)) if me_voice else None
                    if me_voice and current_self_deaf == should_self_deaf:
                        return
                except Exception as e:
                    last_error = e
                    await asyncio.sleep(0.35)
            if last_error is not None:
                print(
                    f"[tts_voice] falha ao aplicar estado de voz | guild={guild.id} channel={getattr(voice_channel, 'id', None)} self_deaf={should_self_deaf} error={last_error}"
                )

        async def _build_connect_kwargs() -> dict:
            should_self_deaf = await _desired_self_deaf()
            # Existe apenas um dono de reconexão por guild: este cog, protegido
            # por _voice_connect_locks. Se o loop interno do discord.py também
            # ficar ativo, uma tentativa antiga pode encerrar uma sessão nova
            # cerca de 30 s depois e iniciar um ciclo de desconexões forçadas.
            return {"self_deaf": should_self_deaf, "reconnect": False}

        def _revoked_client(client) -> bool:
            revoked = getattr(self, "_revoked_voice_restores", {}).get(guild.id)
            if revoked is None or client is None:
                return False
            channel_id = getattr(self._voice_client_channel(client), "id", None)
            gateway_id = getattr(client, "session_id", None)
            if gateway_id and revoked.matches(channel_id, client, gateway_id):
                return True
            state = getattr(guild.me, "voice", None)
            if getattr(getattr(state, "channel", None), "id", None) == channel_id:
                gateway_id = getattr(state, "session_id", None) or gateway_id
            return revoked.matches(channel_id, client, gateway_id)

        def _gateway_agrees(client) -> bool:
            # O cache pode chegar depois do cliente. Uma divergência visível,
            # porém, impede confirmar ou desconectar a sessão em uso.
            state = getattr(getattr(guild, "me", None), "voice", None)
            channel_id = getattr(getattr(state, "channel", None), "id", None)
            state_id = getattr(state, "session_id", None)
            client_id = getattr(client, "session_id", None)
            return ((channel_id is None or channel_id == voice_channel.id)
                    and (not state_id or not client_id or state_id == client_id))

        async def _confirm_connection(client, *, pending=None, rejoining=False) -> bool:
            gateway_id = getattr(client, "session_id", None)

            def still_current():
                return ((restore_session is None or self._owns_voice_restore(guild.id, restore_session))
                        and self._get_voice_client_for_guild(guild) is client
                        and not _revoked_client(client)
                        and _gateway_agrees(client)
                        and self._voice_client_is_connected(client)
                        and getattr(getattr(client, "channel", None), "id", None) == voice_channel.id
                        and (not gateway_id or getattr(client, "session_id", None) == gateway_id)
                        and (pending is None or pending.get(guild.id) is client))

            if not still_current():
                return False
            await _ensure_expected_voice_state(still_current)
            if not still_current():
                return False
            kwargs = {"expected_session": restore_session} if restore_session is not None else {}
            if rejoining:
                kwargs["only_if_absent"] = True
            await self._set_remembered_voice_channel(guild.id, voice_channel.id, client, **kwargs)
            # A confirmação pode ocorrer em outro comando se o banco perdeu
            # a resposta. O cliente sozinho não comprova a publicação do par.
            binding = getattr(self, "_voice_bindings", {}).get(guild.id)
            if rejoining or (binding and binding.only_if_absent and binding.client is client):
                if (not binding or binding.client is not client or binding.retry
                        or self._get_db().get_tts_voice_session(guild.id) != binding.session):
                    return False
            return still_current()

        def _voice_slot_taken() -> bool:
            return (self._get_bot_voice_state_channel(guild) is not None
                    or self._get_voice_client_for_guild(guild) is not None)

        lock = self._get_voice_connect_lock(guild.id)

        @contextlib.asynccontextmanager
        async def _connection_turn():
            # A restauração reserva a vaga imediatamente antes de connect().
            # Os demais usuários continuam serializados e aguardam a
            # tentativa em andamento sem bloquear a trava durante a espera.
            if restore_session is not None:
                yield
                return
            while True:
                async with lock:
                    finished = getattr(self, "_voice_restore_finished", {}).get(guild.id)
                    if finished is None:
                        yield
                        return
                await finished.wait()

        async with _connection_turn():
            if restore_session is not None and (
                _voice_slot_taken() or not await self._voice_restore_is_current(guild.id, restore_session)
                or _voice_slot_taken()
            ):
                return None
            if only_if_disconnected and _voice_slot_taken():
                return None

            def _check_chatbot_destination() -> None:
                if chatbot_target_user_id is None:
                    return
                _guild, _channel, error = self._chatbot_voice_precheck(
                    guild_id=guild.id, user_id=chatbot_target_user_id,
                    channel_id=voice_channel.id,
                )
                if error:
                    raise ChatbotVoiceActionBlocked(error)

            if chatbot_before_effect is not None:
                await chatbot_before_effect()
            _check_chatbot_destination()
            vc = self._get_voice_client_for_guild(guild)
            if _revoked_client(vc):
                return None
            if (self._voice_client_is_connected(vc)
                    and getattr(getattr(vc, "channel", None), "id", None) == voice_channel.id
                    and not _gateway_agrees(vc)):
                return None
            temporary = getattr(self, "_chatbot_temporary_voice_channels", None)
            if temporary is None:
                temporary = self._chatbot_temporary_voice_channels = {}
            if chatbot_target_user_id is None:
                # Um comando normal de TTS pode assumir e lembrar a sessão.
                temporary.pop(guild.id, None)
            elif not self._voice_client_is_connected(vc):
                temporary[guild.id] = int(voice_channel.id)
            if self._is_voice_client_stale(guild, vc):
                await self._recover_stale_voice_client(guild, reason="ensure_connected")
                vc = self._get_voice_client_for_guild(guild)
            if self._voice_client_owned_by_music(vc):
                if self._music_should_own_voice(
                    guild, confirmed_agent_offline=tts_music_worker_unavailable
                ):
                    print(f"[tts_voice] conexão TTS ignorada | player de música ativo | guild={guild.id}")
                    return None
                # Cliente musical parado/órfão: force a limpeza para o TTS local não ficar
                # bloqueado depois de uma falha de música/TTS.
                with contextlib.suppress(Exception):
                    await vc.disconnect(force=True)
                vc = None
            if self._music_should_own_voice(
                guild, confirmed_agent_offline=tts_music_worker_unavailable
            ):
                print(f"[tts_voice] conexão local do TTS ignorada | música aguardando conexão | guild={guild.id}")
                return None

            is_receive_client = bool(vc and hasattr(vc, "listen") and hasattr(vc, "is_listening"))

            if vc and self._voice_client_is_connected(vc) and self._voice_client_channel(vc) and self._voice_client_channel(vc).id == voice_channel.id:
                if not is_receive_client:
                    if not await _confirm_connection(vc):
                        return None
                    self._remember_expected_voice_channel(guild.id, getattr(voice_channel, "id", None))
                    self._runtime_voice_restore_failures[guild.id] = 0
                    self._runtime_voice_restore_next_allowed_at[guild.id] = 0.0
                    self._cancel_runtime_voice_restore(guild.id)
                    self._clear_manual_voice_disconnect(guild.id)
                    self._schedule_voice_incident_recovery(guild, voice_channel, context="conexão de voz já estava saudável")
                    return vc
                try:
                    if self._voice_client_is_playing_or_paused(vc):
                        if not await _confirm_connection(vc):
                            return None
                        self._schedule_voice_incident_recovery(guild, voice_channel, context="cliente de voz ativo confirmou sessão saudável")
                        return vc
                except Exception:
                    pass
                try:
                    await vc.disconnect(force=True)
                except Exception:
                    pass
                vc = None

            async def _fresh_connect() -> Optional[discord.VoiceClient]:
                connect_kwargs = await _build_connect_kwargs()
                if chatbot_before_effect is not None:
                    await chatbot_before_effect()
                _check_chatbot_destination()
                if only_if_disconnected:
                    if _voice_slot_taken() or self._music_should_own_voice(guild):
                        return None
                    connect_kwargs["timeout"] = 5.0
                if restore_session is not None:
                    async with lock:
                        if (not self._owns_voice_restore(guild.id, restore_session)
                                or guild.id in self._voice_restore_targets or _voice_slot_taken()
                                or self._music_should_own_voice(guild)):
                            return None
                        self._voice_restore_targets[guild.id] = restore_session
                        self._voice_restore_finished[guild.id] = finished
                # No timeout, a saída pode revogar uma restauração cujo
                # cliente já foi removido do registro pelo Discord.
                rejoin = None
                if explicit_join and restore_session is None and not _voice_slot_taken():
                    previous = self._revoked_voice_restores.get(guild.id)
                    if previous and previous.target[0] == voice_channel.id:
                        rejoin = previous
                        rejoin.joining = True
                try:
                    new_vc = await voice_channel.connect(**connect_kwargs)
                except asyncio.CancelledError:
                    if only_if_disconnected:
                        # discord.py can leave the VoiceClient registered after a cancelled handshake.
                        partial = self._get_voice_client_for_guild(guild)
                        if partial is not None and self._voice_client_channel(partial) == voice_channel:
                            with contextlib.suppress(Exception):
                                await partial.disconnect(force=True)
                    raise
                finally:
                    if rejoin:
                        rejoin.joining = False
                if restore_session is not None and not self._owns_voice_restore(guild.id, restore_session):
                    await self._finish_revoked_restore(guild, restore_session, new_vc)
                    return None
                if self._get_voice_client_for_guild(guild) is not new_vc:
                    return None
                if rejoin:
                    state = getattr(guild.me, "voice", None)
                    sid = getattr(new_vc, "session_id", None)
                    if (self._revoked_voice_restores.get(guild.id) is not rejoin
                            or not self._voice_client_is_connected(new_vc)
                            or not _voice_identity_matches(new_vc, voice_channel.id, sid)
                            or not _voice_identity_matches(state, voice_channel.id, sid)
                            or ((rejoin.client or rejoin.gateway_id)
                                and rejoin.matches(voice_channel.id, new_vc, sid))):
                        return None
                    # O listener pode chegar durante a consulta de self_deaf.
                    # Ambos os caminhos precisam exigir que o registro esteja livre.
                    self._reserve_voice_binding(
                        guild.id, voice_channel.id, new_vc, sid, only_if_absent=True,
                    )
                    self._revoked_voice_restores.pop(guild.id)
                self._remember_expected_voice_channel(guild.id, getattr(voice_channel, "id", None))
                self._runtime_voice_restore_failures[guild.id] = 0
                self._runtime_voice_restore_next_allowed_at[guild.id] = 0.0
                self._cancel_runtime_voice_restore(guild.id)
                self._clear_manual_voice_disconnect(guild.id)
                print(f"[tts_voice] Conectado no canal {voice_channel.id} na guild {guild.id}")

                async def _complete_post_connect() -> bool:
                    pending = getattr(self, "_voice_post_connect_pending", None)
                    try:
                        settle_delay = (
                            max(
                                0.0,
                                float(getattr(config, "TTS_POST_CONNECT_SETTLE_DELAY_SECONDS", 0.12) or 0.0),
                            )
                            if defer_enabled
                            else 0.0
                        )
                        if settle_delay:
                            await asyncio.sleep(settle_delay)
                        if not await _confirm_connection(new_vc, pending=pending, rejoining=bool(rejoin)):
                            return False
                        self._schedule_voice_incident_recovery(
                            guild,
                            voice_channel,
                            context="nova conexão de voz concluída",
                        )
                        return True
                    finally:
                        if isinstance(pending, dict) and pending.get(guild.id) is new_vc:
                            pending.pop(guild.id, None)

                defer_enabled = bool(
                    defer_post_connect
                    and getattr(config, "TTS_DEFER_POST_CONNECT_MAINTENANCE_ENABLED", True)
                )
                pending = getattr(self, "_voice_post_connect_pending", None)
                if not isinstance(pending, dict):
                    pending = {}
                    setattr(self, "_voice_post_connect_pending", pending)
                pending[guild.id] = new_vc
                if defer_enabled:

                    async def _complete_safely() -> None:
                        try:
                            await _complete_post_connect()
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            logger.exception(
                                "[tts_voice] pós-conexão em background falhou | guild=%s channel=%s",
                                guild.id,
                                getattr(voice_channel, "id", None),
                            )

                    task = self._schedule_tts_background(_complete_safely())
                    if task is None:
                        await _complete_post_connect()
                elif not await _complete_post_connect():
                    return None
                return new_vc

            if restore_session is not None:
                # Só a rotina de restauração decide se cabe nova tentativa.
                # A recuperação normal por move_to poderia mover outra sessão.
                finished = asyncio.Event()
                try:
                    return await _fresh_connect()
                finally:
                    if self._voice_restore_finished.get(guild.id) is finished:
                        self._voice_restore_finished.pop(guild.id)
                        self._voice_restore_targets.pop(guild.id)
                        self._voice_restore_arrivals.pop(guild.id, None)
                    finished.set()

            try:
                if vc and self._voice_client_is_connected(vc):
                    if is_receive_client:
                        try:
                            await vc.disconnect(force=True)
                        except Exception:
                            pass
                        return await _fresh_connect()
                    try:
                        await vc.move_to(voice_channel)
                        if not await _confirm_connection(vc):
                            return None
                        self._remember_expected_voice_channel(guild.id, getattr(voice_channel, "id", None))
                        self._runtime_voice_restore_failures[guild.id] = 0
                        self._runtime_voice_restore_next_allowed_at[guild.id] = 0.0
                        self._cancel_runtime_voice_restore(guild.id)
                        self._clear_manual_voice_disconnect(guild.id)
                        print(f"[tts_voice] Movido para canal {voice_channel.id} na guild {guild.id}")
                        self._schedule_voice_incident_recovery(guild, voice_channel, context="movimentação de voz concluída")
                        return vc
                    except Exception as move_err:
                        msg = str(move_err).lower()
                        if "closing transport" in msg or "not connected to voice" in msg:
                            try:
                                await vc.disconnect(force=True)
                            except Exception:
                                pass
                            return await _fresh_connect()
                        raise

                return await _fresh_connect()

            except Exception as e:
                if only_if_disconnected:
                    logger.debug("Entrada de voz do lobby indisponível | guild=%s", guild.id, exc_info=True)
                    return None
                if chatbot_target_user_id is not None:
                    if isinstance(e, (ChatbotVoiceActionBlocked, ValueError)):
                        raise
                    # A ação aprovada não move nem repete conexões que ficaram
                    # ambíguas; o controlador de ações reportará a falha.
                    return None
                msg = str(e).lower()
                current_vc = self._get_voice_client_for_guild(guild)
                if self._voice_client_owned_by_music(current_vc):
                    print(f"[tts_voice] conexão TTS ignorada após already-connected | player de música ativo | guild={guild.id}")
                    return None

                if "already connected" in msg and current_vc and self._voice_client_is_connected(current_vc):
                    if self._voice_client_channel(current_vc) and self._voice_client_channel(current_vc).id == voice_channel.id:
                        if not await _confirm_connection(current_vc):
                            return None
                        self._remember_expected_voice_channel(guild.id, getattr(voice_channel, "id", None))
                        self._runtime_voice_restore_failures[guild.id] = 0
                        self._runtime_voice_restore_next_allowed_at[guild.id] = 0.0
                        self._cancel_runtime_voice_restore(guild.id)
                        self._clear_manual_voice_disconnect(guild.id)
                        self._schedule_voice_incident_recovery(guild, voice_channel, context="estado already-connected confirmado como saudável")
                        return current_vc
                    try:
                        await current_vc.move_to(voice_channel)
                        if not await _confirm_connection(current_vc):
                            return None
                        self._remember_expected_voice_channel(guild.id, getattr(voice_channel, "id", None))
                        self._runtime_voice_restore_failures[guild.id] = 0
                        self._runtime_voice_restore_next_allowed_at[guild.id] = 0.0
                        self._cancel_runtime_voice_restore(guild.id)
                        self._clear_manual_voice_disconnect(guild.id)
                        print(f"[tts_voice] Movido para canal {voice_channel.id} na guild {guild.id}")
                        self._schedule_voice_incident_recovery(guild, voice_channel, context="recuperação por move_to concluída")
                        return current_vc
                    except Exception:
                        pass

                if "closing transport" in msg or "not connected to voice" in msg:
                    try:
                        if current_vc:
                            await current_vc.disconnect(force=True)
                    except Exception:
                        pass
                    try:
                        return await _fresh_connect()
                    except Exception as retry_err:
                        print(f"[tts_voice] Erro ao reconectar na guild {guild.id}: {retry_err}")
                        if report_failure:
                            self._schedule_voice_failure_report(
                                guild,
                                voice_channel,
                                reason=self._classify_voice_connect_exception(retry_err),
                                exc=retry_err,
                                context=failure_context,
                            )
                        return None

                print(f"[tts_voice] Erro ao conectar na guild {guild.id}: {e}")
                if report_failure:
                    self._schedule_voice_failure_report(
                        guild,
                        voice_channel,
                        reason=self._classify_voice_connect_exception(e),
                        exc=e,
                        context=failure_context,
                    )
                return None

    def _chunk_lines(self, lines: list[str], max_chars: int = 3500) -> list[str]:
        chunks, current, size = [], [], 0
        for line in lines:
            extra = len(line) + 1
            if current and size + extra > max_chars:
                chunks.append("\n".join(current))
                current, size = [line], extra
            else:
                current.append(line)
                size += extra
        if current:
            chunks.append("\n".join(current))
        return chunks

    async def _send_list_embeds(self, interaction: discord.Interaction, *, title: str, lines: list[str], footer: str):
        chunks = self._chunk_lines(lines)
        if not chunks:
            await self._respond(interaction, embed=self._make_embed(title, "Nenhum item encontrado.", ok=False), ephemeral=True)
            return
        for index, chunk in enumerate(chunks, start=1):
            embed = discord.Embed(title=title if len(chunks) == 1 else f"{title} ({index}/{len(chunks)})", description=f"```{chunk}```", color=discord.Color.blurple())
            embed.set_footer(text=footer)
            await self._respond(interaction, embed=embed, ephemeral=True)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        message_id = int(getattr(message, "id", 0) or 0)
        if not message_id:
            return await self._process_tts_message(message)
        if not hasattr(self, "_tts_entry_seen"):
            self._tts_entry_seen = OrderedDict()
            self._tts_message_tasks = {}
        now = time.monotonic()
        seen = self._tts_entry_seen
        while seen:
            oldest, when = next(iter(seen.items()))
            if when >= now - 30.0 and len(seen) <= 4096:
                break
            seen.pop(oldest, None)
        if message_id in seen:
            return
        existing = self._tts_message_tasks.get(message_id)
        if existing is not None:
            return await asyncio.shield(existing)
        # No await between lookup and reservation, so both Discord entry paths
        # share one decision while keeping the existing antibot/role checks.
        task = asyncio.create_task(self._process_tts_message(message))
        self._tts_message_tasks[message_id] = task
        def done(finished):
            if self._tts_message_tasks.get(message_id) is finished:
                self._tts_message_tasks.pop(message_id, None)
            if not finished.cancelled() and finished.exception() is None:
                seen[message_id] = time.monotonic()
        task.add_done_callback(done)
        return await asyncio.shield(task)

    async def _process_tts_message(self, message: discord.Message):
        received_at_monotonic = time.monotonic()
        gate = await analisar_mensagem_para_tts(self, message)

        if gate.should_dispatch_prefix_command:
            self._record_tts_message_gate(message, gate.reason or "prefix_command", matched=True)
            if self._was_tts_message_seen(message.id):
                return
            self._mark_tts_message_seen(message.id)
            if await dispatch_prefix_control_command(self, message, gate.prefix_command):
                return

        if not gate.should_process_tts:
            # Mensagem comum continua silenciosa, mas o health passa a mostrar
            # o último motivo de gate. Isso evita outro caso de queue_enqueued=0
            # sem pista nenhuma.
            self._record_tts_message_gate(message, gate.reason or "ignored", matched=False)
            if gate.reason in {"tts_disabled", "tts_guild_disabled", "teto_disabled"}:
                await self._notify_tts_gate_failure(message, gate, gate.reason)
            return

        remember_help_category(getattr(self, "bot", None), message, "voice")
        guild_defaults = gate.guild_defaults
        forced_engine = str(gate.forced_engine or "")
        active_prefix = str(gate.active_prefix or "")
        self._record_tts_message_gate(message, gate.reason or "tts_prefix_matched", matched=True)

        if isinstance(message.author, discord.Member) and self._member_has_ignored_tts_role(message.author, guild_defaults=guild_defaults):
            self._record_tts_message_gate(message, "ignored_role", matched=False)
            logger.info(
                "[tts_voice] mensagem ignorada por cargo sem TTS | guild=%s channel=%s user=%s",
                getattr(message.guild, "id", None),
                getattr(message.channel, "id", None),
                getattr(message.author, "id", None),
            )
            await self._notify_tts_gate_failure(message, gate, "ignored_role")
            return

        if self._was_tts_message_seen(message.id):
            return
        self._mark_tts_message_seen(message.id)

        author_voice = getattr(message.author, "voice", None)
        voice_channel = getattr(author_voice, "channel", None)
        bot_voice = getattr(getattr(message.guild, "me", None), "voice", None)
        existing_voice_only = voice_channel is None and guild_defaults.get("voice_required", True) is False
        if existing_voice_only:
            voice_channel = getattr(bot_voice, "channel", None)

        if alvo_ignorado_tts(guild_defaults, message.author, message.channel, voice_channel):
            self._record_tts_message_gate(message, "ignored_target", matched=False)
            await self._notify_tts_gate_failure(message, gate, "ignored_target")
            return

        if voice_channel is None:
            reason = "bot_not_in_voice" if existing_voice_only else "author_not_in_voice"
            self._record_tts_message_gate(message, reason, matched=False)
            logger.info(
                "[tts_voice] mensagem TTS ignorada | guild=%s channel=%s user=%s reason=%s",
                getattr(message.guild, "id", None),
                getattr(message.channel, "id", None),
                getattr(message.author, "id", None),
                reason,
            )
            await self._notify_tts_gate_failure(message, gate, reason)
            return

        if existing_voice_only:
            permissions = voice_channel.permissions_for(message.author)
            if not (permissions.view_channel and permissions.connect):
                self._record_tts_message_gate(message, "author_voice_access_denied", matched=False)
                await self._notify_tts_gate_failure(message, gate, "author_voice_access_denied")
                return

        if getattr(getattr(bot_voice, "channel", None), "id", None) == voice_channel.id:
            if getattr(bot_voice, "mute", False):
                self._record_tts_message_gate(message, "bot_muted", matched=False)
                await self._notify_tts_gate_failure(message, gate, "bot_muted")
                return
            if getattr(bot_voice, "suppress", False):
                self._record_tts_message_gate(message, "bot_suppressed", matched=False)
                await self._notify_tts_gate_failure(message, gate, "bot_suppressed")
                return

        access_failure = diagnose_voice_access(message.guild, voice_channel)
        if access_failure is not None:
            reason_code, _ = access_failure
            self._record_tts_message_gate(message, reason_code, matched=False)
            await self._notify_tts_gate_failure(message, gate, reason_code)
            return

        logger.info(
            "[tts_voice] mensagem TTS recebida | guild=%s text_channel=%s voice_channel=%s user=%s prefix=%r forced_engine=%s reason=%s",
            getattr(message.guild, "id", None),
            getattr(message.channel, "id", None),
            getattr(voice_channel, "id", None),
            getattr(message.author, "id", None),
            active_prefix,
            forced_engine or "default",
            gate.reason,
        )

        dispatch_result = await despachar_mensagem_tts(
            self,
            message,
            guild_defaults=guild_defaults,
            active_prefix=active_prefix,
            forced_engine=forced_engine,
            received_at_monotonic=received_at_monotonic,
            voice_channel=voice_channel,
            existing_voice_only=existing_voice_only,
        )
        payload = dispatch_result.payload
        if payload is None:
            self._record_tts_message_gate(message, "payload_empty", matched=False)
            logger.info(
                "[tts_voice] mensagem TTS não virou payload | guild=%s channel=%s user=%s reason=%s",
                getattr(message.guild, "id", None),
                getattr(message.channel, "id", None),
                getattr(message.author, "id", None),
                gate.reason,
            )
            return

        if dispatch_result.enqueued:
            logger.info(
                "[tts_voice] TTS enfileirado | guild=%s voice_channel=%s user=%s engine=%s dropped=%s deduplicated=%s dispatch_ms=%.1f",
                getattr(message.guild, "id", None),
                getattr(payload.queue_item, "channel_id", None),
                getattr(message.author, "id", None),
                getattr(payload.queue_item, "engine", None),
                dispatch_result.dropped_count,
                dispatch_result.deduplicated,
                dispatch_result.dispatch_ms,
            )
            try:
                self._schedule_tts_turbo_benchmark_if_needed(
                    message,
                    active_prefix,
                    payload.queue_item,
                    payload.resolved,
                )
            except Exception:
                logger.exception("[tts_benchmark] falha ao agendar benchmark turbo")
        else:
            logger.info(
                "[tts_voice] payload criado mas nada foi enfileirado | guild=%s channel=%s user=%s deduplicated=%s dropped=%s",
                getattr(message.guild, "id", None),
                getattr(message.channel, "id", None),
                getattr(message.author, "id", None),
                dispatch_result.deduplicated,
                dispatch_result.dropped_count,
            )
            if not dispatch_result.deduplicated:
                await self._notify_tts_failure(payload.queue_item, "queue_unavailable")

        self._ensure_worker(message.guild.id)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
        guild = member.guild
        me = getattr(guild, "me", None)
        vc = self._get_voice_client_for_guild(guild)

        if me and member.id == me.id:
            current = getattr(me, "voice", None)
            if after.channel is not None:
                channel = after.channel
                gateway_id = getattr(after, "session_id", None)

                def still_current():
                    # A conexão pode mudar enquanto o listener aguarda o banco.
                    if (self._get_voice_client_for_guild(guild) is not vc
                            or not _voice_identity_matches(vc, channel.id, gateway_id)):
                        return False
                    state = getattr(me, "voice", None)
                    if state is None:
                        if not self._voice_client_is_connected(vc):
                            return False
                        state = vc
                    return (getattr(getattr(state, "channel", None), "id", None) == channel.id
                            and getattr(state, "session_id", None) == gateway_id)

                if not still_current():
                    return
                restoring = self._voice_restore_targets.get(guild.id)
                revoked = self._revoked_voice_restores.get(guild.id)
                if revoked:
                    if revoked.joining and channel.id == revoked.target[0]:
                        # Só o retorno do novo connect() pode provar a identidade.
                        return
                    if revoked.matches(channel.id, vc, gateway_id):
                        if revoked.client is None and restoring is revoked.target:
                            # connect() dirá se a chegada é do cliente original.
                            self._voice_restore_arrivals[guild.id] = (vc, gateway_id)
                        else:
                            revoked.observe(vc, gateway_id)
                        return
                    # A troca de cliente comprova outra entrada em X, mesmo
                    # sem ID do gateway. Uma atualização ambígua não comprova.
                    if (channel.id == revoked.target[0] and not gateway_id
                            and not self._voice_client_is_connected(vc)):
                        return
                    self._revoked_voice_restores.pop(guild.id)
                if restoring and (restoring[0] != channel.id or not self._owns_voice_restore(guild.id, restoring)):
                    restoring = None  # entrada independente durante connect()
                self._remember_expected_voice_channel(guild.id, channel.id)
                self._runtime_voice_restore_failures[guild.id] = 0
                self._runtime_voice_restore_next_allowed_at[guild.id] = 0.0
                if restoring is None:
                    self._voice_restore_reservations.pop(guild.id, None)
                    self._cancel_runtime_voice_restore(guild.id, allow_late_return=True)
                self._clear_manual_voice_disconnect(guild.id)
                await self._set_remembered_voice_channel(
                    guild.id, channel.id, vc, voice_state=after,
                    only_if_absent=bool(revoked and guild.id not in self._voice_restore_origins),
                )
                if not still_current():
                    return
                self._schedule_voice_incident_recovery(
                    guild,
                    channel,
                    context="voice_state confirmou conexão saudável",
                )
                desired_self_deaf = True
                try:
                    desired_self_deaf = bool(await self._voice_should_self_deaf(guild.id))
                except Exception:
                    desired_self_deaf = True
                if not still_current():
                    return
                current_self_deaf = bool(getattr(after, "self_deaf", False))
                if current_self_deaf != desired_self_deaf:
                    try:
                        await guild.change_voice_state(channel=channel, self_deaf=desired_self_deaf)
                        print(
                            f"[tts_voice] estado de voz corrigido após mudança de canal | guild={guild.id} channel={channel.id} self_deaf={desired_self_deaf}"
                        )
                    except Exception as e:
                        print(
                            f"[tts_voice] falha ao corrigir estado de voz no voice_state_update | guild={guild.id} channel={channel.id} self_deaf={desired_self_deaf} error={e}"
                        )
                    if not still_current():
                        return
            elif before.channel is not None:
                channel_id = before.channel.id
                if getattr(current, "channel", None) is not None:
                    return  # outra conexão já está ativa, mesmo se for no mesmo canal
                temporary = self._chatbot_temporary_voice_channels.get(guild.id)
                if temporary is not None:
                    if temporary == channel_id:
                        self._chatbot_temporary_voice_channels.pop(guild.id, None)
                        self._remember_expected_voice_channel(guild.id, None)
                    return
                binding = self._voice_bindings.get(guild.id)
                gateway_id = getattr(before, "session_id", None)
                revoked = self._revoked_voice_restores.get(guild.id)
                if revoked and revoked.matches(channel_id, vc, gateway_id):
                    self._release_revoked_restore(guild, revoked)
                    return
                if binding and binding.gateway_id and gateway_id and binding.gateway_id != gateway_id:
                    return
                pending = self._pending_voice_exits.get(guild.id)
                if pending:
                    if pending.gateway_id == gateway_id and pending.session[0] == channel_id:
                        await self._clear_remembered_voice_channel(guild.id, expected_session=pending.session)
                    return
                expected = self._capture_voice_session(guild.id, channel_id)
                if expected is None:
                    return
                self._voice_post_connect_pending.pop(guild.id, None)
                if (self._voice_auto_restore_enabled
                        and not self._is_manual_voice_disconnect_recent(guild.id)
                        and not self._runtime_voice_restore_is_suppressed(guild.id)):
                    self._release_voice_binding(guild.id, expected)
                    self._voice_restore_origins[guild.id] = expected
                    await self._schedule_runtime_voice_restore(
                        guild, channel_id=channel_id, expected_session=expected,
                        reason="voice_state_disconnect", initial_delay=4.0,
                    )
                else:
                    self._cancel_runtime_voice_restore(guild.id)
                    self._runtime_voice_restore_failures[guild.id] = 0
                    self._runtime_voice_restore_next_allowed_at[guild.id] = 0.0
                    self._remember_expected_voice_channel(guild.id, None)
                    await self._clear_remembered_voice_channel(guild.id, expected_session=expected)
                return

        if vc is None or not self._voice_client_is_connected(vc) or self._voice_client_channel(vc) is None:
            return

        await self._disconnect_if_alone_or_only_bots(guild)


    async def voice_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        return opcoes_autocomplete_vozes_edge(
            current,
            vozes_cache=self.edge_voice_cache,
            nomes_vozes=self.edge_voice_names,
            construir_escolha=lambda nome, valor: app_commands.Choice(name=nome, value=valor),
        )

    async def language_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        return opcoes_autocomplete_idiomas_gtts(
            current,
            idiomas=self.gtts_languages,
            construir_escolha=lambda nome, valor: app_commands.Choice(name=nome, value=valor),
        )


    async def _set_mode_common(self, interaction: discord.Interaction, *, mode: str, server: bool):
        await self._defer_ephemeral(interaction)
        if not await self._require_guild(interaction):
            return
        if server and not await self._require_manage_guild(interaction):
            return
        db = self._get_db()
        if db is None:
            await self._respond(interaction, embed=self._make_embed("Banco indisponível", "Não consegui acessar o banco de dados agora.", ok=False), ephemeral=True)
            return
        value = validate_mode(mode)
        if server:
            await self._maybe_await(db.set_guild_tts_defaults(interaction.guild.id, engine=value))
            title, desc = "Modo padrão atualizado", f"O modo padrão do servidor agora é `{value}`. Esse ajuste só afeta comandos antigos e compatibilidade; os prefixos ATTS, TTV, Edge e gTTS continuam escolhendo o motor por mensagem."
        else:
            await self._set_user_tts_and_refresh(interaction.guild.id, interaction.user.id, engine=value)
            title, desc = "Modo atualizado", f"O seu modo de TTS agora é `{value}`. Esse ajuste só afeta comandos antigos e compatibilidade; os prefixos ATTS, TTV, Edge e gTTS continuam escolhendo o motor por mensagem."
        await self._respond(interaction, embed=self._make_embed(title, desc, ok=True), ephemeral=True)

    async def _set_voice_common(self, interaction: discord.Interaction, *, voice: str, server: bool):
        await self._defer_ephemeral(interaction)
        if not await self._require_guild(interaction):
            return
        if server and not await self._require_manage_guild(interaction):
            return
        db = self._get_db()
        if db is None:
            await self._respond(interaction, embed=self._make_embed("Banco indisponível", "Não consegui acessar o banco de dados agora.", ok=False), ephemeral=True)
            return
        if voice not in self.edge_voice_names:
            await self._respond(interaction, embed=self._make_embed("Voz inválida", "Essa voz não foi encontrada na lista do Edge. Use `/tts voices edge` para ver as opções.", ok=False), ephemeral=True)
            return
        if server:
            await self._maybe_await(db.set_guild_tts_defaults(interaction.guild.id, voice=voice))
            title, desc = "Voz padrão atualizada", f"A voz padrão do servidor agora é `{voice}`."
        else:
            await self._set_user_tts_and_refresh(interaction.guild.id, interaction.user.id, voice=voice)
            title, desc = "Voz atualizada", f"A sua voz do Edge agora é `{voice}`."
        await self._respond(interaction, embed=self._make_embed(title, desc, ok=True), ephemeral=True)

    async def _set_language_common(self, interaction: discord.Interaction, *, language: str, server: bool):
        await self._defer_ephemeral(interaction)
        if not await self._require_guild(interaction):
            return
        if server and not await self._require_manage_guild(interaction):
            return
        db = self._get_db()
        if db is None:
            await self._respond(interaction, embed=self._make_embed("Banco indisponível", "Não consegui acessar o banco de dados agora.", ok=False), ephemeral=True)
            return
        value = str(language or "").strip().lower()
        if value not in self.gtts_languages:
            await self._respond(interaction, embed=self._make_embed("Idioma inválido", "Esse código não foi encontrado na lista do gTTS. Toque em **Ver lista de idiomas** ou tente um destes exemplos: `pt-br`, `en`, `es`, `fr`, `ja`.", ok=False), ephemeral=True)
            return
        if server:
            await self._maybe_await(db.set_guild_tts_defaults(interaction.guild.id, language=value))
            title, desc = "Idioma padrão atualizado", f"O idioma padrão do servidor agora é `{value}`."
        else:
            await self._set_user_tts_and_refresh(interaction.guild.id, interaction.user.id, language=value)
            title, desc = "Idioma atualizado", f"O seu idioma do gTTS agora é `{value}`."
        await self._respond(interaction, embed=self._make_embed(title, desc, ok=True), ephemeral=True)

    async def _set_speed_common(self, interaction: discord.Interaction, *, speed: str, server: bool):
        await self._defer_ephemeral(interaction)
        if not await self._require_guild(interaction):
            return
        if server and not await self._require_manage_guild(interaction):
            return
        db = self._get_db()
        if db is None:
            await self._respond(interaction, embed=self._make_embed("Banco indisponível", "Não consegui acessar o banco de dados agora.", ok=False), ephemeral=True)
            return
        value = self._normalize_rate_value(speed)
        if value is None:
            await self._respond(interaction, embed=self._make_embed("Velocidade inválida", "Use um valor como `10%`, `+10%` ou `-10%`.", ok=False), ephemeral=True)
            return
        if server:
            await self._maybe_await(db.set_guild_tts_defaults(interaction.guild.id, rate=value))
            title, desc = "Velocidade padrão atualizada", f"A velocidade padrão do servidor agora é `{value}`."
        else:
            await self._set_user_tts_and_refresh(interaction.guild.id, interaction.user.id, rate=value)
            title, desc = "Velocidade atualizada", f"A sua velocidade do Edge agora é `{value}`."
        await self._respond(interaction, embed=self._make_embed(title, desc, ok=True), ephemeral=True)

    async def _set_pitch_common(self, interaction: discord.Interaction, *, pitch: str, server: bool):
        await self._defer_ephemeral(interaction)
        if not await self._require_guild(interaction):
            return
        if server and not await self._require_manage_guild(interaction):
            return
        db = self._get_db()
        if db is None:
            await self._respond(interaction, embed=self._make_embed("Banco indisponível", "Não consegui acessar o banco de dados agora.", ok=False), ephemeral=True)
            return
        value = self._normalize_pitch_value(pitch)
        if value is None:
            await self._respond(interaction, embed=self._make_embed("Tom inválido", "Use um valor como `10Hz`, `+10Hz` ou `-10Hz`.", ok=False), ephemeral=True)
            return
        if server:
            await self._maybe_await(db.set_guild_tts_defaults(interaction.guild.id, pitch=value))
            title, desc = "Tom padrão atualizado", f"O tom padrão do servidor agora é `{value}`."
        else:
            await self._set_user_tts_and_refresh(interaction.guild.id, interaction.user.id, pitch=value)
            title, desc = "Tom atualizado", f"O seu tom do Edge agora é `{value}`."
        await self._respond(interaction, embed=self._make_embed(title, desc, ok=True), ephemeral=True)


    @app_commands.command(name="menu", description="Abre um painel guiado para configurar o seu TTS")
    async def menu(self, interaction: discord.Interaction):
        await self._defer_ephemeral(interaction)
        if not await self._require_guild(interaction):
            return
        embed = await self._build_settings_embed(
            interaction.guild.id,
            interaction.user.id,
            server=False,
            panel_kind="user",
            viewer_user_id=interaction.user.id,
        )
        view = self._build_panel_view(interaction.user.id, interaction.guild.id, server=False)
        msg = await self._respond(interaction, embed=embed, view=view, ephemeral=True)
        if isinstance(view, TTSStatusView):
            view.attach_message(msg)
        else:
            view.message = msg



    async def _get_panel_command_mention(self, guild_id: int, panel_kind: str) -> str:
        if panel_kind == "cd":
            # O painel de canto é um comando de prefixo, sem slash equivalente.
            return await self._get_panel_prefix_hint(guild_id, panel_kind)
        command_path = {
            "user": "tts menu",
            "server": "tts server menu",
            "toggle": "toggle_menu",
        }.get(panel_kind, "tts menu")

        command_ids = await self._get_root_command_ids_cached()
        cmd_id = command_ids.get("tts")
        if cmd_id:
            return f"</{command_path}:{cmd_id}>"
        return f"`/{command_path}`"

    async def _get_panel_prefix_hint(self, guild_id: int, panel_kind: str) -> str:
        prefix_command = {
            "launcher": "tts",
            "user": "tts",
            "server": "panel_server",
            "toggle": "toggle_panel",
            "cd": "cd",
        }.get(panel_kind, "tts")
        bot_prefix = getattr(config, "BOT_PREFIX", getattr(config, "PREFIX", "_"))

        db = self._get_db()
        if db is not None and hasattr(db, "get_guild_tts_defaults"):
            try:
                guild_defaults = await self._maybe_await(db.get_guild_tts_defaults(guild_id))
                bot_prefix = str((guild_defaults or {}).get("bot_prefix") or bot_prefix)
            except Exception:
                pass

        return f"`{bot_prefix}{prefix_command}`"

    async def _build_expired_panel_embed(self, guild_id: int, panel_kind: str) -> discord.Embed:
        slash_mention = await self._get_panel_command_mention(guild_id, panel_kind)
        prefix_hint = await self._get_panel_prefix_hint(guild_id, panel_kind)
        return build_expired_panel_embed(slash_mention=slash_mention, prefix_hint=prefix_hint)

    async def _build_expired_panel_message(self, guild_id: int, panel_kind: str) -> str:
        prefix_hint = await self._get_panel_prefix_hint(guild_id, panel_kind)
        return (
            "<:osaka:1539137127852539944>| Essa interação expirou, você terá que usar o comando "
            f"{prefix_hint} novamente para usar esse botão"
        )

    def _build_panel_view(self, owner_id: int, guild_id: int, *, server: bool = False, timeout: float = 180, target_user_id: int | None = None, target_user_name: str | None = None) -> discord.ui.View:
        return TTSMainPanelView(self, owner_id, guild_id, server=server, timeout=timeout, target_user_id=target_user_id, target_user_name=target_user_name)

    def _build_public_tts_launcher_view(
        self,
        guild_id: int,
        *,
        owner_id: int = 0,
        timeout: float = DURACAO_PAINEL_PUBLICO_TTS,
        target_user_id: int | None = None,
        target_user_name: str | None = None,
    ) -> discord.ui.View:
        return TTSPublicLauncherView(self, int(owner_id or 0), guild_id, timeout=timeout,
                                     target_user_id=target_user_id, target_user_name=target_user_name)

    def _member_panel_name(self, member: discord.abc.User | None) -> str:
        if member is None:
            return "@usuário"
        name = (
            getattr(member, "display_name", None)
            or getattr(member, "global_name", None)
            or getattr(member, "name", None)
            or str(member)
        )
        return name if str(name).startswith("@") else f"@{name}"

    async def _resolve_member_from_text(self, guild: discord.Guild, raw: str) -> discord.Member | None:
        query = str(raw or "").strip()
        if not query:
            return None

        mention_match = re.fullmatch(r"<@!?(\d+)>", query)
        if mention_match:
            member_id = int(mention_match.group(1))
            member = guild.get_member(member_id)
            if member is not None:
                return member
            try:
                return await guild.fetch_member(member_id)
            except Exception:
                return None

        if query.isdigit():
            member_id = int(query)
            member = guild.get_member(member_id)
            if member is not None:
                return member
            try:
                return await guild.fetch_member(member_id)
            except Exception:
                return None

        lowered = query.lower()
        exact_matches: list[discord.Member] = []
        fuzzy_matches: list[discord.Member] = []
        for member in guild.members:
            candidates = [
                str(member),
                getattr(member, "display_name", "") or "",
                getattr(member, "global_name", "") or "",
                getattr(member, "name", "") or "",
            ]
            candidate_values = [c.strip() for c in candidates if str(c).strip()]
            if any(c.lower() == lowered for c in candidate_values):
                exact_matches.append(member)
                continue
            if any(lowered in c.lower() for c in candidate_values):
                fuzzy_matches.append(member)

        if len(exact_matches) == 1:
            return exact_matches[0]
        if len(fuzzy_matches) == 1:
            return fuzzy_matches[0]
        return None

    def _normalize_language_query(self, value: str) -> str:
        return normalize_language_query(value)

    def _resolve_gtts_language_input(self, raw_language: str) -> tuple[str | None, str | None]:
        return resolve_gtts_language_input(raw_language, self.gtts_languages, self.gtts_language_aliases)

    async def _prefix_advanced(self, message: discord.Message):
        if message.guild is None:
            return
        db = self._get_db()
        if db is None:
            await message.channel.send(
                embed=self._make_embed(
                    "Banco indisponível",
                    "Não consegui acessar as configurações avançadas do TTS agora.",
                    ok=False,
                )
            )
            return
        resolved = dict(await self._maybe_await(db.resolve_tts(message.guild.id, message.author.id)) or {})
        engine = str(resolved.get("engine") or "gtts").strip().lower().replace("-", "_")
        if engine not in {"edge", "gtts", "teto"}:
            await message.channel.send(
                embed=self._make_embed(
                    "TTS avançado indisponível",
                    "O `_advanced` funciona com **Edge**, **gTTS** e **TTV**. Troque sua engine e tente novamente.",
                    ok=False,
                )
            )
            return
        view = VisaoEfeitosAvancadosTTS(
            self,
            message.author.id,
            message.guild.id,
            resolved=resolved,
        )
        await view.send_for_message(message)

    async def _prefix_set_lang(self, message: discord.Message, raw_language: str):
        if message.guild is None:
            return

        value = str(raw_language or "").strip()
        if not value:
            await message.channel.send(embed=self._make_embed("Idioma obrigatório", f"Use esse comando assim: `_set lang português` ou `_set lang pt-br`.", ok=False))
            return

        code, language_name = self._resolve_gtts_language_input(value)
        if code is None:
            await message.channel.send(embed=self._make_embed("Idioma inválido", "Não reconheci esse idioma do gTTS. Use um código como `pt-br`, `pt`, `en`, `es` ou um nome em português como `português` e `espanhol`.", ok=False))
            return

        db = self._get_db()
        if db is None or not hasattr(db, "set_user_tts"):
            await message.channel.send(embed=self._make_embed("Banco indisponível", "Não consegui acessar o banco de dados agora para alterar o idioma do gTTS.", ok=False))
            return

        await self._set_user_tts_and_refresh(message.guild.id, message.author.id, language=code)

        pretty_name = language_name or code
        await message.channel.send(embed=self._make_embed("Idioma atualizado", f"Seu idioma pessoal do gTTS agora é `{code}` ({pretty_name}).", ok=True))

    async def _prefix_reset_user(self, message: discord.Message, raw_target: str):
        if message.guild is None:
            return
        if not getattr(message.author.guild_permissions, "kick_members", False):
            await message.channel.send(embed=self._make_embed("Sem permissão", "Você precisa da permissão `Expulsar Membros` para resetar as configurações de TTS de outro usuário.", ok=False))
            return

        target_text = str(raw_target or "").strip()
        if not target_text:
            await message.channel.send(embed=self._make_embed("Usuário obrigatório", "Use esse comando assim: `reset @usuário`, `reset ID` ou `reset tag`.", ok=False))
            return

        db = self._get_db()
        if db is None or not hasattr(db, "reset_user_tts"):
            await message.channel.send(embed=self._make_embed("Banco indisponível", "Não consegui acessar o banco de dados agora para resetar as configurações.", ok=False))
            return

        member = await self._resolve_member_from_text(message.guild, target_text)
        if member is None:
            await message.channel.send(embed=self._make_embed("Usuário não encontrado", "Não consegui encontrar esse usuário. Use menção, ID ou tag exata do usuário no servidor.", ok=False))
            return

        await self._reset_user_tts_and_refresh(message.guild.id, member.id)

        await message.channel.send(embed=self._make_embed("Configurações resetadas", f"As configurações de TTS de {self._member_panel_name(member)} agora seguem os padrões do servidor.", ok=True))

    def _resolve_target_user(self, interaction: discord.Interaction, target_user_id: int | None = None, target_user_name: str | None = None) -> tuple[int, str]:
        resolved_id = int(target_user_id or getattr(getattr(interaction, "user", None), "id", 0) or 0)
        resolved_name = str(target_user_name or self._member_panel_name(getattr(interaction, "user", None)))
        return resolved_id, resolved_name

    def _resolve_panel_target_user(
        self,
        interaction: discord.Interaction,
        *,
        server: bool,
        message_id: int | None = None,
        target_user_id: int | None = None,
        target_user_name: str | None = None,
    ) -> tuple[int, str, bool]:
        resolved_id, resolved_name = self._resolve_target_user(interaction, target_user_id, target_user_name)

        if server or not message_id or message_id not in self._public_panel_states:
            return resolved_id, resolved_name, False

        state = self._public_panel_states.get(message_id, {}) or {}
        if state.get("panel_kind") != "user":
            return resolved_id, resolved_name, False

        actor_id = int(getattr(getattr(interaction, "user", None), "id", 0) or 0)
        explicit_target = target_user_id is not None or bool(str(target_user_name or "").strip())

        if explicit_target and resolved_id != actor_id:
            return resolved_id, resolved_name, False

        return actor_id, self._member_panel_name(getattr(interaction, "user", None)), True

    def _build_toggle_view(self, owner_id: int, guild_id: int, *, timeout: float = 180) -> discord.ui.View:
        return TTSTogglePanelView(self, owner_id, guild_id, timeout=timeout)


    async def _announce_panel_change(
        self,
        interaction: discord.Interaction,
        *,
        title: str,
        description: str,
        target_message: discord.Message | None = None,
    ):
        channel = interaction.channel
        if channel is None:
            return

        try:
            embed = discord.Embed(
                title=title,
                description=description,
                color=discord.Color.blurple(),
            )
            if interaction.user and getattr(interaction.user, "display_avatar", None):
                embed.set_author(
                    name=str(interaction.user),
                    icon_url=interaction.user.display_avatar.url,
                )
            embed.set_footer(text="Alteração feita pelo painel de TTS")
            await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except Exception as e:
            print(f"[tts_voice] Falha ao anunciar alteração do painel: {e}")


    def _get_saved_spoken_name(self, guild_id: int | None, user_id: int | None) -> str:
        return obter_apelido_falado_salvo(
            self._get_db(),
            guild_id,
            user_id,
            normalizar_espacos=_normalize_spaces,
        )

    def _validate_spoken_name_input(self, raw_value: str) -> tuple[str | None, str | None]:
        return validar_entrada_apelido_falado(
            raw_value,
            normalizar_espacos=_normalize_spaces,
            parece_pronunciavel=_looks_pronounceable_for_tts,
            normalizar_nome_falado=_speech_name,
        )

    def _resolve_spoken_name(self, member: discord.abc.User | None, *, guild_id: int | None = None) -> tuple[str, str]:
        def _preparar_contexto_servidor(membro) -> None:
            if isinstance(membro, discord.Member):
                self.db.get_guild_tts_defaults(membro.guild.id)

        return resolver_apelido_falado(
            member,
            guild_id=guild_id,
            obter_apelido_salvo=self._get_saved_spoken_name,
            normalizar_espacos=_normalize_spaces,
            parece_pronunciavel=_looks_pronounceable_for_tts,
            normalizar_nome_falado=_speech_name,
            preparar_contexto_servidor=_preparar_contexto_servidor,
        )

    def _tts_user_reference(self, member: discord.abc.User | None, *, guild_id: int | None = None) -> str:
        return referencia_usuario_tts(
            member,
            resolvedor=self._resolve_spoken_name,
            guild_id=guild_id,
        )

    def _tts_role_reference(self, role: discord.Role | None) -> str:
        return referencia_cargo_tts(
            role,
            normalizar_espacos=_normalize_spaces,
            parece_pronunciavel_para_tts=_looks_pronounceable_for_tts,
            nome_falado=_speech_name,
        )

    def _tts_channel_reference(self, channel) -> str:
        return referencia_canal_tts(
            channel,
            normalizar_espacos=_normalize_spaces,
            parece_pronunciavel_para_tts=_looks_pronounceable_for_tts,
            nome_falado=_speech_name,
        )

    def _tts_link_reference(self, url: str, *, guild: discord.Guild | None = None) -> str:
        return referencia_link_tts(
            url,
            guild=guild,
            padrao_url_canal_discord=DISCORD_CHANNEL_URL_PATTERN,
            referencia_canal=self._tts_channel_reference,
            extrair_dominio_principal=_extract_primary_domain,
            parece_pronunciavel_para_tts=_looks_pronounceable_for_tts,
            nome_falado=_speech_name,
        )

    def _tts_attachment_descriptions(self, attachments) -> list[str]:
        return descricoes_anexos_tts(
            attachments,
            extensoes_imagem=_ATTACHMENT_IMAGE_EXTENSIONS,
            extensoes_video=_ATTACHMENT_VIDEO_EXTENSIONS,
        )

    def _append_tts_descriptions(self, text: str, descriptions: list[str]) -> str:
        return anexar_descricoes_tts(text, descriptions, normalize_spaces=_normalize_spaces)

    def _render_tts_text(self, message: discord.Message, raw_text: str) -> str:
        return renderizar_texto_tts_mensagem(
            message,
            raw_text,
            guild_id=getattr(message.guild, "id", None),
            user_reference=self._tts_user_reference,
            role_reference=self._tts_role_reference,
            channel_reference=self._tts_channel_reference,
            link_reference=self._tts_link_reference,
            normalize_spaces=_normalize_spaces,
            image_extensions=_ATTACHMENT_IMAGE_EXTENSIONS,
            video_extensions=_ATTACHMENT_VIDEO_EXTENSIONS,
        )

    async def _build_toggle_embed(self, guild_id: int, user_id: int) -> discord.Embed:
        db = self._get_db()
        guild_defaults = await self._maybe_await(db.get_guild_tts_defaults(guild_id)) if db else {}
        return build_toggle_embed(auto_leave_enabled=bool((guild_defaults or {}).get("auto_leave", True)))

    def _setting_origin_label(self, user_settings: dict, key: str) -> str:
        return origem_configuracao_status(user_settings, key)

    def _status_bool(self, value: bool) -> str:
        return texto_booleano_status(value)

    def _status_badge(self, value: bool, *, on: str = "Ativo", off: str = "Inativo") -> str:
        return distintivo_status(value, ligado=on, desligado=off)

    def _status_source_badge(self, source: str) -> str:
        return distintivo_origem_status(source)

    def _status_engine_label(self, engine: str) -> str:
        return rotulo_motor_status(engine)

    def _status_voice_channel_text(self, guild: discord.Guild | None, target_user_id: int) -> str:
        return texto_canal_voz_status(guild, target_user_id)

    def _spoken_name_status_text(self, guild_id: int, member: discord.abc.User | None, *, resolved: dict | None = None) -> tuple[str, str]:
        return texto_apelido_status(
            guild_id,
            member,
            resolvido=resolved,
            resolver_apelido=self._resolve_spoken_name,
            normalizar_espacos=_normalize_spaces,
        )

    async def _build_status_embed(
        self,
        guild_id: int,
        user_id: int,
        *,
        viewer_user_id: int | None = None,
        target_user_name: str | None = None,
        public: bool = False,
    ) -> discord.Embed:
        return await construir_embed_status_tts(
            self,
            guild_id,
            user_id,
            viewer_user_id=viewer_user_id,
            target_user_name=target_user_name,
            public=public,
        )

    def _build_status_view(self, owner_id: int, guild_id: int, *, target_user_id: int | None = None, target_user_name: str | None = None, timeout: float = 180) -> discord.ui.View:
        return TTSStatusView(self, owner_id, guild_id, timeout=timeout, target_user_id=target_user_id, target_user_name=target_user_name)

    async def _build_settings_embed(
        self,
        guild_id: int,
        user_id: int,
        *,
        server: bool = False,
        panel_kind: str = "user",
        target_user_name: str | None = None,
        viewer_user_id: int | None = None,
    ) -> discord.Embed:
        db = self._get_db()
        guild_defaults = await self._maybe_await(db.get_guild_tts_defaults(guild_id)) if db else {}
        resolved = await self._maybe_await(db.resolve_tts(guild_id, user_id)) if db else {}

        guild_defaults = guild_defaults or {}
        resolved = resolved or {}

        if server:
            title = "TTS do servidor"
            description = "Padrões usados por quem ainda não configurou o próprio TTS."
        elif target_user_name and int(user_id or 0) != int(viewer_user_id or user_id or 0):
            title = f"TTS de {target_user_name}"
            description = "Ajustes salvos para esse usuário."
        else:
            title = "TTS"
            description = "Ajustes salvos só para você."
        member = self.bot.get_guild(guild_id).get_member(user_id) if (not server and self.bot.get_guild(guild_id)) else None
        spoken_name_text = None
        if not server and self._guild_announce_author_enabled(guild_defaults):
            spoken_name_text, _ = self._spoken_name_status_text(guild_id, member, resolved=resolved)
        return build_settings_embed(
            title=title,
            description=description,
            resolved=resolved,
            guild_defaults=guild_defaults,
            server=server,
            panel_kind=panel_kind,
            spoken_name_text=spoken_name_text,
            ignored_tts_role_text=self._ignored_tts_role_text(guild_id, guild_defaults=guild_defaults) if server else None,
        )


    async def _apply_ignored_tts_role_from_panel(
        self,
        interaction: discord.Interaction,
        role: discord.Role,
        *,
        source_panel_message: discord.Message | None = None,
    ):
        if interaction.guild is None:
            await interaction.response.send_message(
                embed=self._make_embed("Comando indisponível", "Esse painel só pode ser usado dentro de um servidor.", ok=False),
                ephemeral=True,
            )
            return
        if not interaction.user.guild_permissions.kick_members:
            await interaction.response.send_message(
                embed=self._make_embed("Sem permissão", "Você precisa da permissão `Expulsar Membros` para alterar o cargo ignorado do servidor.", ok=False),
                ephemeral=True,
            )
            return

        db = self._get_db()
        if db is None:
            await interaction.response.send_message(
                embed=self._make_embed("Banco indisponível", "Não consegui acessar o banco de dados agora.", ok=False),
                ephemeral=True,
            )
            return

        await self._maybe_await(
            db.set_guild_tts_defaults(
                interaction.guild.id,
                ignored_tts_role_id=int(role.id),
                ignored_tts_role_enabled=True,
            )
        )
        panel_message = source_panel_message
        if panel_message is not None:
            embed = await self._build_settings_embed(
                interaction.guild.id,
                interaction.user.id,
                server=True,
                panel_kind="server",
                viewer_user_id=interaction.user.id,
            )
            view = self._build_panel_view(0 if getattr(panel_message, "id", None) in self._public_panel_states else interaction.user.id, interaction.guild.id, server=True)
            view.message = panel_message
            try:
                await self._edit_panel_message_payload(panel_message, embed=embed, view=view)
            except discord.NotFound:
                pass
            except Exception as e:
                print(f"[tts_panel] falha ao editar painel: {e!r}")

        title = "Cargo ignorado atualizado"
        description = f"Cargo ignorado: {role.mention} · ligado."
        await interaction.response.send_message(
            embed=self._make_embed(title, description, ok=True),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        if panel_message is not None:
            await self._announce_panel_change(interaction, title=title, description=description, target_message=panel_message)

    async def _remove_ignored_tts_role_from_panel(
        self,
        interaction: discord.Interaction,
        *,
        source_panel_message: discord.Message | None = None,
    ):
        if interaction.guild is None:
            await interaction.response.send_message(
                embed=self._make_embed("Comando indisponível", "Esse painel só pode ser usado dentro de um servidor.", ok=False),
                ephemeral=True,
            )
            return
        if not interaction.user.guild_permissions.kick_members:
            await interaction.response.send_message(
                embed=self._make_embed("Sem permissão", "Você precisa da permissão `Expulsar Membros` para remover o cargo ignorado do servidor.", ok=False),
                ephemeral=True,
            )
            return

        db = self._get_db()
        if db is None:
            await interaction.response.send_message(
                embed=self._make_embed("Banco indisponível", "Não consegui acessar o banco de dados agora.", ok=False),
                ephemeral=True,
            )
            return

        current_role_id = self._get_ignored_tts_role_id(interaction.guild.id)
        if current_role_id <= 0:
            await interaction.response.send_message(
                embed=self._make_embed("Nenhum cargo configurado", "Não existe cargo ignorado configurado no TTS deste servidor.", ok=False),
                ephemeral=True,
            )
            return

        current_role = interaction.guild.get_role(current_role_id)
        current_role_text = current_role.mention if current_role is not None else f"<@&{current_role_id}>"
        await self._maybe_await(db.set_guild_tts_defaults(interaction.guild.id, ignored_tts_role_enabled=False))
        panel_message = source_panel_message
        if panel_message is not None:
            embed = await self._build_settings_embed(
                interaction.guild.id,
                interaction.user.id,
                server=True,
                panel_kind="server",
                viewer_user_id=interaction.user.id,
            )
            view = self._build_panel_view(0 if getattr(panel_message, "id", None) in self._public_panel_states else interaction.user.id, interaction.guild.id, server=True)
            view.message = panel_message
            try:
                await self._edit_panel_message_payload(panel_message, embed=embed, view=view)
            except discord.NotFound:
                pass
            except Exception as e:
                print(f"[tts_panel] falha ao editar painel: {e!r}")

        title = "Cargo ignorado desativado"
        description = f"Cargo ignorado: desligado. O cargo {current_role_text} continua salvo."
        await interaction.response.send_message(
            embed=self._make_embed(title, description, ok=True),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        if panel_message is not None:
            await self._announce_panel_change(interaction, title=title, description=description, target_message=panel_message)

    async def _apply_server_prefix_from_modal(
        self,
        interaction: discord.Interaction,
        *,
        prefix_kind: str,
        prefix: str,
        panel_message: discord.Message,
    ):
        return await apply_server_prefix_from_modal(self, interaction, prefix_kind=prefix_kind, prefix=prefix, panel_message=panel_message)

    async def _panel_update_after_change(
        self,
        interaction: discord.Interaction,
        *,
        embed: discord.Embed,
        view: discord.ui.View,
        title: str,
        description: str,
        target_message: discord.Message | None = None,
    ):
        edited = False
        message_to_edit = target_message or getattr(interaction, "message", None)
        current_interaction_message = getattr(interaction, "message", None)

        target_id = getattr(message_to_edit, "id", None)
        state = self._public_panel_states.get(target_id or 0, {}) if target_id else {}
        if message_to_edit is not None and state.get("panel_kind") == "launcher":
            try:
                launcher_kwargs = {
                    "owner_id": int(state.get("owner_id", 0) or 0),
                }
                if state.get("target_user_id"):
                    launcher_kwargs["target_user_id"] = int(state["target_user_id"])
                    launcher_kwargs["target_user_name"] = state.get("target_user_name")
                launcher_view = self._build_public_tts_launcher_view(
                    getattr(getattr(message_to_edit, "guild", None), "id", getattr(interaction.guild, "id", 0)),
                    **launcher_kwargs,
                )
                launcher_view.message = message_to_edit
                if not interaction.response.is_done():
                    await interaction.response.defer(ephemeral=True, thinking=False)
                await self._edit_panel_message_payload(
                    message_to_edit,
                    embed=self._make_embed("TTS", TTS_LAUNCHER_DESCRIPTION, ok=True),
                    view=launcher_view,
                )
                await self._send_tts_notice(
                    interaction,
                    title=title,
                    description=description or "Salvo",
                    ok=True,
                )
                return
            except Exception as e:
                print(f"[tts_panel] falha ao atualizar launcher público: {e!r}")

        if message_to_edit is not None and hasattr(view, "message"):
            view.message = message_to_edit

        try:
            if (
                message_to_edit is not None
                and current_interaction_message is not None
                and getattr(current_interaction_message, "id", None) == getattr(message_to_edit, "id", None)
                and not interaction.response.is_done()
            ):
                content, edit_embed, edit_view = self._prepare_panel_payload(embed=embed, view=view)
                await interaction.response.edit_message(content=content, embed=edit_embed, view=edit_view)
                edited = True
        except discord.NotFound as e:
            print(f"[tts_panel] falha ao editar via interaction.response.edit_message: {e!r}")
        except Exception as e:
            print(f"[tts_panel] falha ao editar via interaction.response.edit_message: {e!r}")

        if not edited and message_to_edit is not None:
            try:
                if not interaction.response.is_done():
                    await interaction.response.defer(ephemeral=True, thinking=False)
                await self._edit_panel_message_payload(message_to_edit, embed=embed, view=view)
                edited = True
            except discord.NotFound as e:
                print(f"[tts_panel] painel alvo não existe mais via message.edit: {e!r}")
            except Exception as e:
                print(f"[tts_panel] falha ao editar painel alvo via message.edit: {e!r}")

        if not edited and message_to_edit is not None:
            try:
                content, edit_embed, edit_view = self._prepare_panel_payload(embed=embed, view=view)
                await interaction.followup.edit_message(
                    message_id=message_to_edit.id,
                    content=content,
                    embed=edit_embed,
                    view=edit_view,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                edited = True
            except discord.NotFound as e:
                print(f"[tts_panel] painel alvo não existe mais via followup.edit_message: {e!r}")
            except Exception as e:
                print(f"[tts_panel] falha ao editar painel alvo via followup.edit_message: {e!r}")

        if not edited and current_interaction_message is not None:
            try:
                if hasattr(view, "message"):
                    view.message = current_interaction_message
                if not interaction.response.is_done():
                    content, edit_embed, edit_view = self._prepare_panel_payload(embed=embed, view=view)
                    await interaction.response.edit_message(
                        content=content,
                        embed=edit_embed,
                        view=edit_view,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                else:
                    content, edit_embed, edit_view = self._prepare_panel_payload(embed=embed, view=view)
                    await interaction.followup.edit_message(
                        message_id=current_interaction_message.id,
                        content=content,
                        embed=edit_embed,
                        view=edit_view,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                edited = True
            except discord.NotFound as e:
                print(f"[tts_panel] falha ao editar a mensagem atual: {e!r}")
            except Exception as e:
                print(f"[tts_panel] falha ao editar a mensagem atual: {e!r}")

        if not edited:
            try:
                if not interaction.response.is_done():
                    content, send_embed, send_view = self._prepare_panel_payload(embed=embed, view=view)
                    await interaction.response.send_message(
                        content=content,
                        embed=send_embed,
                        view=send_view,
                        ephemeral=True,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                else:
                    content, send_embed, send_view = self._prepare_panel_payload(embed=embed, view=view)
                    await interaction.followup.send(
                        content=content,
                        embed=send_embed,
                        view=send_view,
                        ephemeral=True,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
            except Exception as e:
                print(f"[tts_panel] falha ao responder followup: {e!r}")



    async def _apply_mode_from_panel(self, interaction: discord.Interaction, mode: str, *, server: bool, source_panel_message: discord.Message | None = None, target_user_id: int | None = None, target_user_name: str | None = None):
        return await apply_mode_from_panel(self, interaction, mode, server=server, source_panel_message=source_panel_message, target_user_id=target_user_id, target_user_name=target_user_name)


    async def _apply_voice_from_panel(self, interaction: discord.Interaction, voice: str, *, server: bool, source_panel_message: discord.Message | None = None, target_user_id: int | None = None, target_user_name: str | None = None):
        return await apply_voice_from_panel(self, interaction, voice, server=server, source_panel_message=source_panel_message, target_user_id=target_user_id, target_user_name=target_user_name)


    async def _apply_language_from_panel(self, interaction: discord.Interaction, language: str, *, server: bool, source_panel_message: discord.Message | None = None, target_user_id: int | None = None, target_user_name: str | None = None):
        return await apply_language_from_panel(self, interaction, language, server=server, source_panel_message=source_panel_message, target_user_id=target_user_id, target_user_name=target_user_name)


    async def _apply_speed_from_panel(self, interaction: discord.Interaction, speed: str, *, server: bool, source_panel_message: discord.Message | None = None, target_user_id: int | None = None, target_user_name: str | None = None):
        return await apply_speed_from_panel(self, interaction, speed, server=server, source_panel_message=source_panel_message, target_user_id=target_user_id, target_user_name=target_user_name)


    async def _apply_pitch_from_panel(self, interaction: discord.Interaction, pitch: str, *, server: bool, source_panel_message: discord.Message | None = None, target_user_id: int | None = None, target_user_name: str | None = None):
        return await apply_pitch_from_panel(self, interaction, pitch, server=server, source_panel_message=source_panel_message, target_user_id=target_user_id, target_user_name=target_user_name)








    async def _apply_spoken_name_from_modal(
        self,
        interaction: discord.Interaction,
        spoken_name: str,
        *,
        panel_message: discord.Message | None = None,
        target_user_id: int | None = None,
        target_user_name: str | None = None,
    ):
        return await apply_spoken_name_from_modal(self, interaction, spoken_name, panel_message=panel_message, target_user_id=target_user_id, target_user_name=target_user_name)

    async def _apply_announce_author_from_panel(self, interaction: discord.Interaction, enabled: bool, source_panel_message: discord.Message | None = None):
        return await apply_announce_author_from_panel(self, interaction, enabled, source_panel_message)


    async def _apply_auto_leave_from_panel(self, interaction: discord.Interaction, enabled: bool, source_panel_message: discord.Message | None = None):
        return await apply_auto_leave_from_panel(self, interaction, enabled, source_panel_message)


    async def _join_from_panel(self, interaction: discord.Interaction):
        if not interaction.guild:
            await interaction.response.send_message(
                embed=self._make_embed("Comando indisponível", "Esse botão só pode ser usado dentro de um servidor.", ok=False),
                ephemeral=True,
            )
            return

        user_voice = getattr(interaction.user, "voice", None)
        if user_voice is None or user_voice.channel is None:
            await interaction.response.send_message(
                embed=self._make_embed("Entre em uma call", "Você precisa estar em uma call para usar esse botão.", ok=False),
                ephemeral=True,
            )
            return

        vc = await self._ensure_connected(
            interaction.guild,
            user_voice.channel,
            explicit_join=True,
            report_failure=True,
            failure_context=f"entrada manual pelo painel de TTS por {interaction.user} ({interaction.user.id})",
        )
        if vc is None or not self._voice_client_is_connected(vc):
            await interaction.response.send_message(
                embed=self._make_embed("Falha ao conectar", "Não consegui entrar na call agora.", ok=False),
                ephemeral=True,
            )
            return

        await interaction.response.send_message(
            embed=self._make_embed("Bot conectado", f"Entrei na call `{user_voice.channel.name}`.", ok=True),
            ephemeral=True,
        )



    async def _clear_queue_only(self, guild: discord.Guild | None, *, stop_playback: bool = True) -> int:
        if guild is None:
            return 0
        state = self._get_state(guild.id)
        state.accepting = False
        state.generation += 1
        cleared = 0
        try:
            while True:
                try:
                    item = state.queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                self._decrement_pending_signature(state, item)
                state.queue.task_done()
                cleared += 1
            # Cancelling the worker also cancels its mixer overlay; stopping a
            # shared voice client while music plays would stop the music itself.
            vc = self._get_voice_client_for_guild(guild)
            music = self._music_player_is_active(guild.id)
            if stop_playback and not music and vc and self._voice_client_is_connected(vc):
                with contextlib.suppress(Exception):
                    if self._voice_client_is_playing_or_paused(vc):
                        vc.stop()
            task = state.worker_task
            if task is not None and task is not asyncio.current_task() and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            if state.worker_task is task:
                state.worker_task = None
            state.pending_signatures.clear()
        finally:
            state.accepting = not getattr(self, '_tts_shutting_down', False)
        return cleared

    async def _apply_dashboard_enabled_state(self, guild: discord.Guild | None) -> int:
        """Descarta apenas falas pendentes quando o dashboard desativa o TTS.

        A reprodução atual não é interrompida e nenhum novo estado é criado.
        """
        if guild is None:
            return 0
        db = self._get_db()
        defaults = await self._maybe_await(db.get_guild_tts_defaults(guild.id)) if db else {}
        state = self.guild_states.get(int(guild.id))
        enabled = bool((defaults or {}).get("enabled", True))
        if state is not None:
            state.dashboard_enabled = enabled
        if enabled:
            return 0
        if state is None:
            return 0
        cleared = 0
        while True:
            try:
                item = state.queue.get_nowait()
                try:
                    self._decrement_pending_signature(state, item)
                finally:
                    state.queue.task_done()
                    cleared += 1
            except asyncio.QueueEmpty:
                break
        return cleared

    async def _prefix_leave(self, message: discord.Message):
        if not message.guild:
            return

        left = await self._disconnect_and_clear(message.guild, command_id=getattr(message, "id", None))
        if left is None:
            return
        if left is _VoiceLeaveResult.UNCONFIRMED:
            await message.channel.send("Não consegui confirmar a saída da call. Tente novamente.")
            return
        if left is _VoiceLeaveResult.OTHER_SESSION:
            await message.channel.send(embed=self._make_embed(
                "Sessão preservada", "Ainda há uma sessão de voz. Não consegui confirmar a saída.", ok=False,
            ))
            return

        embed = discord.Embed(
            title="Saindo da call",
            description="Saí da call e limpei a fila do TTS",
            color=discord.Color.red(),
        )
        await message.channel.send(embed=embed)

    async def _prefix_clear(self, message: discord.Message):
        if not message.guild:
            return

        await self._clear_queue_only(message.guild, stop_playback=True)

        try:
            await message.add_reaction("<:r_dot:1480307087522140331>")
        except Exception:
            try:
                await message.add_reaction("🟥")
            except Exception:
                pass

    async def _prefix_join(self, message: discord.Message):
        if not message.guild:
            return

        author_voice = getattr(message.author, "voice", None)
        if author_voice is None or author_voice.channel is None:
            embed = self._make_embed("Entre em uma call", "Você precisa estar em uma call para usar esse comando", ok=False)
            await message.channel.send(embed=embed)
            return

        self._suppress_runtime_voice_restore(message.guild.id, seconds=12.0)
        self._cancel_runtime_voice_restore(message.guild.id)
        self._remember_expected_voice_channel(message.guild.id, getattr(author_voice.channel, "id", None))
        self._clear_manual_voice_disconnect(message.guild.id)

        vc = await self._ensure_connected(
            message.guild,
            author_voice.channel,
            explicit_join=True,
            report_failure=True,
            failure_context=f"entrada manual por comando de prefixo por {message.author} ({message.author.id})",
        )
        if vc is None or not self._voice_client_is_connected(vc):
            embed = self._make_embed("Falha ao conectar", "Não consegui entrar na call agora", ok=False)
            await message.channel.send(embed=embed)
            return

        embed = self._make_embed("Entrei na call com sucesso", f"Entrei na call `{author_voice.channel.name}`", ok=True)
        await message.channel.send(embed=embed)

    async def _send_cd_panel(self, message: discord.Message) -> bool:
        if not message.guild:
            return False

        panel_kind = "cd"
        key = self._prefix_panel_key(message.guild.id, message.author.id, panel_kind)
        received_at = time.monotonic()
        logger.info(
            "[cd_panel] stage=received guild=%s channel=%s user=%s command_message=%s",
            message.guild.id, getattr(message.channel, 'id', 0), message.author.id,
            getattr(message, 'id', 0),
        )
        openings = getattr(self, '_cd_panel_opening', None)
        if openings is None:
            openings = self._cd_panel_opening = set()
        busy_notices = getattr(self, '_cd_panel_busy_notices', None)
        if busy_notices is None:
            busy_notices = self._cd_panel_busy_notices = {}
        if key in openings:
            # An open may be waiting on Discord's rate limiter after the normal
            # five-second command cooldown. Never start a second competing open.
            now = time.monotonic()
            if busy_notices.get(key, 0.0) > now:
                return True
            # Reserve before awaiting Discord so a burst shares one notice.
            busy_notices[key] = now + 3.0
            try:
                await asyncio.wait_for(message.channel.send(
                    "Seu painel de CDs já está sendo aberto. Aguarde alguns instantes.",
                    allowed_mentions=discord.AllowedMentions.none(),
                ), timeout=3.0)
            except Exception as error:
                logger.warning(
                    "[cd_panel] aviso de abertura pendente falhou | guild=%s channel=%s type=%s status=%s code=%s",
                    message.guild.id, getattr(message.channel, 'id', 0), type(error).__name__,
                    getattr(error, 'status', 0), getattr(error, 'code', 0),
                )
            return True

        openings.add(key)
        view = None
        sent = None
        stage = 'settings'
        deadline = time.monotonic() + 20.0

        async def bounded(awaitable, phase, seconds=10.0):
            nonlocal stage
            stage = phase
            remaining = max(0.001, deadline - time.monotonic())
            return await asyncio.wait_for(awaitable, timeout=min(seconds, remaining))

        try:
            if self._get_db() is None:
                await bounded(message.channel.send(
                    embed=self._make_embed(
                        "Configuração indisponível",
                        "Não consegui carregar suas configurações agora. Tente novamente em instantes.",
                        ok=False,
                    ),
                    allowed_mentions=discord.AllowedMentions.none(),
                ), 'missing_settings_notice')
                return True
            if await bounded(self._check_prefix_panel_cooldown(message, panel_kind), 'cooldown', 3.0):
                return True

            from .interface.painel_canto import CDPanelView

            views = getattr(self, '_cd_panel_views', None)
            if views is None:
                views = self._cd_panel_views = weakref.WeakValueDictionary()
            view = CDPanelView(self, message.author.id, message.guild.id, timeout=300)
            await bounded(view.refresh(), 'new_settings', 5.0)
            # Match _tts: retire/delete the owner's previous panel before
            # sending a fresh one at the bottom of the conversation. Artifact
            # caches remain shared independently of a Discord message/view.
            try:
                await bounded(self._delete_prefix_panel(message.guild.id, message.author.id, panel_kind),
                              'old_delete', 3.0)
            except Exception as error:
                logger.warning(
                    "[cd_panel] limpeza do painel anterior falhou | guild=%s channel=%s type=%s status=%s code=%s",
                    message.guild.id, getattr(message.channel, 'id', 0), type(error).__name__,
                    getattr(error, 'status', 0), getattr(error, 'code', 0),
                )
            files = view.panel_files()
            emoji_generation = view.emoji_generation
            try:
                sent = await bounded(message.channel.send(
                    view=view,
                    allowed_mentions=discord.AllowedMentions.none(),
                    **({"files": files} if files else {}),
                ), 'new_send', 12.0)
            finally:
                for file in files:
                    file.close()

            # No await between an accepted upload and registering its view.
            view.message = sent
            view.remember_cover()
            self._cd_panel_views[key] = view
            self._public_panel_states[sent.id] = {"panel_kind": panel_kind, "owner_id": message.author.id}
            self._active_prefix_panels[key] = sent
            logger.info(
                "[cd_panel] stage=new_sent guild=%s channel=%s user=%s panel_message=%s elapsed_ms=%.1f",
                message.guild.id, getattr(message.channel, 'id', 0), message.author.id,
                getattr(sent, 'id', 0), (time.monotonic() - received_at) * 1000,
            )
            if view.emoji_generation != emoji_generation:
                # Best-effort enrichment cannot turn an accepted panel into a
                # failed command if a second HTTP edit waits on a rate limit.
                try:
                    await bounded(view._edit_panel(), 'emoji_edit', 3.0)
                except Exception as error:
                    logger.warning(
                        "[cd_panel] atualização de emojis adiada | guild=%s channel=%s type=%s status=%s code=%s",
                        message.guild.id, getattr(message.channel, 'id', 0), type(error).__name__,
                        getattr(error, 'status', 0), getattr(error, 'code', 0),
                    )
            return True
        except asyncio.CancelledError:
            if view is not None and sent is None:
                view.stop()
            self._prefix_panel_cooldowns.pop(key, None)
            raise
        except Exception as error:
            if view is not None and sent is None:
                view.stop()
            self._prefix_panel_cooldowns.pop(key, None)
            logger.warning(
                "[cd_panel] não foi possível abrir o painel | guild=%s channel=%s stage=%s type=%s status=%s code=%s",
                message.guild.id, getattr(message.channel, "id", 0), stage, type(error).__name__,
                getattr(error, "status", 0), getattr(error, "code", 0),
            )
            try:
                retry_hint = await asyncio.wait_for(self._get_panel_prefix_hint(message.guild.id, panel_kind), timeout=2.0)
            except Exception:
                retry_hint = "`_cd`"
            try:
                await asyncio.wait_for(message.channel.send(
                    f"Não consegui abrir o painel de canto agora. Tente {retry_hint} novamente.",
                    allowed_mentions=discord.AllowedMentions.none(),
                ), timeout=3.0)
            except Exception as notice_error:
                logger.warning(
                    "[cd_panel] não foi possível enviar o aviso | guild=%s channel=%s type=%s status=%s code=%s",
                    message.guild.id, getattr(message.channel, "id", 0), type(notice_error).__name__,
                    getattr(notice_error, 'status', 0), getattr(notice_error, 'code', 0),
                )
            return True
        finally:
            openings.discard(key)
            busy_notices.pop(key, None)

    async def _send_prefix_panel(
        self,
        message: discord.Message,
        *,
        panel_type: str,
        target_query: str = "",
        invoked_alias: str = "",
    ) -> bool:
        if not message.guild:
            return False

        panel_kind = "user"
        target_member: discord.Member | None = None
        target_query = str(target_query or "").strip()
        invoked_alias_text = str(invoked_alias or "").strip().lower()
        short_panel_alias = bool(invoked_alias_text) and invoked_alias_text.endswith("p") and not invoked_alias_text.endswith("panel") and not invoked_alias_text.endswith("painel")
        needs_panel_target = panel_type == "user" and short_panel_alias and bool(target_query)
        if not needs_panel_target:
            remember_help_category(getattr(self, "bot", None), message, "voice")

        if panel_type == "user" and target_query:
            # `_p` também pode ser alias do player de música. Só consumimos
            # `_p <algo>` quando o autor é staff e o alvo resolve claramente.
            if not getattr(message.author.guild_permissions, "kick_members", False):
                if short_panel_alias:
                    return False
                await message.channel.send(
                    embed=self._make_embed(
                        "Sem permissão",
                        "Você precisa da permissão `Expulsar Membros` para editar o TTS de outro usuário.",
                        ok=False,
                    ),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return True

            target_member = await self._resolve_member_from_text(message.guild, target_query)
            if target_member is None:
                if short_panel_alias:
                    return False
                await message.channel.send(
                    embed=self._make_embed(
                        "Usuário não encontrado",
                        "Use menção, ID ou nome exato do usuário.",
                        ok=False,
                    ),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return True
            if needs_panel_target:
                remember_help_category(getattr(self, "bot", None), message, "voice")

        if panel_type == "server":
            panel_kind = "server"
            if not message.author.guild_permissions.kick_members:
                embed = self._make_embed(
                    "Sem permissão",
                    "Você precisa da permissão `Expulsar Membros` para abrir o painel do servidor",
                    ok=False,
                )
                await message.channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
                return True
            embed = await self._build_settings_embed(
                message.guild.id,
                message.author.id,
                server=True,
                panel_kind="server",
            )
            view = self._build_panel_view(0, message.guild.id, server=True, timeout=300)
        elif panel_type == "toggle":
            panel_kind = "toggle"
            if not message.author.guild_permissions.kick_members:
                embed = self._make_embed(
                    "Sem permissão",
                    "Você precisa da permissão `Expulsar Membros` para abrir o painel de toggles",
                    ok=False,
                )
                await message.channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
                return True
            guild_ids = getattr(config, "GUILD_IDS", []) or []
            if guild_ids and message.guild.id not in guild_ids:
                return True
            embed = await self._build_toggle_embed(message.guild.id, message.author.id)
            view = self._build_toggle_view(0, message.guild.id, timeout=300)
        elif target_member is not None:
            panel_kind = "launcher_target"
            target_name = self._member_panel_name(target_member)
            embed = self._make_embed("TTS", TTS_LAUNCHER_DESCRIPTION, ok=True)
            view = self._build_public_tts_launcher_view(
                message.guild.id,
                owner_id=message.author.id,
                target_user_id=target_member.id,
                target_user_name=target_name,
            )
        else:
            panel_kind = "launcher"
            embed = self._make_embed(
                "TTS",
                TTS_LAUNCHER_DESCRIPTION,
                ok=True,
            )
            view = self._build_public_tts_launcher_view(
                message.guild.id,
                owner_id=message.author.id,
            )

        if await self._check_prefix_panel_cooldown(message, panel_kind):
            return True

        await self._delete_prefix_panel(message.guild.id, message.author.id, panel_kind)

        content, send_embed, send_view = self._prepare_panel_payload(embed=embed, view=view)
        sent = await message.channel.send(
            content=content,
            embed=send_embed,
            view=send_view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        view.message = sent
        self._public_panel_states[sent.id] = {
            "panel_kind": "launcher" if panel_kind == "launcher_target" else panel_kind,
            "owner_id": message.author.id,
            "target_user_id": int(getattr(target_member, "id", 0) or 0) if target_member is not None else None,
            "target_user_name": self._member_panel_name(target_member) if target_member is not None else None,
        }
        self._active_prefix_panels[self._prefix_panel_key(message.guild.id, message.author.id, panel_kind)] = sent
        return True

    async def _leave_from_panel(self, interaction: discord.Interaction):
        vc = self._get_voice_client_for_guild(interaction.guild)
        actual_channel = self._get_bot_voice_state_channel(interaction.guild)
        active_channel = getattr(vc, "channel", None) if vc and self._voice_client_is_connected(vc) else actual_channel
        if active_channel is None:
            await interaction.response.send_message(
                embed=self._make_embed("Nada para desconectar", "O bot não está conectado em nenhum canal de voz agora.", ok=False),
                ephemeral=True,
            )
            return

        user_voice = getattr(interaction.user, "voice", None)
        if user_voice is None or user_voice.channel is None:
            await interaction.response.send_message(
                embed=self._make_embed("Entre em uma call", "Você precisa estar em uma call para usar esse botão.", ok=False),
                ephemeral=True,
            )
            return

        if active_channel and user_voice.channel.id != active_channel.id and not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message(
                embed=self._make_embed("Canal diferente", "Você precisa estar na mesma call do bot, ou ter `Gerenciar Servidor`.", ok=False),
                ephemeral=True,
            )
            return

        left = await self._disconnect_and_clear(interaction.guild, command_id=getattr(interaction, "id", None))
        if left is None:
            return
        if left is _VoiceLeaveResult.UNCONFIRMED:
            await interaction.response.send_message(
                embed=self._make_embed("Saída não confirmada", "Tente sair da call novamente.", ok=False),
                ephemeral=True,
            )
            return
        if left is _VoiceLeaveResult.OTHER_SESSION:
            await interaction.response.send_message(
                embed=self._make_embed(
                    "Sessão preservada", "Ainda há uma sessão de voz. Não consegui confirmar a saída.", ok=False,
                ),
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            embed=self._make_embed("Bot desconectado", "Saí da call e limpei a fila de TTS.", ok=True),
            ephemeral=True,
        )



    @app_commands.command(name="status", description="Mostra o status atual do TTS ou copia a configuração de outro usuário")
    @app_commands.describe(acao="Escolha se quer ver o seu status, mostrar o de outro usuário ou copiar a configuração dele", usuario="Usuário alvo quando a ação envolver outro usuário")
    @app_commands.choices(acao=STATUS_ACTION_CHOICES)
    async def status(
        self,
        interaction: discord.Interaction,
        acao: app_commands.Choice[str] | None = None,
        usuario: discord.Member | None = None,
    ):
        if not await self._require_guild(interaction):
            return

        db = self._get_db()
        if db is None:
            await self._respond(interaction, embed=self._make_embed("Banco indisponível", "Não consegui acessar o banco de dados agora.", ok=False), ephemeral=True)
            return

        action_value = str(getattr(acao, "value", "self") or "self")
        if action_value == "self":
            await self._defer_ephemeral(interaction)
        elif not interaction.response.is_done():
            await interaction.response.defer(ephemeral=False)

        if action_value == "show_other":
            if usuario is None:
                await self._respond(interaction, embed=self._make_embed("Usuário obrigatório", "Escolha um usuário para mostrar o status público dele no chat.", ok=False), ephemeral=True)
                return
            embed = await self._build_status_embed(
                interaction.guild.id,
                usuario.id,
                viewer_user_id=interaction.user.id,
                target_user_name=self._member_panel_name(usuario),
                public=True,
            )
            embed.description = f"{self._member_panel_name(interaction.user)} mostrou no chat o status de TTS de {self._member_panel_name(usuario)}."
            await self._respond(interaction, embed=embed, ephemeral=False)
            return

        if action_value == "copy_other":
            if usuario is None:
                await self._respond(interaction, embed=self._make_embed("Usuário obrigatório", "Escolha um usuário para copiar as configurações de TTS dele.", ok=False), ephemeral=True)
                return
            if usuario.id == interaction.user.id:
                await self._respond(interaction, embed=self._make_embed("Escolha outro usuário", "Você já está usando as suas próprias configurações. Escolha outro usuário para copiar as configurações dele.", ok=False), ephemeral=True)
                return

            resolved = await self._maybe_await(db.resolve_tts(interaction.guild.id, usuario.id))
            resolved = resolved or {}
            copied_engine = str(resolved.get('engine', 'gtts') or 'gtts').lower().replace('-', '_')
            if copied_engine in {'gcloud', 'google', 'google_cloud', 'googlecloud', 'google_tts'}:
                copied_engine = 'gtts'
            await self._set_user_tts_and_refresh(
                interaction.guild.id,
                interaction.user.id,
                engine=copied_engine,
                voice=str(resolved.get('edge_voice', resolved.get('voice', 'pt-BR-FranciscaNeural')) or 'pt-BR-FranciscaNeural'),
                language=str(resolved.get('gtts_language', resolved.get('language', 'pt-br')) or 'pt-br'),
                rate=str(resolved.get('edge_rate', resolved.get('rate', '+0%')) or '+0%'),
                pitch=str(resolved.get('edge_pitch', resolved.get('pitch', '+0Hz')) or '+0Hz'),
            )

            embed = self._make_embed(
                "Configurações copiadas",
                f"{self._member_panel_name(interaction.user)} copiou as configurações de TTS de {self._member_panel_name(usuario)}.",
                ok=True,
            )
            embed.add_field(name="Engine", value=f"`{copied_engine}`", inline=True)
            embed.add_field(name="Voz do Edge", value=f"`{resolved.get('edge_voice', resolved.get('voice', 'pt-BR-FranciscaNeural'))}`", inline=True)
            embed.add_field(name="Idioma do gTTS", value=f"`{resolved.get('gtts_language', resolved.get('language', 'pt-br'))}`", inline=True)
            embed.add_field(name="Velocidade do Edge", value=f"`{resolved.get('edge_rate', resolved.get('rate', '+0%'))}`", inline=True)
            embed.add_field(name="Tom do Edge", value=f"`{resolved.get('edge_pitch', resolved.get('pitch', '+0Hz'))}`", inline=True)
            await self._respond(interaction, embed=embed, ephemeral=False)
            return

        embed = await self._build_status_embed(
            interaction.guild.id,
            interaction.user.id,
            viewer_user_id=interaction.user.id,
            target_user_name=self._member_panel_name(interaction.user),
            public=False,
        )
        view = self._build_status_view(
            interaction.user.id,
            interaction.guild.id,
            target_user_id=interaction.user.id,
            target_user_name=self._member_panel_name(interaction.user),
        )
        msg = await self._respond(interaction, embed=embed, view=view, ephemeral=True)
        if isinstance(view, TTSStatusView):
            view.attach_message(msg)
        else:
            view.message = msg

    # O antigo /tts usuario foi removido. Staff deve usar o comando prefixado
    # `_tts <usuário>` (ou aliases legados) abre o painel de outro membro.
    async def _legacy_usuario_slash_removed(self, interaction: discord.Interaction, usuario: discord.Member, acao: app_commands.Choice[str]):
        if not await self._require_guild(interaction):
            return
        if not await self._require_kick_members(interaction):
            return
        db = self._get_db()
        if db is None:
            await self._respond(interaction, embed=self._make_embed("Banco indisponível", "Não consegui acessar o banco de dados agora.", ok=False), ephemeral=True)
            return

        target_name = self._member_panel_name(usuario)
        action_value = str(getattr(acao, "value", "") or "")

        if action_value == "spoken_name":
            current_value = self._get_saved_spoken_name(interaction.guild.id, usuario.id)
            await interaction.response.send_modal(
                SpokenNameModal(
                    self,
                    None,
                    target_user_id=usuario.id,
                    target_user_name=target_name,
                    current_value=current_value,
                )
            )
            return

        await self._defer_ephemeral(interaction)

        if action_value == "reset":
            if not hasattr(db, "reset_user_tts"):
                await self._respond(interaction, embed=self._make_embed("Função indisponível", "Esse banco ainda não suporta resetar as configurações do usuário.", ok=False), ephemeral=True)
                return
            await self._reset_user_tts_and_refresh(interaction.guild.id, usuario.id)
            embed = await self._build_settings_embed(
                interaction.guild.id,
                usuario.id,
                server=False,
                panel_kind="user",
                target_user_name=target_name,
                viewer_user_id=interaction.user.id,
            )
            await self._respond(interaction, embed=embed, ephemeral=True)
            await interaction.followup.send(
                embed=self._make_embed("Configurações resetadas", f"As configurações de TTS de {target_name} agora seguem os padrões do servidor.", ok=True),
                ephemeral=True,
            )
            return

        embed = await self._build_settings_embed(
            interaction.guild.id,
            usuario.id,
            server=False,
            panel_kind="user",
            target_user_name=target_name,
            viewer_user_id=interaction.user.id,
        )
        view = self._build_panel_view(
            interaction.user.id,
            interaction.guild.id,
            server=False,
            target_user_id=usuario.id,
            target_user_name=target_name,
        )
        msg = await self._respond(interaction, embed=embed, view=view, ephemeral=True)
        if isinstance(view, TTSStatusView):
            view.attach_message(msg)
        else:
            view.message = msg


    @server.command(name="menu", description="Abre um painel guiado para configurar o TTS do servidor")
    async def server_menu(self, interaction: discord.Interaction):
        await self._defer_ephemeral(interaction)
        if not await self._require_guild(interaction):
            return
        if not await self._require_kick_members(interaction):
            return

        embed = await self._build_settings_embed(
            interaction.guild.id,
            interaction.user.id,
            server=True,
            panel_kind="server",
        )
        view = self._build_panel_view(interaction.user.id, interaction.guild.id, server=True)
        msg = await self._respond(
            interaction,
            embed=embed,
            view=view,
            ephemeral=True,
        )
        view.message = msg

    async def toggle_menu(self, interaction: discord.Interaction):
        await self._defer_ephemeral(interaction)
        if not await self._require_guild(interaction):
            return
        if not await self._require_toggle_allowed_guild(interaction):
            return
        if not await self._require_kick_members(interaction):
            return
        embed = await self._build_toggle_embed(interaction.guild.id, interaction.user.id)
        view = self._build_toggle_view(interaction.user.id, interaction.guild.id)
        msg = await self._respond(interaction, embed=embed, view=view, ephemeral=True)
        if isinstance(view, TTSStatusView):
            view.attach_message(msg)
        else:
            view.message = msg


async def setup(bot: commands.Bot):
    await bot.add_cog(TTSVoice(bot))
