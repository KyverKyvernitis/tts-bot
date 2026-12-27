import contextlib
import asyncio
import base64
import concurrent.futures
import errno
import hashlib
import html
import json
import inspect
import os
import re
import shutil
import stat
import tempfile
import threading
import time
import logging
import math
import urllib.request
import uuid
from collections import OrderedDict, deque
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

import discord
import aiohttp
import requests
from .providers_rust import enabled as _native_providers_enabled

if _native_providers_enabled():
    edge_tts = None
    gTTS = None
    # Legacy transport branches remain available for version rollback, but
    # importing the native runtime never imports a Python provider engine.
    class gTTSError(RuntimeError):
        pass
else:
    import edge_tts
    from gtts import gTTS
    from gtts.tts import gTTSError


import config
from cogs.musica.runtime_telefone.agente.efeitos import (
    TTS_EFFECT_ENGINES,
    TTS_NIGHTCORE_MULTIPLIERS,
    TTS_SLOWED_MULTIPLIERS,
    filtros_tts,
    normalizar_efeitos_tts,
    payload_efeitos_tts,
)
from cogs.musica.integracoes.tts import (
    agendar_idle_musica,
    deve_adiar_auto_leave_tts,
    deve_rotear_tts_para_agente,
    cliente_voz_pertence_musica,
    motivo_bloqueio_streaming_local,
    musica_ativa,
    preparar_cliente_voz_tts,
    preparar_fallback_local_apos_rota_musical,
    roteador_suporta_tts,
    roteador_suporta_preparo_tts,
    permite_streaming_tts_mixer_local,
    tocar_tts_via_roteador,
    bloqueio_tts_direto_por_musica,
    cancelar_tts_remoto,
    rotear_item_tts_para_musica,
    resposta_tts_remoto_confirmada,
)

from .edge_endpoint import configure_edge_endpoint, edge_endpoint_scope, telemetry as edge_endpoint_telemetry
from .first_audio import enabled_for as tts_first_audio_enabled_for
from .edge_rate_limit import EdgeRateLimitPolicy
from .edge_sources import EdgeSourcePool, EdgeSourceUnavailable, bound_communicate
from .helpers import validate_voice
from .performance import performance_hash
from .singing_errors import PhoneWorkerResponseError, request_scoped_worker_rejection, singing_failure_code
from .melodies import DEFAULT_MELODY_ID, score_for_melody, preview_text_for_melody, arrangement_for_melody
from .arrangement_audio import ArrangementAudioMixin, execution_arrangement, frozen_arrangement, arrangement_cache_identity, arrangement_profile_identity
from .ttv import DEFAULT_LANGUAGE, DEFAULT_VOICE_ID, get_voice, normalize_language, normalize_pitch, normalize_speech_rate, resolve_preferences, worker_voice_details
from .runtime import MemoryBudget, PathLeases, ReplayBuffer, StreamJob, split_text, wait_writable, unlink_if_unlocked, await_physical_completion, cancel_task_once
from .streaming import SharedSynthesisMixin
from .fluxo_rust import FalhaFilaRust
from .routing import RouteMeasurements
from .prepared import PreparedOpusCache
from .uso_para_anuncios import registrar_reproducao_tts, registrar_uso_tts
from .utils.ffmpeg import compose_audio_filters

try:
    import fcntl
except ImportError:  # pragma: no cover - FIFO fast path is POSIX-only.
    fcntl = None


GTTS_DEFAULT_LANGUAGE = getattr(config, "GTTS_DEFAULT_LANGUAGE", "pt")
TTS_IDLE_DISCONNECT_SECONDS = int(getattr(config, "TTS_IDLE_DISCONNECT_SECONDS", 240))
TTS_AUDIO_CACHE_SIZE = max(1, int(getattr(config, "TTS_AUDIO_CACHE_SIZE", 128)))
TTS_AUDIO_CACHE_TTL_SECONDS = int(getattr(config, "TTS_AUDIO_CACHE_TTL_SECONDS", 900))
TTS_DEBUG_LOGS = bool(getattr(config, "TTS_DEBUG_LOGS", False))
TTS_WARM_HOLD_SECONDS = float(getattr(config, "TTS_WARM_HOLD_SECONDS", 30))
TTS_QUEUE_MAXSIZE = max(1, int(getattr(config, "TTS_QUEUE_MAXSIZE", 20)))
TTS_SYNTH_CONCURRENCY = max(1, int(getattr(config, "TTS_SYNTH_CONCURRENCY", 3)))
TTS_EDGE_TIMEOUT_SECONDS = max(1.0, float(getattr(config, "TTS_EDGE_TIMEOUT_SECONDS", 10)))
TTS_EDGE_CONNECT_TIMEOUT_SECONDS = max(1, int(getattr(config, "TTS_EDGE_CONNECT_TIMEOUT_SECONDS", 4)))
TTS_EDGE_RECEIVE_TIMEOUT_SECONDS = max(1, int(getattr(config, "TTS_EDGE_RECEIVE_TIMEOUT_SECONDS", 15)))
TTS_EDGE_VPS_FAST_PATH_ENABLED = bool(getattr(config, "TTS_EDGE_VPS_FAST_PATH_ENABLED", True))
TTS_EDGE_STREAMING_ENABLED = bool(getattr(config, "TTS_EDGE_STREAMING_ENABLED", True))
TTS_EDGE_STREAM_FIRST_AUDIO_TIMEOUT_SECONDS = max(1.0, float(getattr(config, "TTS_EDGE_STREAM_FIRST_AUDIO_TIMEOUT_SECONDS", 4.0)))
TTS_EDGE_PHONE_FIRST_AUDIO_TIMEOUT_SECONDS = min(4.0, max(1.5, float(getattr(config, "TTS_EDGE_PHONE_FIRST_AUDIO_TIMEOUT_SECONDS", 3.0))))
TTS_EDGE_STREAM_TOTAL_TIMEOUT_SECONDS = max(
    TTS_EDGE_STREAM_FIRST_AUDIO_TIMEOUT_SECONDS,
    float(getattr(config, "TTS_EDGE_STREAM_TOTAL_TIMEOUT_SECONDS", 30.0)),
)
TTS_EDGE_STREAM_PREBUFFER_MS = min(1200, max(100, int(getattr(config, "TTS_EDGE_STREAM_PREBUFFER_MS", 220))))
TTS_EDGE_STREAM_QUEUE_MAX_CHUNKS = min(128, max(8, int(getattr(config, "TTS_EDGE_STREAM_QUEUE_MAX_CHUNKS", 64))))
TTS_EDGE_STREAM_CHUNK_BYTES = min(64 * 1024, max(4 * 1024, int(getattr(config, "TTS_EDGE_STREAM_CHUNK_BYTES", 16 * 1024))))
TTS_EDGE_STREAM_PIPE_OPEN_TIMEOUT_SECONDS = max(2.0, float(getattr(config, "TTS_EDGE_STREAM_PIPE_OPEN_TIMEOUT_SECONDS", 10.0)))
TTS_EDGE_STREAM_PIPE_BYTES = min(1024 * 1024, max(64 * 1024, int(getattr(config, "TTS_EDGE_STREAM_PIPE_BYTES", 128 * 1024))))
TTS_EDGE_STREAM_CACHE_BUFFER_BYTES = min(1024 * 1024, max(16 * 1024, int(getattr(config, "TTS_EDGE_STREAM_CACHE_BUFFER_BYTES", 128 * 1024))))
TTS_EDGE_STREAM_CACHE_MEMORY_MAX_BYTES = min(
    8 * 1024 * 1024,
    max(256 * 1024, int(getattr(config, "TTS_EDGE_STREAM_CACHE_MEMORY_MAX_BYTES", 2 * 1024 * 1024))),
)
TTS_EDGE_ADAPTIVE_PREBUFFER_ENABLED = bool(getattr(config, "TTS_EDGE_ADAPTIVE_PREBUFFER_ENABLED", True))
TTS_EDGE_ADAPTIVE_PREBUFFER_MIN_MS = min(TTS_EDGE_STREAM_PREBUFFER_MS, max(100, int(getattr(config, "TTS_EDGE_ADAPTIVE_PREBUFFER_MIN_MS", 160))))
TTS_EDGE_ADAPTIVE_PREBUFFER_MAX_MS = max(TTS_EDGE_STREAM_PREBUFFER_MS, min(1200, int(getattr(config, "TTS_EDGE_ADAPTIVE_PREBUFFER_MAX_MS", 400))))
TTS_EDGE_ADAPTIVE_PREBUFFER_STABLE_STREAMS = max(4, int(getattr(config, "TTS_EDGE_ADAPTIVE_PREBUFFER_STABLE_STREAMS", 20)))
TTS_EDGE_STREAM_STALL_THRESHOLD_MS = max(20.0, float(getattr(config, "TTS_EDGE_STREAM_STALL_THRESHOLD_MS", 35.0)))
TTS_EDGE_FFMPEG_MP3_INPUT_HINT_ENABLED = bool(getattr(config, "TTS_EDGE_FFMPEG_MP3_INPUT_HINT_ENABLED", True))
TTS_STREAM_FFMPEG_PROBESIZE_BYTES = min(16384, max(32, int(getattr(config, "TTS_STREAM_FFMPEG_PROBESIZE_BYTES", 512))))
TTS_EDGE_CIRCUIT_BREAKER_ENABLED = bool(getattr(config, "TTS_EDGE_CIRCUIT_BREAKER_ENABLED", True))
TTS_EDGE_CIRCUIT_BREAKER_FAILURES = max(2, int(getattr(config, "TTS_EDGE_CIRCUIT_BREAKER_FAILURES", 3)))
TTS_EDGE_CIRCUIT_BREAKER_COOLDOWN_SECONDS = max(5.0, float(getattr(config, "TTS_EDGE_CIRCUIT_BREAKER_COOLDOWN_SECONDS", 15.0)))
TTS_EDGE_RATE_LIMIT_COOLDOWN_SECONDS = max(30.0, float(getattr(config, "TTS_EDGE_RATE_LIMIT_COOLDOWN_SECONDS", 90.0)))
TTS_EDGE_SOURCE_IPS = getattr(config, "TTS_EDGE_SOURCE_IPS", "")
TTS_EDGE_PREFETCH_CONCURRENCY = min(
    TTS_SYNTH_CONCURRENCY,
    max(1, int(getattr(config, "TTS_EDGE_PREFETCH_CONCURRENCY", max(1, TTS_SYNTH_CONCURRENCY - 1)))),
)
TTS_GTTS_CONCURRENCY = max(1, int(getattr(config, "TTS_GTTS_CONCURRENCY", 2)))
TTS_GTTS_PREFETCH_CONCURRENCY = max(0, min(TTS_GTTS_CONCURRENCY - 1, int(getattr(config, "TTS_GTTS_PREFETCH_CONCURRENCY", 1))))
TTS_GTTS_TIMEOUT_SECONDS = max(5.0, float(getattr(config, "TTS_GTTS_TIMEOUT_SECONDS", 20.0)))
TTS_GTTS_CONNECT_TIMEOUT_SECONDS = max(0.5, float(getattr(config, "TTS_GTTS_CONNECT_TIMEOUT_SECONDS", 3.5)))
TTS_GTTS_READ_TIMEOUT_SECONDS = max(1.0, float(getattr(config, "TTS_GTTS_READ_TIMEOUT_SECONDS", 8.0)))
TTS_GTTS_PERSISTENT_SESSION_ENABLED = bool(getattr(config, "TTS_GTTS_PERSISTENT_SESSION_ENABLED", True))
TTS_GTTS_SESSION_TTL_SECONDS = max(10.0, float(getattr(config, "TTS_GTTS_SESSION_TTL_SECONDS", 90.0)))
TTS_GTTS_SESSION_MAX_REQUESTS = max(4, int(getattr(config, "TTS_GTTS_SESSION_MAX_REQUESTS", 256)))
TTS_GTTS_STREAMING_ENABLED = bool(getattr(config, "TTS_GTTS_STREAMING_ENABLED", True))
TTS_GTTS_STREAM_MIN_CHARS = max(1, int(getattr(config, "TTS_GTTS_STREAM_MIN_CHARS", 1)))
TTS_GTTS_STREAM_FIRST_AUDIO_TIMEOUT_SECONDS = max(
    1.0,
    float(getattr(config, "TTS_GTTS_STREAM_FIRST_AUDIO_TIMEOUT_SECONDS", 6.0)),
)
TTS_PERSISTENT_STATS_FLUSH_SECONDS = max(
    0.05,
    float(getattr(config, "TTS_PERSISTENT_STATS_FLUSH_SECONDS", 0.5)),
)
TTS_FFMPEG_PRIME_ENABLED = bool(getattr(config, "TTS_FFMPEG_PRIME_ENABLED", True))
TTS_FFMPEG_PRIME_TIMEOUT_SECONDS = max(
    0.25,
    float(getattr(config, "TTS_FFMPEG_PRIME_TIMEOUT_SECONDS", 1.5)),
)
# O stream WAV do Piper vem do celular e precisa de uma janela maior
# para o primeiro frame do FFmpeg. Os demais motores mantêm 1,5 s.
TTS_PIPER_FFMPEG_PRIME_TIMEOUT_SECONDS = max(
    TTS_FFMPEG_PRIME_TIMEOUT_SECONDS,
    min(float(getattr(config, "TTS_PIPER_WORKER_TIMEOUT_SECONDS", 35.0)), float(getattr(config, "TTS_PIPER_FFMPEG_PRIME_TIMEOUT_SECONDS", 5.0))),
)
TTS_CACHE_MAINTENANCE_DELAY_SECONDS = max(
    0.1,
    float(getattr(config, "TTS_CACHE_MAINTENANCE_DELAY_SECONDS", 0.75)),
)
TTS_LATENCY_SAMPLE_WINDOW = min(2048, max(32, int(getattr(config, "TTS_LATENCY_SAMPLE_WINDOW", 256))))
TTS_PLAYBACK_TIMEOUT_BASE_SECONDS = max(5.0, float(getattr(config, "TTS_PLAYBACK_TIMEOUT_BASE_SECONDS", 12.0)))
TTS_PLAYBACK_TIMEOUT_PER_CHAR_SECONDS = max(0.0, float(getattr(config, "TTS_PLAYBACK_TIMEOUT_PER_CHAR_SECONDS", 0.08)))
TTS_PLAYBACK_TIMEOUT_MAX_SECONDS = max(TTS_PLAYBACK_TIMEOUT_BASE_SECONDS, float(getattr(config, "TTS_PLAYBACK_TIMEOUT_MAX_SECONDS", 120.0)))
TTS_VOICE_HARD_RESET_COOLDOWN_SECONDS = max(5.0, float(getattr(config, "TTS_VOICE_HARD_RESET_COOLDOWN_SECONDS", 25.0)))
TTS_CACHEABLE_TEXT_MAX_LENGTH = max(64, int(getattr(config, "TTS_CACHEABLE_TEXT_MAX_LENGTH", 320)))
TTS_CACHEABLE_TEXT_HARD_MAX_LENGTH = max(TTS_CACHEABLE_TEXT_MAX_LENGTH, int(getattr(config, "TTS_CACHEABLE_TEXT_HARD_MAX_LENGTH", 1200)))
TTS_LONG_TEXT_CACHE_MIN_REPEATS = max(1, int(getattr(config, "TTS_LONG_TEXT_CACHE_MIN_REPEATS", 2)))
TTS_TEMP_PRUNE_INTERVAL_SECONDS = max(5.0, float(getattr(config, "TTS_TEMP_PRUNE_INTERVAL_SECONDS", 20)))
TTS_CACHE_INDEX_SWEEP_INTERVAL_SECONDS = max(5.0, float(getattr(config, "TTS_CACHE_INDEX_SWEEP_INTERVAL_SECONDS", 30.0)))
TTS_CACHE_INDEX_SWEEP_MAX_ENTRIES = max(4, int(getattr(config, "TTS_CACHE_INDEX_SWEEP_MAX_ENTRIES", 32) or 32))
TTS_BOOT_WARMUP_ENABLED = bool(getattr(config, "TTS_BOOT_WARMUP_ENABLED", True))
TTS_ENGINE_ALERT_COOLDOWN_SECONDS = max(60.0, float(getattr(config, "TTS_ENGINE_ALERT_COOLDOWN_SECONDS", 900)))
TTS_ENGINE_FAILURE_ALERT_THRESHOLD = max(1, int(getattr(config, "TTS_ENGINE_FAILURE_ALERT_THRESHOLD", 3)))
TTS_ENGINE_SLOW_WARN_SECONDS = max(1.0, float(getattr(config, "TTS_ENGINE_SLOW_WARN_SECONDS", 8.0)))
TTS_OPUS_PLAYBACK_ENABLED = bool(getattr(config, "TTS_OPUS_PLAYBACK_ENABLED", True))
TTS_OPUS_PLAYBACK_COPY_CODEC = bool(getattr(config, "TTS_OPUS_PLAYBACK_COPY_CODEC", True))
WORKER_VOICE_AGENT_DIRECT_TTS_PREBUILD_MAX_MB = max(1, int(getattr(config, "WORKER_VOICE_AGENT_DIRECT_TTS_PREBUILD_MAX_MB", 8) or 8))
TTS_FFMPEG_BEFORE_OPTIONS = getattr(config, "TTS_FFMPEG_BEFORE_OPTIONS", "-nostdin")
TTS_FFMPEG_OPTIONS = str(getattr(config, "TTS_FFMPEG_OPTIONS", "-vn -loglevel error") or "-vn -loglevel error").strip()
TTS_TEMP_DIR = os.path.abspath(str(getattr(config, "TTS_TEMP_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "tmp_audio")) or os.path.join(os.path.dirname(os.path.abspath(__file__)), "tmp_audio")).strip() or os.path.join(os.path.dirname(os.path.abspath(__file__)), "tmp_audio"))
TTS_TEMP_MAX_MB = max(64, int(getattr(config, "TTS_TEMP_MAX_MB", 256)))
TTS_TEMP_MAX_FILES = max(32, int(getattr(config, "TTS_TEMP_MAX_FILES", 256)))
TTS_TEMP_MAX_BYTES = TTS_TEMP_MAX_MB * 1024 * 1024
TTS_TURBO_BENCHMARK_ENABLED = bool(getattr(config, "TTS_TURBO_BENCHMARK_ENABLED", True))
TTS_TURBO_BENCHMARK_GUILD_ID = int(getattr(config, "TTS_TURBO_BENCHMARK_GUILD_ID", 927002914449424404) or 927002914449424404)
TTS_TURBO_BENCHMARK_TRIGGER_TEXT = str(getattr(config, "TTS_TURBO_BENCHMARK_TRIGGER_TEXT", "teste") or "teste").strip().lower() or "teste"
TTS_TURBO_BENCHMARK_TIMEOUT_SECONDS = max(1.5, float(getattr(config, "TTS_TURBO_BENCHMARK_TIMEOUT_SECONDS", 12.0) or 12.0))
TTS_TURBO_BENCHMARK_MAX_AUDIO_MB = max(1, int(getattr(config, "TTS_TURBO_BENCHMARK_MAX_AUDIO_MB", 4) or 4))
TTS_PIPER_EXPERIMENT_ENABLED = bool(getattr(config, "TTS_PIPER_EXPERIMENT_ENABLED", True))
TTS_PIPER_EXPERIMENT_GUILD_ID = int(getattr(config, "TTS_PIPER_EXPERIMENT_GUILD_ID", 0) or 0)
TTS_PIPER_EXPERIMENT_PREFIX = str(getattr(config, "TTS_PIPER_EXPERIMENT_PREFIX", "%") or "%").strip() or "%"
TTS_PIPER_EXPERIMENT_ENGINE = str(getattr(config, "TTS_PIPER_EXPERIMENT_ENGINE", "android_native") or "android_native").strip().lower().replace("-", "_") or "android_native"
TTS_PIPER_WORKER_TIMEOUT_SECONDS = max(1.0, float(getattr(config, "TTS_PIPER_WORKER_TIMEOUT_SECONDS", 35.0) or 35.0))
TTS_PIPER_STREAM_IDLE_TIMEOUT_SECONDS = max(3.0, float(getattr(config, "TTS_PIPER_STREAM_IDLE_TIMEOUT_SECONDS", 15.0) or 15.0))
TTS_PIPER_MAX_TEXT_LENGTH = max(16, int(getattr(config, "TTS_PIPER_MAX_TEXT_LENGTH", 600) or 600))
TTS_PIPER_MAX_AUDIO_MB = max(1, int(getattr(config, "TTS_PIPER_MAX_AUDIO_MB", 8) or 8))
TTS_PIPER_MODEL_NAME = config.TTS_PIPER_MODEL_NAME
TTS_PIPER_VPS_CACHE_SIZE = max(32, int(getattr(config, "TTS_PIPER_VPS_CACHE_SIZE", 2048) or 2048))
TTS_PIPER_VPS_CACHE_MAX_MB = max(64, int(getattr(config, "TTS_PIPER_VPS_CACHE_MAX_MB", 2048) or 2048))
TTS_PIPER_VPS_CACHE_MAX_BYTES = TTS_PIPER_VPS_CACHE_MAX_MB * 1024 * 1024
TTS_TURBO_WORKER_CACHE_ENABLED = bool(getattr(config, "TTS_TURBO_WORKER_CACHE_ENABLED", True))
TTS_TURBO_WORKER_CACHE_LOOKUP_TIMEOUT_SECONDS = max(0.15, float(getattr(config, "TTS_TURBO_WORKER_CACHE_LOOKUP_TIMEOUT_SECONDS", 0.65) or 0.65))
TTS_TURBO_WORKER_CACHE_STORE_TIMEOUT_SECONDS = max(0.5, float(getattr(config, "TTS_TURBO_WORKER_CACHE_STORE_TIMEOUT_SECONDS", 2.5) or 2.5))
TTS_TURBO_WORKER_CACHE_MAX_AUDIO_MB = max(1, int(getattr(config, "TTS_TURBO_WORKER_CACHE_MAX_AUDIO_MB", 8) or 8))
TTS_TURBO_WORKER_CACHE_STORE_BACKGROUND = bool(getattr(config, "TTS_TURBO_WORKER_CACHE_STORE_BACKGROUND", True))
TTS_TURBO_WORKER_CACHE_STORE_CONCURRENCY = max(1, int(getattr(config, "TTS_TURBO_WORKER_CACHE_STORE_CONCURRENCY", 1) or 1))
TTS_TURBO_WORKER_CACHE_STORE_MAX_PENDING = max(TTS_TURBO_WORKER_CACHE_STORE_CONCURRENCY, int(getattr(config, "TTS_TURBO_WORKER_CACHE_STORE_MAX_PENDING", 6) or 6))
TTS_TURBO_WORKER_CACHE_MISS_COOLDOWN_SECONDS = max(1.0, float(getattr(config, "TTS_TURBO_WORKER_CACHE_MISS_COOLDOWN_SECONDS", 45.0) or 45.0))
TTS_TURBO_WORKER_CACHE_ERROR_COOLDOWN_SECONDS = max(1.0, float(getattr(config, "TTS_TURBO_WORKER_CACHE_ERROR_COOLDOWN_SECONDS", 10.0) or 10.0))
TTS_TURBO_WORKER_CACHE_INDEX_MAX_ENTRIES = max(128, int(getattr(config, "TTS_TURBO_WORKER_CACHE_INDEX_MAX_ENTRIES", 4096) or 4096))
TTS_WORKER_AGENT_ENABLED = bool(getattr(config, "TTS_WORKER_AGENT_ENABLED", True))
TTS_WORKER_AGENT_HEALTH_INTERVAL_SECONDS = max(5.0, float(getattr(config, "TTS_WORKER_AGENT_HEALTH_INTERVAL_SECONDS", 20.0) or 20.0))
TTS_WORKER_AGENT_HEALTH_TIMEOUT_SECONDS = max(0.4, float(getattr(config, "TTS_WORKER_AGENT_HEALTH_TIMEOUT_SECONDS", 2.5) or 2.5))
TTS_WORKER_AGENT_STALE_SECONDS = max(TTS_WORKER_AGENT_HEALTH_INTERVAL_SECONDS + 5.0, float(getattr(config, "TTS_WORKER_AGENT_STALE_SECONDS", 75.0) or 75.0))
TTS_WORKER_AGENT_FAILURE_THRESHOLD = max(1, int(getattr(config, "TTS_WORKER_AGENT_FAILURE_THRESHOLD", 2) or 2))
TTS_WORKER_AGENT_FAILURE_COOLDOWN_SECONDS = max(5.0, float(getattr(config, "TTS_WORKER_AGENT_FAILURE_COOLDOWN_SECONDS", 45.0) or 45.0))
TTS_WORKER_AGENT_SYNTH_TIMEOUT_SECONDS = max(2.0, float(getattr(config, "TTS_WORKER_AGENT_SYNTH_TIMEOUT_SECONDS", 10.0) or 10.0))
TTS_WORKER_AGENT_BUSY_RETRY_ATTEMPTS = max(0, int(getattr(config, "TTS_WORKER_AGENT_BUSY_RETRY_ATTEMPTS", 2) or 2))
TTS_WORKER_AGENT_BUSY_RETRY_DELAY_SECONDS = max(0.05, float(getattr(config, "TTS_WORKER_AGENT_BUSY_RETRY_DELAY_SECONDS", 0.35) or 0.35))
TTS_WORKER_AGENT_MAX_AUDIO_MB = max(1, int(getattr(config, "TTS_WORKER_AGENT_MAX_AUDIO_MB", 8) or 8))
TTS_WORKER_AGENT_MAX_TEXT_LENGTH = max(64, int(getattr(config, "TTS_WORKER_AGENT_MAX_TEXT_LENGTH", 1200) or 1200))
TTS_TETO_MAX_TEXT_LENGTH = max(16, int(getattr(config, "TTS_TETO_MAX_TEXT_LENGTH", 180) or 180))
TTS_TETO_WORKER_TIMEOUT_SECONDS = max(2.0, float(getattr(config, "TTS_TETO_WORKER_TIMEOUT_SECONDS", 120.0) or 120.0))
TTS_TETO_MAX_AUDIO_MB = max(1, int(getattr(config, "TTS_TETO_MAX_AUDIO_MB", 8) or 8))
TTS_TETO_DEFAULT_PITCH_SEMITONES = max(
    -4.0, min(4.0, float(getattr(config, "TTS_TETO_DEFAULT_PITCH_SEMITONES", 0.0)))
)
TTS_WORKER_AGENT_PREFERRED_ENGINE = str(getattr(config, "TTS_WORKER_AGENT_PREFERRED_ENGINE", "auto") or "auto").strip().lower().replace("-", "_") or "auto"
TTS_WORKER_AGENT_HEALTH_FAILURE_THRESHOLD = max(1, int(getattr(config, "TTS_WORKER_AGENT_HEALTH_FAILURE_THRESHOLD", 3) or 3))
TTS_WORKER_AGENT_RAW_AUDIO_ENABLED = bool(getattr(config, "TTS_WORKER_AGENT_RAW_AUDIO_ENABLED", True))
TTS_WORKER_AGENT_ADAPTIVE_ROUTING_ENABLED = bool(getattr(config, "TTS_WORKER_AGENT_ADAPTIVE_ROUTING_ENABLED", True))
TTS_WORKER_AGENT_ALWAYS_WORKER_ENGINES = {
    item.strip().lower().replace("-", "_")
    for item in str(getattr(config, "TTS_WORKER_AGENT_ALWAYS_WORKER_ENGINES", "android_native,teto") or "android_native,teto").split(",")
    if item.strip()
}
TTS_WORKER_AGENT_GTTS_MIN_WORKER_CHARS = max(0, int(getattr(config, "TTS_WORKER_AGENT_GTTS_MIN_WORKER_CHARS", 120) or 120))
TTS_WORKER_AGENT_WORKER_SLOW_MARGIN = max(1.0, float(getattr(config, "TTS_WORKER_AGENT_WORKER_SLOW_MARGIN", 1.15) or 1.15))
TTS_WORKER_AGENT_WORKER_MIN_ADVANTAGE_MS = max(0.0, float(getattr(config, "TTS_WORKER_AGENT_WORKER_MIN_ADVANTAGE_MS", 120.0) or 120.0))
WORKER_VOICE_AGENT_ENABLED = bool(getattr(config, "WORKER_VOICE_AGENT_ENABLED", True))
WORKER_VOICE_AGENT_DIRECT_TTS_ENABLED = bool(getattr(config, "WORKER_VOICE_AGENT_DIRECT_TTS_ENABLED", True))
WORKER_VOICE_AGENT_DIRECT_TTS_AUTO_ENABLED = bool(getattr(config, "WORKER_VOICE_AGENT_DIRECT_TTS_AUTO_ENABLED", True))
WORKER_VOICE_AGENT_DIRECT_GTTS_ENABLED = bool(getattr(config, "WORKER_VOICE_AGENT_DIRECT_GTTS_ENABLED", False))
TTS_NATIVE_EXISTING_VOICE_ENABLED = os.getenv("TTS_NATIVE_EXISTING_VOICE_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}
WORKER_VOICE_AGENT_DIRECT_TTS_MAX_CHARS = max(16, int(getattr(config, "WORKER_VOICE_AGENT_DIRECT_TTS_MAX_CHARS", 600) or 600))
WORKER_VOICE_AGENT_DIRECT_TTS_TIMEOUT_SECONDS = max(3.0, float(getattr(config, "WORKER_VOICE_AGENT_DIRECT_TTS_TIMEOUT_SECONDS", 30.0) or 30.0))
WORKER_VOICE_AGENT_DIRECT_TTS_FAILURE_COOLDOWN_SECONDS = max(5.0, float(getattr(config, "WORKER_VOICE_AGENT_DIRECT_TTS_FAILURE_COOLDOWN_SECONDS", 45.0) or 45.0))
WORKER_VOICE_AGENT_SHARED_SESSION_ENABLED = bool(getattr(config, "WORKER_VOICE_AGENT_SHARED_SESSION_ENABLED", True))
WORKER_VOICE_AGENT_SESSION_REPORT_ENABLED = bool(getattr(config, "WORKER_VOICE_AGENT_SESSION_REPORT_ENABLED", True))
WORKER_VOICE_AGENT_SESSION_REPORT_TIMEOUT_SECONDS = max(0.6, float(getattr(config, "WORKER_VOICE_AGENT_SESSION_REPORT_TIMEOUT_SECONDS", 1.5) or 1.5))
WORKER_VOICE_AGENT_SESSION_TTL_SECONDS = max(30.0, float(getattr(config, "WORKER_VOICE_AGENT_SESSION_TTL_SECONDS", 180.0) or 180.0))
WORKER_VOICE_AGENT_SESSION_REPORT_MIN_INTERVAL_SECONDS = max(3.0, float(getattr(config, "WORKER_VOICE_AGENT_SESSION_REPORT_MIN_INTERVAL_SECONDS", 15.0) or 15.0))
WORKER_VOICE_AGENT_HANDOFF_ENABLED = bool(getattr(config, "WORKER_VOICE_AGENT_HANDOFF_ENABLED", True))
WORKER_VOICE_AGENT_HANDOFF_TTL_SECONDS = max(10.0, float(getattr(config, "WORKER_VOICE_AGENT_HANDOFF_TTL_SECONDS", 60.0) or 60.0))
WORKER_VOICE_AGENT_HANDOFF_TIMEOUT_SECONDS = max(0.6, float(getattr(config, "WORKER_VOICE_AGENT_HANDOFF_TIMEOUT_SECONDS", 1.5) or 1.5))
WORKER_VOICE_AGENT_TRANSFER_CONTROL_ENABLED = bool(getattr(config, "WORKER_VOICE_AGENT_TRANSFER_CONTROL_ENABLED", True))
WORKER_VOICE_AGENT_TRANSFER_PREPARE_ENABLED = bool(getattr(config, "WORKER_VOICE_AGENT_TRANSFER_PREPARE_ENABLED", True))
WORKER_VOICE_AGENT_TRANSFER_TIMEOUT_SECONDS = max(0.6, float(getattr(config, "WORKER_VOICE_AGENT_TRANSFER_TIMEOUT_SECONDS", 1.5) or 1.5))
WORKER_VOICE_AGENT_TRANSFER_LEASE_TTL_SECONDS = max(10.0, float(getattr(config, "WORKER_VOICE_AGENT_TRANSFER_LEASE_TTL_SECONDS", 45.0) or 45.0))
WORKER_VOICE_AGENT_CONNECTION_DRY_RUN_ENABLED = bool(getattr(config, "WORKER_VOICE_AGENT_CONNECTION_DRY_RUN_ENABLED", True))
WORKER_VOICE_AGENT_CONNECTION_AUTO_PROBE_ENABLED = bool(getattr(config, "WORKER_VOICE_AGENT_CONNECTION_AUTO_PROBE_ENABLED", False))
WORKER_VOICE_AGENT_CONNECTION_TIMEOUT_SECONDS = max(1.0, float(getattr(config, "WORKER_VOICE_AGENT_CONNECTION_TIMEOUT_SECONDS", 4.0) or 4.0))
WORKER_VOICE_AGENT_CONNECTION_REPORT_TIMEOUT_SECONDS = max(0.6, float(getattr(config, "WORKER_VOICE_AGENT_CONNECTION_REPORT_TIMEOUT_SECONDS", 1.5) or 1.5))
TTS_LONG_TEXT_CHUNK_ENABLED = bool(getattr(config, "TTS_LONG_TEXT_CHUNK_ENABLED", True))
TTS_LONG_TEXT_CHUNK_MAX_CHARS = max(160, int(getattr(config, "TTS_LONG_TEXT_CHUNK_MAX_CHARS", 420) or 420))
TTS_EDGE_LONG_TEXT_CHUNK_MAX_BYTES = min(
    3800,
    max(512, int(getattr(config, "TTS_EDGE_LONG_TEXT_CHUNK_MAX_BYTES", 3000) or 3000)),
)
TTS_LONG_TEXT_CHUNK_MAX_PARTS = max(1, int(getattr(config, "TTS_LONG_TEXT_CHUNK_MAX_PARTS", 8) or 8))
PHONE_WORKER_ENABLED = bool(getattr(config, "PHONE_WORKER_ENABLED", False))
PHONE_WORKER_HOST = str(getattr(config, "PHONE_WORKER_HOST", "") or "").strip()
PHONE_WORKER_PORT = int(getattr(config, "PHONE_WORKER_PORT", 8766) or 8766)
PHONE_WORKER_TRANSPORT = str(getattr(config, "PHONE_WORKER_TRANSPORT", "legacy") or "legacy").strip().lower()
PHONE_WORKER_BULK_PORT = int(getattr(config, "PHONE_WORKER_BULK_PORT", PHONE_WORKER_PORT) or PHONE_WORKER_PORT)
PHONE_WORKER_ID = str(getattr(config, "PHONE_WORKER_ID", "") or "").strip()
PHONE_WORKER_SCHEME = str(getattr(config, "PHONE_WORKER_SCHEME", "http") or "http").strip().lower() or "http"
PHONE_WORKER_TOKEN = str(getattr(config, "PHONE_WORKER_TOKEN", "") or "").strip()

_RUNTIME_DIR = os.path.join(TTS_TEMP_DIR, "runtime")
_CACHE_DIR = os.path.join(TTS_TEMP_DIR, "cache")
_TTS_REQUIRED_DIRS = (TTS_TEMP_DIR, _RUNTIME_DIR, _CACHE_DIR)
_TTS_CACHE_SUFFIXES = (".mp3", ".ogg", ".opus", ".wav", ".m4a", ".mulaw", ".alaw")

logger = logging.getLogger(__name__)

# The file-based and progressive Edge paths share edge_tts.communicate.WSS_URL.
if not _native_providers_enabled() and configure_edge_endpoint():
    logger.info("[tts_edge_endpoint] WebSocket de sintese: api.msedgeservices.com")


def _tts_safe_exception_detail(exc: BaseException | None) -> str:
    """Bounded diagnostic for journal logs; never include request bodies or URLs."""
    if exc is None:
        return "none"
    detail = str(exc).replace("\n", " ").replace("\r", " ")
    detail = re.sub(r"(?:https?|wss?)://[^\s\'\"<>]+", "[url]", detail, flags=re.IGNORECASE)
    detail = re.sub(
        r"(?i)\b(?:authorization|bearer|token|api[_-]?key|password|"
        r"trustedclienttoken|ocp-apim-subscription-key|sec-ms-gec)\s*[:= ]\s*\S+",
        "[credencial]", detail,
    )
    return f"{type(exc).__name__}: {detail[:200]}"

# Marcador dedicado para acordar o escritor no fim da síntese. Sem ele, um
# FIFO vazio podia pagar até 250 ms extras aguardando o próximo polling.
_TTS_STREAM_END = object()
_GTTS_AUDIO_LINE_RE = re.compile(r'jQ1olc","\[\\"(.*)\\"\]')


_DiscordAudioSourceBase = getattr(discord, "AudioSource", object)


class _PrioritySemaphore:
    """Semaphore that lets current speech overtake speculative prefetch."""

    def __init__(self, value: int = 1) -> None:
        if value < 0:
            raise ValueError("Semaphore initial value must be >= 0")
        self._value = int(value)
        self._foreground_streak = 0
        self._foreground_waiters: deque[asyncio.Future] = deque()
        self._background_waiters: deque[asyncio.Future] = deque()
        self._task_waiters: dict[asyncio.Task, tuple[asyncio.Future, bool]] = {}

    def locked(self) -> bool:
        return self._value <= 0

    @property
    def foreground_waiters(self) -> int:
        return sum(1 for future in self._foreground_waiters if not future.done())

    def promote(self, task: asyncio.Task | None) -> bool:
        """Move a queued speculative acquisition to foreground priority."""
        if task is None:
            return False
        record = self._task_waiters.get(task)
        if record is None:
            return False
        future, foreground = record
        if foreground or future.done():
            return False
        with contextlib.suppress(ValueError):
            self._background_waiters.remove(future)
        self._foreground_waiters.append(future)
        self._task_waiters[task] = (future, True)
        return True

    def _remove_waiter(self, future: asyncio.Future) -> None:
        for waiters in (self._foreground_waiters, self._background_waiters):
            with contextlib.suppress(ValueError):
                waiters.remove(future)

    async def acquire(self, *, foreground: bool = True) -> bool:
        if (
            self._value > 0
            and not self._foreground_waiters
            and not self._background_waiters
        ):
            self._value -= 1
            return True

        future = asyncio.get_running_loop().create_future()
        waiters = self._foreground_waiters if foreground else self._background_waiters
        waiters.append(future)
        task = asyncio.current_task()
        if task is not None:
            self._task_waiters[task] = (future, foreground)
        try:
            await future
            return True
        except asyncio.CancelledError:
            if future.cancelled():
                self._remove_waiter(future)
            elif not future.done():
                future.cancel()
                self._remove_waiter(future)
            else:
                # release() had already handed this task a physical slot.
                self.release()
            raise
        finally:
            if task is not None:
                current = self._task_waiters.get(task)
                if current is not None and current[0] is future:
                    self._task_waiters.pop(task, None)

    def release(self) -> None:
        queues = (self._foreground_waiters, self._background_waiters)
        if self._foreground_streak >= 4 and self._background_waiters:
            queues = tuple(reversed(queues))
        for waiters in queues:
            while waiters:
                future = waiters.popleft()
                if future.done():
                    continue
                self._foreground_streak = self._foreground_streak + 1 if waiters is self._foreground_waiters else 0
                future.set_result(True)
                return
        self._value += 1

    async def __aenter__(self):
        await self.acquire(foreground=True)
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        self.release()


class _FirstFrameAudioSource(_DiscordAudioSourceBase):
    """Proxy transparente que mede a primeira leitura real do Discord."""

    def __init__(self, source: Any, on_first_frame, on_stream_read=None) -> None:
        self._source = source
        self._on_first_frame = on_first_frame
        self._on_stream_read = on_stream_read
        self._first_seen = False

    def read(self):
        started_at = time.monotonic()
        data = self._source.read()
        read_ms = max(0.0, (time.monotonic() - started_at) * 1000.0)
        if data and not self._first_seen:
            self._first_seen = True
            self._on_first_frame(time.monotonic(), read_ms)
        elif data and self._first_seen and callable(self._on_stream_read):
            self._on_stream_read(read_ms)
        return data

    def is_opus(self) -> bool:
        method = getattr(self._source, "is_opus", None)
        return bool(method()) if callable(method) else False

    def cleanup(self) -> None:
        cleanup = getattr(self._source, "cleanup", None)
        if callable(cleanup):
            cleanup()

    def __getattr__(self, name: str):
        return getattr(self._source, name)


class _PrimedAudioSource(_DiscordAudioSourceBase):
    """Returns one frame decoded in advance, then delegates to FFmpeg."""

    def __init__(self, source: Any, first_frame: bytes) -> None:
        self._source = source
        self._first_frame = bytes(first_frame or b"")
        self._cleaned = False

    def read(self):
        if self._first_frame:
            frame = self._first_frame
            self._first_frame = b""
            return frame
        return self._source.read()

    def is_opus(self) -> bool:
        method = getattr(self._source, "is_opus", None)
        return bool(method()) if callable(method) else False

    def cleanup(self) -> None:
        if self._cleaned:
            return
        self._cleaned = True
        self._first_frame = b""
        cleanup = getattr(self._source, "cleanup", None)
        if callable(cleanup):
            cleanup()

    def __getattr__(self, name: str):
        return getattr(self._source, name)


def _has_speakable_tts_text(text: str) -> bool:
    """Return whether a TTS engine receives at least one speakable character.

    gTTS and Edge can reject inputs made only of punctuation, whitespace or
    emoji. Mentions, links, custom emoji and attachments are converted to words
    before this check, so a Unicode letter/number is a safe minimum.
    """
    return any(character.isalnum() for character in str(text or ""))


def _ensure_tts_temp_dirs(*, force: bool = False) -> dict[str, bool]:
    # Most calls only check this process-local state; file creators recover
    # from ENOENT if an external cleaner removed a directory meanwhile.
    key = tuple(_TTS_REQUIRED_DIRS)
    cached = getattr(_ensure_tts_temp_dirs, '_cached', None)
    if not force and cached is not None and cached[0] == key and all(cached[1].values()):
        return dict(cached[1])
    status = {}
    for directory in key:
        try:
            os.makedirs(directory, mode=0o700, exist_ok=True)
            os.chmod(directory, 0o700)
            status[directory] = True
        except OSError:
            status[directory] = False
    _ensure_tts_temp_dirs._cached = (key, status)
    return dict(status)


def _tts_temp_dirs_snapshot() -> dict[str, object]:
    # A health read never changes filesystem state or permissions.
    status = {path: os.path.isdir(path) for path in _TTS_REQUIRED_DIRS}
    return {'root': TTS_TEMP_DIR, 'runtime': _RUNTIME_DIR, 'cache': _CACHE_DIR,
            'ok': all(status.values()), 'exists': {'root': status.get(TTS_TEMP_DIR, False),
            'runtime': status.get(_RUNTIME_DIR, False), 'cache': status.get(_CACHE_DIR, False)}}


_ensure_tts_temp_dirs()


class TTSPlaybackError(RuntimeError):
    """Falha de áudio que não é corrigida reconectando a mesma call."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class TTVSingingError(RuntimeError):
    def __init__(self, message: str, *, code="ttv_singing_failed"):
        self.code = code
        super().__init__(message)


def _validate_tts_playback_result(result: Any) -> dict[str, Any]:
    # Roteadores antigos retornam só métricas, sem confirmação de frames.
    # Preserve esse contrato, mas nunca aceite uma falha explícita como fala.
    if not isinstance(result, dict):
        raise TTSPlaybackError("route_failed")
    if result.get("ok") is False or result.get("tts_discarded") or result.get("music_route_failed"):
        raise TTSPlaybackError("route_failed")
    if result.get("first_frame_observed") is False:
        raise TTSPlaybackError("no_frames")
    return result


def _ttv_item_preferences(item) -> dict[str, Any]:
    values = {
        "ttv_voice_id": getattr(item, "ttv_voice_id", None),
        "ttv_pitch_semitones": getattr(item, "ttv_pitch_semitones", None),
        "ttv_speech_rate": getattr(item, "ttv_speech_rate", None),
        "ttv_language": getattr(item, "ttv_language", None),
        "teto_pitch_semitones": getattr(item, "teto_pitch_semitones", None),
    }
    if getattr(item, "ttv_score", None) is not None:
        # Imported music keeps its key and tempo independently of speech settings.
        values.update(ttv_pitch_semitones="+0.0", teto_pitch_semitones="+0.0", ttv_speech_rate=1.0)
    return resolve_preferences(values, default_pitch=TTS_TETO_DEFAULT_PITCH_SEMITONES)


def _ttv_performance_payload(item) -> dict[str, Any]:
    score = getattr(item, "ttv_score", None)
    segments = getattr(item, "ttv_segments", None)
    digest = getattr(item, "ttv_performance_hash", None)
    if score is None and segments is None:
        if digest:
            raise ValueError("TTV: identidade musical sem notas ou efeitos.")
        return {}
    if str(getattr(item, "engine", "")).lower() != "teto":
        raise ValueError("Notas e efeitos de texto são exclusivos do TTV.")
    expected = performance_hash(text=str(item.text or ""), score=score, segments=segments)
    if digest and digest != expected:
        raise ValueError("TTV: notas ou efeitos mudaram depois da preparação.")
    item.ttv_performance_hash = expected
    return {"ttv_score": score, "ttv_segments": segments, "ttv_performance_hash": expected}


@dataclass
class QueueItem:
    guild_id: int
    channel_id: int
    author_id: int
    text: str
    engine: str
    voice: str
    language: str
    rate: str
    pitch: str
    advanced_nightcore_level: int = field(default=0, repr=False, compare=False)
    advanced_slowed_level: int = field(default=0, repr=False, compare=False)
    advanced_reverb_level: int = field(default=0, repr=False, compare=False)
    teto_pitch_semitones: str = field(default_factory=lambda: str(TTS_TETO_DEFAULT_PITCH_SEMITONES), repr=False, compare=False)
    ttv_voice_id: str = field(default=DEFAULT_VOICE_ID, repr=False, compare=False)
    ttv_pitch_semitones: str | None = field(default=None, repr=False, compare=False)
    ttv_speech_rate: float | None = field(default=None, repr=False, compare=False)
    ttv_language: str = field(default=DEFAULT_LANGUAGE, repr=False, compare=False)
    ttv_score: object = field(default=None, repr=False, compare=False)
    ttv_segments: list[dict[str, Any]] | None = field(default=None, repr=False, compare=False)
    ttv_performance_hash: str = field(default="", repr=False, compare=False)
    ttv_arrangement: object = field(default=None, repr=False, compare=False)
    ttv_arrangement_hash: str = field(default="", repr=False, compare=False)
    enqueued_at_monotonic: float = field(default_factory=time.monotonic, repr=False, compare=False)
    received_at_monotonic: float = field(default=0.0, repr=False, compare=False)
    _normalized_cache_text: Optional[str] = field(default=None, repr=False, compare=False)
    _cache_key_value: Optional[str] = field(default=None, repr=False, compare=False)
    _dedup_signature: Optional[str] = field(default=None, repr=False, compare=False)
    piper_fallback_engine: str = field(default="gtts", repr=False, compare=False)
    piper_fallback_voice: str = field(default="", repr=False, compare=False)
    piper_fallback_language: str = field(default="", repr=False, compare=False)
    piper_fallback_rate: str = field(default="+0%", repr=False, compare=False)
    piper_fallback_pitch: str = field(default="+0Hz", repr=False, compare=False)
    piper_model: str = field(default="", repr=False, compare=False)
    piper_speed: str = field(default="1.0", repr=False, compare=False)
    piper_pitch: str = field(default="0", repr=False, compare=False)
    request_id: str = field(default_factory=lambda: uuid.uuid4().hex, repr=False, compare=False)
    message_id: int = field(default=0, repr=False, compare=False)
    text_channel_id: int = field(default=0, repr=False, compare=False)
    generation: int = field(default=0, repr=False, compare=False)
    tld: str = field(default="com", repr=False, compare=False)
    chatbot_no_auto_connect: bool = field(default=False, repr=False, compare=False)
    chatbot_playback_started: bool = field(default=False, repr=False, compare=False)
    chatbot_before_effect: Callable[[], Awaitable[None]] | None = field(default=None, repr=False, compare=False)
    # Cópia de um anexo já enviado: nunca passa por síntese, cache ou handoff.
    chatbot_mirror_audio: bytes | None = field(default=None, repr=False, compare=False)
    chatbot_mirror_session: Any = field(default=None, repr=False, compare=False)
    chatbot_is_mirror: bool = field(default=False, repr=False, compare=False)
    chatbot_mirror_session_ref: str = field(default="", repr=False, compare=False)
    chatbot_interrupted: bool = field(default=False, repr=False, compare=False)
    existing_voice_only: bool = field(default=False, repr=False, compare=False)


@dataclass
class GuildTTSState:
    queue: asyncio.Queue
    worker_task: Optional[asyncio.Task] = None
    generation: int = 0
    accepting: bool = True
    active_item: Optional[QueueItem] = field(default=None, repr=False)
    prefetch_item: Optional[QueueItem] = field(default=None, repr=False)
    prefetch_task: Optional[asyncio.Task] = field(default=None, repr=False)
    dashboard_enabled: bool = True
    last_text_channel_id: Optional[int] = None
    last_channel_id: Optional[int] = None
    warmed_until: float = 0.0
    cache_order: OrderedDict[str, float] = field(default_factory=OrderedDict)
    pending_signatures: dict[str, int] = field(default_factory=dict)
    last_hard_reset_at: float = 0.0
    connection_warning_logged_until: float = 0.0
    playback_lock: Optional[asyncio.Lock] = field(default=None, repr=False, compare=False)


class _RustGuildTTSState(GuildTTSState):
    """Keep lifecycle state and pending signatures with the native queue owner."""

    @property
    def generation(self):
        return self.queue._domain.generation

    @generation.setter
    def generation(self, value):
        self.queue._domain.generation = value

    @property
    def accepting(self):
        return self.queue._domain.accepting

    @accepting.setter
    def accepting(self, value):
        self.queue._domain.accepting = value

    @property
    def pending_signatures(self):
        return self.queue.signatures

    @pending_signatures.setter
    def pending_signatures(self, value):
        # The dataclass initializes an empty dict; it is only a compatibility
        # constructor argument. Subsequent reads project the native counts.
        if value:
            raise ValueError("native queue owns its pending signatures")


@dataclass
class EdgeStreamHandle:
    fifo_path: str
    part_path: str
    cache_key: str
    state: GuildTTSState
    item: QueueItem
    queue: Any
    store_in_cache: bool
    started_at: float
    first_audio_ms: float
    engine: str = "edge"
    semaphore: Optional[Any] = field(default=None, repr=False)
    semaphore_released: bool = field(default=False, repr=False)
    semaphore_release_deferred: bool = field(default=False, repr=False)
    prefetch_semaphore: Optional[asyncio.Semaphore] = field(default=None, repr=False)
    prefetch_semaphore_released: bool = field(default=False, repr=False)
    producer_done: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    first_audio_ready: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    stop_requested: threading.Event = field(default_factory=threading.Event, repr=False)
    producer_task: Optional[asyncio.Task] = field(default=None, repr=False)
    writer_task: Optional[asyncio.Task] = field(default=None, repr=False)
    cache_task: Optional[asyncio.Task] = field(default=None, repr=False)
    cache_buffer: Optional[bytearray] = field(default=None, repr=False)
    blocking_future: Optional[asyncio.Future] = field(default=None, repr=False)
    writer_ready: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    reader_anchor_fd: Optional[int] = field(default=None, repr=False)
    reader_anchor_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    cache_path: str = ""
    audio_bytes: int = 0
    first_chunk_bytes: int = 0
    network_first_audio_ms: float = 0.0
    prebuffer_fill_ms: float = 0.0
    local_handoff_ms: float = 0.0
    synth_slot_wait_ms: float = 0.0
    prebuffer_ms: int = 0
    prebuffer_profile_key: str = ""
    source_read_stalls: int = 0
    max_source_read_ms: float = 0.0
    error: Optional[BaseException] = field(default=None, repr=False)
    pipe_error: Optional[BaseException] = field(default=None, repr=False)
    cache_error: Optional[BaseException] = field(default=None, repr=False)
    activated: bool = False
    consumer_abandoned: bool = False
    cleaned: bool = False
    shared_job: Optional[StreamJob] = field(default=None, repr=False)
    mecanismo_fila: str = "python"


@dataclass
class _PreparedTTSPlayback:
    path: str
    source: Any
    source_kind: str
    prime_ms: float

    def take_source(self) -> Any | None:
        source = self.source
        self.source = None
        return source

    def cleanup(self) -> None:
        source = self.take_source()
        cleanup = getattr(source, "cleanup", None)
        if callable(cleanup):
            with contextlib.suppress(Exception):
                cleanup()


class TTSAudioMixin(ArrangementAudioMixin, SharedSynthesisMixin):
    def _log_debug(self, text: str) -> None:
        if TTS_DEBUG_LOGS:
            logger.debug(text)

    def _get_state(self, guild_id: int) -> GuildTTSState:
        state = self.guild_states.get(guild_id)
        if state is None:
            from .policy_rust import PendingQueue, enabled as native_policy_enabled, required as native_policy_required
            if native_policy_required() and TTS_QUEUE_MAXSIZE <= 0:
                raise ValueError("TTS_BACKEND=rust exige TTS_QUEUE_MAXSIZE positivo.")
            if native_policy_enabled() and TTS_QUEUE_MAXSIZE > 0:
                try:
                    queue = PendingQueue(TTS_QUEUE_MAXSIZE, self._queue_signature)
                except (ImportError, OSError, AttributeError) as error:
                    if native_policy_required():
                        raise RuntimeError("TTS_BACKEND=rust exige NativePendingQueue no artefato nativo.") from error
                    queue = None
                if queue is not None:
                    state = _RustGuildTTSState(queue=queue)
            if state is None:
                state = GuildTTSState(queue=asyncio.Queue(maxsize=TTS_QUEUE_MAXSIZE))
            self.guild_states[guild_id] = state
        return state

    async def synthesize_chatbot_attachment(
        self,
        *,
        guild_id: int,
        user_id: int,
        text: str,
        voice: str,
        language: str = "pt-br",
        rate: str = "+0%",
        pitch: str = "+0Hz",
        timeout_seconds: float = 18.0,
        max_bytes: int = 8 * 1024 * 1024,
        max_text_chars: int = 800,
    ) -> bytes | None:
        """Adapter público e estreito para o chatbot reutilizar cache/singleflight.

        A marca de prefetch mantém a prioridade abaixo da fala normal da call;
        se a mesma fala for enfileirada em seguida, ela reaproveita o cache.
        """
        clean_text = str(text or "").strip()[:max(1, min(2000, int(max_text_chars)))]
        if not _has_speakable_tts_text(clean_text):
            return None
        item = QueueItem(
            guild_id=int(guild_id),
            channel_id=0,
            author_id=int(user_id),
            text=clean_text,
            engine="edge",
            voice=str(voice or "pt-BR-FranciscaNeural"),
            language=str(language or "pt-br"),
            rate=str(rate or "+0%"),
            pitch=str(pitch or "+0Hz"),
        )
        setattr(item, "_tts_prefetch", True)
        state = self._get_state(int(guild_id))
        resolve_task = self._schedule_tts_background(
            self._resolve_or_generate_singleflight_audio(
                state, item, read_cache=True, store_in_cache=True,
            )
        )
        if resolve_task is None:
            return None

        # Se o chatbot perder seu deadline, a síntese compartilhada continua:
        # a fila de voz pode estar aguardando exatamente a mesma chave de cache.
        # O runtime de TTS rastreia/cancela a task no unload.
        def _observe(done: asyncio.Task) -> None:
            if not done.cancelled():
                with contextlib.suppress(Exception):
                    done.exception()

        resolve_task.add_done_callback(_observe)
        try:
            path, _generated = await asyncio.wait_for(
                resolve_task,
                timeout=max(1.0, float(timeout_seconds)),
            )
            def _read() -> bytes:
                with open(path, "rb") as handle:
                    return handle.read(max_bytes + 1)
            data = await asyncio.to_thread(_read)
        except (asyncio.TimeoutError, OSError, ValueError):
            logger.warning("[tts_voice] adapter chatbot falhou | guild=%s", guild_id)
            return None
        finally:
            self._release_item_audio(item)
        if not data or len(data) > max_bytes:
            return None
        return data


    def _cleanup_guild_state_if_idle(self, guild_id: int) -> bool:
        state = self.guild_states.get(guild_id)
        if state is None:
            return True

        task = getattr(state, "worker_task", None)
        if task is not None and not task.done():
            return False

        if not state.queue.empty():
            return False

        self.guild_states.pop(guild_id, None)

        # A fila pode terminar, inclusive por _clear, com a conexão ainda
        # ativa ou em restauração. Só o estado de reprodução termina aqui.
        getattr(self, "_last_announced_author_by_guild", {}).pop(guild_id, None)

        return True

    async def _enqueue_tts_item(self, guild_id: int, item: QueueItem) -> tuple[bool, int, bool]:
        return await self._enqueue_tts_items(guild_id, [item])

    async def _enqueue_tts_items(self, guild_id: int, items: list[QueueItem]) -> tuple[bool, int, bool]:
        items = [item for item in items if getattr(item, "ttv_score", None) is not None or _has_speakable_tts_text(item.text)]
        if not items:
            return False, 0, False
        state = self._get_state(guild_id)
        if not state.accepting or not state.dashboard_enabled:
            return False, 0, False
        if getattr(state.queue, "native_policy", False):
            result = state.queue.admit_group(items)
            dropped = result["dropped_count"]
            if result["deduplicated"]:
                self._record_queue_enqueue(deduplicated=True)
                return False, 0, True
            if not result["accepted"]:
                if dropped:
                    metrics = self._get_metrics_store()
                    metrics['queue_dropped'] = int(metrics.get('queue_dropped', 0)) + dropped
                return False, dropped, False
            for index, depth in enumerate(result["depths"]):
                self._record_queue_enqueue(dropped=dropped if index == 0 else 0,
                                           queue_depth=depth)
            return True, dropped, False
        # Decide admission before evicting anything. A group is accepted whole.
        if all(state.pending_signatures.get(self._queue_signature(item), 0) for item in items):
            self._record_queue_enqueue(deduplicated=True)
            return False, 0, True
        capacity = state.queue.maxsize
        if capacity > 0 and len(items) > capacity:
            metrics = self._get_metrics_store()
            metrics['queue_dropped'] = int(metrics.get('queue_dropped', 0)) + len(items)
            return False, len(items), False
        dropped = 0
        while capacity > 0 and state.queue.qsize() + len(items) > capacity:
            try:
                old = state.queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            self._decrement_pending_signature(state, old)
            state.queue.task_done()
            dropped += 1
            # Discard the remaining pending parts of that same message together.
            while not state.queue.empty():
                next_item = state.queue._queue[0]
                if next_item.request_id != old.request_id:
                    break
                old_part = state.queue.get_nowait()
                self._decrement_pending_signature(state, old_part)
                state.queue.task_done()
                dropped += 1
        for index, item in enumerate(items):
            item.generation = state.generation
            state.queue.put_nowait(item)
            self._increment_pending_signature(state, item)
            self._record_queue_enqueue(dropped=dropped if index == 0 else 0,
                                       queue_depth=state.queue.qsize())
        return True, dropped, False

    def _ensure_worker(self, guild_id: int) -> None:
        state = self._get_state(guild_id)
        if not state.accepting or getattr(self, "_tts_shutting_down", False):
            return
        if state.worker_task is None or state.worker_task.done():
            state.worker_task = asyncio.create_task(self._worker_loop(guild_id))

    async def _maybe_await(self, value):
        if inspect.isawaitable(value):
            return await value
        return value

    def _normalize_edge_rate(self, raw: str) -> str:
        value = str(raw or "").strip().replace("％", "%").replace("−", "-").replace("–", "-").replace("—", "-").replace(" ", "")
        if value.endswith("%"):
            value = value[:-1]
        if not value:
            return "+0%"
        if value[0] not in "+-":
            value = f"+{value}"
        sign, number = value[0], value[1:]
        if not number.isdigit():
            return "+0%"
        return f"{sign}{number}%"

    def _normalize_edge_pitch(self, raw: str) -> str:
        value = str(raw or "").strip().replace("−", "-").replace("–", "-").replace("—", "-").replace(" ", "")
        if value.lower().endswith("hz"):
            value = value[:-2]
        if not value:
            return "+0Hz"
        if value[0] not in "+-":
            value = f"{value}" if value.startswith(("+", "-")) else f"+{value}"
        sign, number = value[0], value[1:]
        if not number.isdigit():
            return "+0Hz"
        return f"{sign}{number}Hz"


    def _normalize_teto_pitch_semitones(self, raw: object) -> str:
        default = float(TTS_TETO_DEFAULT_PITCH_SEMITONES)
        text = str(raw if raw not in (None, "") else default).strip().lower()
        text = text.replace(",", ".").replace("−", "-").replace("–", "-").replace("—", "-")
        for suffix in ("semitones", "semitone", "semitons", "semitom", "st"):
            if text.endswith(suffix):
                text = text[:-len(suffix)].strip()
                break
        try:
            value = float(text)
        except (TypeError, ValueError):
            value = default
        if not math.isfinite(value):
            value = default
        value = max(-4.0, min(4.0, value))
        value = round(value * 2.0) / 2.0
        return f"{value:+.1f}" if value >= 0 else f"{value:.1f}"


    def _estimate_playback_timeout(self, item: QueueItem | None = None) -> float:
        if bool(getattr(item, "chatbot_is_mirror", False)):
            # A cópia não carrega a transcrição privada no item da fila. Use
            # o teto já existente, em vez do tamanho do rótulo do anexo.
            return TTS_PLAYBACK_TIMEOUT_MAX_SECONDS
        if getattr(item, "ttv_arrangement", None) is not None:
            duration = float(frozen_arrangement(item)['duration_ms']) / 1000
            speed, tail = self._tts_effect_timing(item)
            slowdown = min(1.0, speed)
            return max(TTS_PLAYBACK_TIMEOUT_BASE_SECONDS, min(650.0 / slowdown + tail,
                duration / slowdown + TTS_PLAYBACK_TIMEOUT_BASE_SECONDS + tail))
        if getattr(item, "ttv_score", None) is not None:
            speed, tail = self._tts_effect_timing(item)
            slowdown = min(1.0, speed)
            if "preset" in item.ttv_score:
                return max(TTS_PLAYBACK_TIMEOUT_MAX_SECONDS, 70.0) / slowdown + tail
            duration = float(item.ttv_score.get("duration_ms", 0)) / 1000.0
            return max(TTS_PLAYBACK_TIMEOUT_BASE_SECONDS,
                min(TTS_PLAYBACK_TIMEOUT_MAX_SECONDS / slowdown + tail,
                    duration / slowdown + TTS_PLAYBACK_TIMEOUT_BASE_SECONDS + tail))
        text_len = len((getattr(item, "text", "") or "").strip()) if item is not None else 0
        speech_seconds = min(text_len, 1600) * TTS_PLAYBACK_TIMEOUT_PER_CHAR_SECONDS
        engine = str(getattr(item, "_tts_actual_engine", "") or getattr(item, "engine", "")).lower()
        if engine == "teto":
            speech_seconds += sum(
                segment.get("hold") is True
                for segment in (getattr(item, "ttv_segments", None) or [])
            )
        timeout = TTS_PLAYBACK_TIMEOUT_BASE_SECONDS + speech_seconds
        if item is not None and engine == "piper":
            try:
                piper_speed = float(getattr(item, "piper_speed", "1.0"))
                if math.isfinite(piper_speed) and 0.1 <= piper_speed < 1.0:
                    timeout = max(timeout, TTS_PLAYBACK_TIMEOUT_BASE_SECONDS + speech_seconds / piper_speed)
            except (ValueError, TypeError):
                pass
        if item is not None and engine in TTS_EFFECT_ENGINES:
            night, slow, reverb = normalizar_efeitos_tts(
                item.advanced_nightcore_level, item.advanced_slowed_level, item.advanced_reverb_level,
            )
            speed = TTS_NIGHTCORE_MULTIPLIERS[night] if night else TTS_SLOWED_MULTIPLIERS[slow]
            if engine == "edge":
                rate = self._normalize_edge_rate(item.rate)
                speed *= max(0.05, 1.0 + int(rate[:-1]) / 100.0)
            elif engine == "teto":
                speed *= _ttv_item_preferences(item)["ttv_speech_rate"]
            # Keep the previous safety margin even when playback is faster.
            timeout = max(timeout, TTS_PLAYBACK_TIMEOUT_BASE_SECONDS + speech_seconds / speed)
            if reverb:
                timeout += 0.25
        return max(TTS_PLAYBACK_TIMEOUT_BASE_SECONDS, min(TTS_PLAYBACK_TIMEOUT_MAX_SECONDS, timeout))

    def _effective_playback_timeout(self, item: QueueItem | None, stream: EdgeStreamHandle | None) -> float:
        timeout = self._estimate_playback_timeout(item)
        if stream is None:
            return timeout
        job = stream.shared_job
        if job is not None and job.buffer.ended:
            return timeout
        # Only reserve time for synthesis that has not already completed.
        deadline = getattr(job, "deadline", 0.0) if job is not None else 0.0
        remaining = max(0.0, deadline - time.monotonic()) if deadline else (
            TTS_GTTS_TIMEOUT_SECONDS if stream.engine == "gtts" else TTS_EDGE_STREAM_TOTAL_TIMEOUT_SECONDS
        )
        return min(TTS_PLAYBACK_TIMEOUT_MAX_SECONDS, max(
            timeout, remaining + max(0.0, timeout - TTS_PLAYBACK_TIMEOUT_BASE_SECONDS) + 8.0,
        ))

    def _verify_progressive_stream_completed(self, stream: EdgeStreamHandle, *, guild_id: int) -> None:
        # The reader signals producer_done before closing the FIFO. No grace sleep needed.
        job = stream.shared_job
        failure = stream.error or stream.pipe_error or (job.buffer.error if job is not None else None)
        complete = stream.producer_done.is_set()
        if complete and failure is None:
            return
        logger.warning(
            "[tts_stream] reprodução terminou com síntese incompleta | guild=%s engine=%s "
            "bytes=%s producer_done=%s erro=%s",
            guild_id, stream.engine, stream.audio_bytes, complete,
            _tts_safe_exception_detail(failure),
        )
        raise TTSPlaybackError("stream_incomplete")

    def _normalize_cache_text(self, text: str) -> str:
        # Cache identity must describe exactly the text sent to the provider.
        return str(text or "")

    def _get_item_normalized_cache_text(self, item: QueueItem) -> str:
        cached = getattr(item, "_normalized_cache_text", None)
        if cached is None:
            cached = self._normalize_cache_text(item.text)
            item._normalized_cache_text = cached
        return cached

    def _get_synth_semaphore(self) -> _PrioritySemaphore:
        semaphore = getattr(self, "_tts_synth_semaphore", None)
        if semaphore is None:
            semaphore = _PrioritySemaphore(TTS_SYNTH_CONCURRENCY)
            setattr(self, "_tts_synth_semaphore", semaphore)
        return semaphore

    def _get_edge_prefetch_semaphore(self) -> asyncio.Semaphore:
        semaphore = getattr(self, "_tts_edge_prefetch_semaphore", None)
        if semaphore is None:
            semaphore = asyncio.Semaphore(TTS_EDGE_PREFETCH_CONCURRENCY)
            setattr(self, "_tts_edge_prefetch_semaphore", semaphore)
        return semaphore

    def _get_gtts_semaphore(self) -> _PrioritySemaphore:
        semaphore = getattr(self, "_tts_gtts_semaphore", None)
        if semaphore is None:
            semaphore = _PrioritySemaphore(TTS_GTTS_CONCURRENCY)
            setattr(self, "_tts_gtts_semaphore", semaphore)
        return semaphore

    def _get_gtts_prefetch_semaphore(self) -> asyncio.Semaphore | None:
        if TTS_GTTS_PREFETCH_CONCURRENCY <= 0:
            return None
        semaphore = getattr(self, "_tts_gtts_prefetch_semaphore", None)
        if semaphore is None:
            semaphore = asyncio.Semaphore(TTS_GTTS_PREFETCH_CONCURRENCY)
            self._tts_gtts_prefetch_semaphore = semaphore
        return semaphore

    def _get_gtts_executor(self) -> concurrent.futures.ThreadPoolExecutor:
        executor = getattr(self, "_tts_gtts_executor", None)
        if executor is None:
            executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=TTS_GTTS_CONCURRENCY,
                thread_name_prefix="tts-gtts",
            )
            setattr(self, "_tts_gtts_executor", executor)
        return executor

    def _get_gtts_thread_session(self) -> tuple[requests.Session, dict[str, str]]:
        local = getattr(self, '_tts_gtts_thread_local', None)
        if local is None:
            local = threading.local()
            self._tts_gtts_thread_local = local
        now = time.monotonic()
        state = getattr(local, 'session_state', None)
        rotate = bool(not isinstance(state, dict)
                      or not isinstance(state.get('session'), requests.Session)
                      or now - float(state.get('last_used', state.get('created_at', 0))) >= TTS_GTTS_SESSION_TTL_SECONDS
                      or now - float(state.get('created_at', 0)) >= 600.0
                      or int(state.get('uses', 0)) >= TTS_GTTS_SESSION_MAX_REQUESTS)
        if rotate:
            self._invalidate_gtts_thread_session()
            state = {'session': requests.Session(), 'created_at': now, 'last_used': now,
                     'uses': 0, 'proxies': urllib.request.getproxies()}
            local.session_state = state
        state['last_used'] = now
        state['uses'] += 1
        return state['session'], state['proxies']

    def _invalidate_gtts_thread_session(self) -> None:
        local = getattr(self, "_tts_gtts_thread_local", None)
        state = getattr(local, "session_state", None) if local is not None else None
        if isinstance(state, dict):
            close = getattr(state.get("session"), "close", None)
            if callable(close):
                with contextlib.suppress(Exception):
                    close()
        if local is not None:
            local.session_state = None

    def _iter_gtts_audio_chunks(self, tts: Any):
        """Pinned gTTS parser with thread-owned connections and cancellation budget."""
        stop = getattr(tts, '_tts_stop_requested', None)
        deadline = getattr(tts, '_tts_deadline', None)
        def check():
            if stop is not None and stop.is_set():
                raise TimeoutError('gTTS interrompido')
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError('prazo total do gTTS esgotado')
        check()
        official_stream = getattr(tts, 'stream', None)
        prepare = getattr(tts, '_prepare_requests', None)
        if not callable(prepare):
            if not callable(official_stream):
                raise RuntimeError('versão instalada do gTTS não oferece stream()')
            for chunk in official_stream():
                check()
                yield chunk
            return
        try:
            prepared_requests = prepare()
        except (AttributeError, TypeError, AssertionError):
            for chunk in official_stream():
                check()
                yield chunk
            return
        persistent = TTS_GTTS_PERSISTENT_SESSION_ENABLED
        temporary_session = None

        def invalidate_session():
            nonlocal temporary_session
            if persistent:
                self._invalidate_gtts_thread_session()
            elif temporary_session is not None:
                with contextlib.suppress(Exception):
                    temporary_session.close()
                temporary_session = None

        try:
            for request in prepared_requests:
                response = None
                last_error = None
                for attempt in range(2):
                    check()
                    if persistent:
                        session, proxies = self._get_gtts_thread_session()
                    else:
                        if temporary_session is None:
                            temporary_session = requests.Session()
                        session, proxies = temporary_session, urllib.request.getproxies()
                    timeout = getattr(tts, 'timeout', None)
                    if deadline is not None:
                        remaining = max(.05, deadline - time.monotonic())
                        limits = timeout if isinstance(timeout, tuple) else (timeout, timeout)
                        timeout = tuple(min(float(value or remaining), remaining) for value in limits)
                    try:
                        transport_options = {"verify": True, "proxies": proxies, "stream": True}
                        merge_settings = getattr(session, "merge_environment_settings", None)
                        if callable(merge_settings):
                            # Session.send de PreparedRequest não aplica sozinho
                            # CA/proxy do ambiente. A opção de persistência só
                            # controla reúso; ambos os modos verificam TLS.
                            transport_options = merge_settings(
                                request.url, proxies=proxies, stream=True, verify=True, cert=None,
                            )
                        response = session.send(request=request, timeout=timeout, **transport_options)
                        break
                    except requests.exceptions.RequestException as error:
                        last_error = error
                        invalidate_session()
                        check()
                        if attempt:
                            raise gTTSError(tts=tts) from error
                if response is None:
                    raise gTTSError(tts=tts) from last_error
                found = False
                try:
                    response.raise_for_status()
                    for line in response.iter_lines(chunk_size=1024):
                        check()
                        if b'jQ1olc' not in line:
                            continue
                        match = _GTTS_AUDIO_LINE_RE.search(line.decode('utf-8'))
                        if match is not None:
                            chunk = base64.b64decode(match.group(1))
                            if chunk:
                                found = True
                                yield chunk
                except requests.exceptions.RequestException as error:
                    invalidate_session()
                    raise gTTSError(tts=tts, response=response) from error
                finally:
                    with contextlib.suppress(Exception):
                        response.close()
                if not found:
                    raise gTTSError(tts=tts, response=response)
        finally:
            if not persistent:
                invalidate_session()

    def _get_gtts_rate_lock(self) -> asyncio.Lock:
        lock = getattr(self, "_tts_gtts_rate_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            setattr(self, "_tts_gtts_rate_lock", lock)
        return lock

    def _get_edge_stream_handles(self) -> dict[str, EdgeStreamHandle]:
        handles = getattr(self, "_tts_edge_stream_handles", None)
        if not isinstance(handles, dict):
            handles = {}
            setattr(self, "_tts_edge_stream_handles", handles)
        return handles

    def _get_stream_cache_parts(self) -> set[str]:
        paths = getattr(self, "_tts_stream_cache_parts", None)
        if not isinstance(paths, set):
            paths = set()
            setattr(self, "_tts_stream_cache_parts", paths)
        return paths

    def _get_edge_prebuffer_profiles(self) -> OrderedDict[str, dict[str, int]]:
        profiles = getattr(self, "_tts_edge_prebuffer_profiles", None)
        if not isinstance(profiles, OrderedDict):
            profiles = OrderedDict()
            setattr(self, "_tts_edge_prebuffer_profiles", profiles)
        return profiles

    def _edge_prebuffer_profile_key(self, item: QueueItem) -> str:
        voice = str(getattr(item, "voice", "") or "default").strip().lower()
        rate = self._normalize_edge_rate(getattr(item, "rate", "+0%"))
        match = re.fullmatch(r"([+-])(\d+)%", rate)
        value = 0
        if match:
            value = int(match.group(2)) * (-1 if match.group(1) == "-" else 1)
        bucket = "slow" if value <= -15 else "fast" if value >= 15 else "normal"
        return f"{voice}|{bucket}"

    def _edge_prebuffer_ms(self, item: QueueItem) -> tuple[int, str]:
        key = self._edge_prebuffer_profile_key(item)
        if not TTS_EDGE_ADAPTIVE_PREBUFFER_ENABLED:
            return TTS_EDGE_STREAM_PREBUFFER_MS, key
        profiles = self._get_edge_prebuffer_profiles()
        profile = profiles.get(key)
        if profile is None:
            profile = {
                "prebuffer_ms": TTS_EDGE_STREAM_PREBUFFER_MS,
                "stable_streams": 0,
            }
            profiles[key] = profile
        profiles.move_to_end(key)
        while len(profiles) > 32:
            profiles.popitem(last=False)
        return int(profile["prebuffer_ms"]), key

    def _observe_edge_stream_playback(self, handle: EdgeStreamHandle, *, playback_ok: bool) -> None:
        if handle.engine != "edge" or not TTS_EDGE_ADAPTIVE_PREBUFFER_ENABLED:
            return
        profiles = self._get_edge_prebuffer_profiles()
        profile = profiles.get(handle.prebuffer_profile_key)
        if profile is None:
            return

        metrics = self._get_metrics_store()
        if handle.max_source_read_ms > 0:
            self._record_latency_sample("edge_source_read_max", handle.max_source_read_ms)
        if handle.source_read_stalls:
            metrics["edge_source_read_stalls"] = int(metrics.get("edge_source_read_stalls", 0) or 0) + int(handle.source_read_stalls)
        stalled = bool(handle.source_read_stalls)
        if stalled:
            metrics["edge_stream_starvations"] = int(metrics.get("edge_stream_starvations", 0) or 0) + 1
            previous = int(profile["prebuffer_ms"])
            profile["prebuffer_ms"] = min(TTS_EDGE_ADAPTIVE_PREBUFFER_MAX_MS, previous + 40)
            profile["stable_streams"] = 0
            if int(profile["prebuffer_ms"]) > previous:
                metrics["edge_prebuffer_raised"] = int(metrics.get("edge_prebuffer_raised", 0) or 0) + 1
        elif playback_ok:
            profile["stable_streams"] = int(profile.get("stable_streams", 0) or 0) + 1
            if int(profile["stable_streams"]) >= TTS_EDGE_ADAPTIVE_PREBUFFER_STABLE_STREAMS:
                previous = int(profile["prebuffer_ms"])
                profile["prebuffer_ms"] = max(TTS_EDGE_ADAPTIVE_PREBUFFER_MIN_MS, previous - 20)
                profile["stable_streams"] = 0
                if int(profile["prebuffer_ms"]) < previous:
                    metrics["edge_prebuffer_lowered"] = int(metrics.get("edge_prebuffer_lowered", 0) or 0) + 1
        profiles.move_to_end(handle.prebuffer_profile_key)

    def _edge_sources_enabled(self) -> bool:
        return bool(TTS_EDGE_SOURCE_IPS.strip() if isinstance(TTS_EDGE_SOURCE_IPS, str) else TTS_EDGE_SOURCE_IPS)

    def _edge_source_pool(self) -> EdgeSourcePool:
        pool = getattr(self, "_tts_edge_source_pool", None)
        if pool is None:
            options = dict(first_delay=TTS_EDGE_RATE_LIMIT_COOLDOWN_SECONDS,
                circuit_failures=TTS_EDGE_CIRCUIT_BREAKER_FAILURES,
                circuit_cooldown=TTS_EDGE_CIRCUIT_BREAKER_COOLDOWN_SECONDS,
                circuit_enabled=TTS_EDGE_CIRCUIT_BREAKER_ENABLED)
            try:
                pool = EdgeSourcePool(TTS_EDGE_SOURCE_IPS, **options)
            except (TypeError, ValueError) as exc:
                # Invalid explicit binding must never silently use the default
                # route or prevent Teto/music/the phone fallback from starting.
                pool = EdgeSourcePool((), **options)
                pool.config_error = str(exc)[:180]
                logger.error("[tts_edge] origens locais inválidas; recuperação Phone preservada | erro=%s", pool.config_error)
            self._tts_edge_source_pool = pool
        return pool

    def _edge_select_source(self, item: QueueItem) -> bool:
        if not self._edge_sources_enabled():
            return True
        lease = getattr(item, "_edge_source_lease", None)
        if lease is not None and not lease.finished:
            item._edge_source_ip = lease.source_ip
            item._edge_source_probe = lease.probe
            item._edge_vps_probe = lease.probe
            return True
        attempted = set(getattr(item, "_edge_sources_attempted", ()) or ())
        lease = self._edge_source_pool().reserve(item.guild_id, exclude=attempted)
        item._edge_source_lease = lease
        item._edge_source_reserved = lease is not None
        item._edge_source_started = False
        item._edge_source_result_recorded = False
        item._edge_source_probe = bool(lease and lease.probe)
        item._edge_vps_probe = bool(lease and lease.probe)
        if lease is None:
            return False
        item._edge_source_ip = lease.source_ip
        return True

    @contextlib.asynccontextmanager
    async def _edge_source_communicate(self, item: QueueItem, **kwargs):
        if not self._edge_select_source(item):
            raise RuntimeError("nenhuma origem Edge local disponível")
        lease = item._edge_source_lease
        pool = self._edge_source_pool()
        pool.start(lease)
        if not getattr(lease, "endpoint_key", ""):
            lease.endpoint_key = edge_endpoint_telemetry.choose(lease.source_ip)
            edge_endpoint_telemetry.start(lease.endpoint_key, lease.source_ip)
        attempted = set(getattr(item, "_edge_sources_attempted", ()) or ())
        attempted.add(lease.source_ip)
        item._edge_sources_attempted = attempted
        item._edge_source_started = True
        item._edge_vps_attempted = True
        kwargs.setdefault("connect_timeout", TTS_EDGE_CONNECT_TIMEOUT_SECONDS)
        kwargs.setdefault("receive_timeout", TTS_EDGE_RECEIVE_TIMEOUT_SECONDS)
        try:
            with edge_endpoint_scope(lease.endpoint_key):
                async with bound_communicate(edge_tts.Communicate, lease.source_ip, **kwargs) as communicate:
                    yield communicate
        except asyncio.CancelledError:
            self._edge_source_release(item)
            raise

    def _edge_source_succeeded(self, item: QueueItem, duration_ms: float, first_audio_ms: float = 0.0) -> None:
        lease = getattr(item, "_edge_source_lease", None)
        if lease is not None and not lease.finished:
            self._edge_source_pool().success(lease, duration_ms)
            if lease.started and lease.endpoint_key:
                edge_endpoint_telemetry.success(lease.endpoint_key, lease.source_ip, duration_ms, first_audio_ms)
            item._edge_source_result_recorded = True
            item._edge_source_reserved = False

    def _edge_source_failed(self, item: QueueItem, error: Exception, duration_ms: float = 0.0) -> None:
        lease = getattr(item, "_edge_source_lease", None)
        if lease is None or lease.finished:
            return
        result = self._edge_source_pool().failure(lease, error, duration_ms)
        if lease.started and lease.endpoint_key:
            edge_endpoint_telemetry.failure(lease.endpoint_key, lease.source_ip, error)
        item._edge_source_result_recorded = True
        item._edge_source_reserved = False
        if result is not None and result[1]:
            state = self._edge_source_pool().states[lease.source_ip]
            logger.warning("[tts_edge] HTTP 429 | origem=%s cooldown=%ss nivel=%s", lease.source_ip, result[0], state.policy.level)

    def _edge_source_release(self, item: QueueItem) -> None:
        lease = getattr(item, "_edge_source_lease", None)
        if lease is not None:
            active_attempt = lease.started and not lease.finished and bool(lease.endpoint_key)
            self._edge_source_pool().release(lease)
            if active_attempt:
                edge_endpoint_telemetry.cancel(lease.endpoint_key, lease.source_ip)
        item._edge_source_lease = None
        item._edge_source_reserved = False

    def _edge_source_merge(self, item: QueueItem, producer: QueueItem) -> None:
        item._edge_sources_attempted = set(getattr(item, "_edge_sources_attempted", ()) or ()) | set(getattr(producer, "_edge_sources_attempted", ()) or ())
        lease = getattr(item, "_edge_source_lease", None)
        current_job = getattr(item, "_tts_shared_job", None)
        current_producer = current_job is None or current_job.item is producer
        if current_producer and getattr(producer, "_edge_source_ip", "") and (lease is None or lease.finished):
            item._edge_source_ip = producer._edge_source_ip
        for flag in ("_edge_worker_attempted", "_edge_vps_attempted"):
            if getattr(producer, flag, False):
                setattr(item, flag, True)

    def _edge_rate_limit_policy(self) -> EdgeRateLimitPolicy:
        policy = getattr(self, "_tts_edge_rate_limit_policy", None)
        if policy is None:
            policy = EdgeRateLimitPolicy(first_delay=TTS_EDGE_RATE_LIMIT_COOLDOWN_SECONDS)
            self._tts_edge_rate_limit_policy = policy
        return policy

    def _notify_edge_rate_limit(self, item: QueueItem) -> None:
        policy = self._edge_rate_limit_policy()
        phone_policy = self._edge_phone_policy()
        source_policies = [state.policy for state in self._edge_source_pool().states.values()] if self._edge_sources_enabled() else [policy]
        level = max([phone_policy.level] + [source.level for source in source_policies])
        guild_id = int(getattr(item, "guild_id", 0) or 0)
        channel_id = int(getattr(item, "text_channel_id", 0) or 0)
        if not guild_id or not channel_id or not level:
            return
        now = time.monotonic()
        previous = policy.guild_notices.get(guild_id)
        notice_kind = policy.reserve_notice(guild_id, now=now, level=level)
        if notice_kind is None:
            return
        seconds = max([1, phone_policy.remaining_seconds(now=now)] + [source.remaining_seconds(now=now) for source in source_policies])
        if notice_kind == "initial":
            content = (
                "-# Usei outra voz pois os serviços da Microsoft estão limitando as requisições, "
                "talvez por spam ou uso excessivo. O Edge TTS vai fazer uma pausa de "
                f"**{seconds} segundos**. Enquanto isso, tente usar outro prefixo."
            )
            lifetime = 15
        else:
            content = (
                "-# Usei outra voz pq o Edge TTS tá **rate limitado**. "
                f"Próxima tentativa em **{seconds} segundos**."
            )
            lifetime = 10

        async def send_notice():
            try:
                bot = getattr(self, "bot", None)
                guild = bot.get_guild(guild_id) if bot is not None else None
                channel = guild.get_channel(channel_id) if guild is not None else None
                if channel is None and bot is not None:
                    channel = bot.get_channel(channel_id)
                if channel is None:
                    policy.undo_notice(guild_id, reserved_at=now, level=level, previous=previous)
                    return
                await channel.send(
                    content, delete_after=lifetime,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except Exception as exc:
                policy.undo_notice(guild_id, reserved_at=now, level=level, previous=previous)
                logger.warning("[tts_edge] aviso de rate limit indisponível | guild=%s erro_tipo=%s", guild_id, type(exc).__name__)

        self._schedule_tts_background(send_notice())

    def _edge_rate_limit_bypass(self, item: QueueItem) -> bool:
        if self._edge_sources_enabled():
            return not self._edge_select_source(item)
        # Do not reserve the one recovery probe if the local circuit will skip
        # synthesis anyway. A reserved probe must always own an actual request.
        if self._edge_circuit_is_open():
            return True
        policy = self._edge_rate_limit_policy()
        if not policy.should_bypass():
            if policy.level:
                item._edge_vps_probe = True
            return False
        return True

    def _edge_shared_worker_failed_before_vps(self, item: QueueItem) -> bool:
        job = getattr(item, "_tts_shared_job", None)
        if job is None or job.route != "worker":
            return False
        # All consumers of a shared request observed the same real attempt.
        item._edge_worker_attempted = True
        return not bool(getattr(job.item, "_edge_vps_attempted", False))

    async def _try_edge_vps_stream(self, state: GuildTTSState, item: QueueItem, *, store_in_cache: bool):
        if self._edge_sources_enabled():
            while self._edge_select_source(item):
                item._edge_phone_recovery = False
                item._edge_vps_recovery = True
                before = set(getattr(item, "_edge_sources_attempted", ()) or ())
                selected = item._edge_source_ip
                try:
                    handle = await self._prepare_edge_stream(state, item, store_in_cache=store_in_cache)
                    return handle.fifo_path, True
                except asyncio.CancelledError:
                    self._edge_source_release(item)
                    raise
                except Exception as exc:
                    # A producer transfers its lease to a private job item;
                    # merge its physical attempts before choosing another IP.
                    job = getattr(item, "_tts_shared_job", None)
                    if job is not None:
                        self._edge_source_merge(item, job.item)
                    self._edge_source_failed(item, exc)
                    self._edge_source_release(item)
                    item._edge_sources_attempted = before | set(getattr(item, "_edge_sources_attempted", ()) or ()) | {selected}
                    logger.warning("[tts_edge] origem progressiva indisponível | origem=%s guild=%s erro=%s", selected, item.guild_id, _tts_safe_exception_detail(exc))
            return None
        if self._edge_rate_limit_bypass(item):
            return None
        item._edge_phone_recovery = False
        item._edge_vps_recovery = True
        try:
            handle = await self._prepare_edge_stream(state, item, store_in_cache=store_in_cache)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("[tts_edge] recuperação VPS após stream Phone falhou | guild=%s erro=%s", item.guild_id, _tts_safe_exception_detail(exc))
            return None
        return handle.fifo_path, True

    async def _try_edge_vps_file(self, item: QueueItem) -> str | None:
        if self._edge_sources_enabled():
            while self._edge_select_source(item):
                selected = item._edge_source_ip
                item._edge_phone_recovery = False
                item._edge_vps_recovery = True
                try:
                    path = await self._run_timed_generation(
                        "edge", lambda: self._generate_edge_file(
                            item.text, item.voice, item.rate, item.pitch,
                            foreground=not bool(getattr(item, "_tts_prefetch", False)),
                            source_item=item,
                        ), guild_id=item.guild_id, item=item,
                    )
                except asyncio.CancelledError:
                    self._edge_source_release(item)
                    raise
                except Exception as exc:
                    self._edge_source_failed(item, exc)
                    self._edge_source_release(item)
                    item._edge_sources_attempted = set(getattr(item, "_edge_sources_attempted", ()) or ()) | {selected}
                    logger.warning("[tts_edge] origem de arquivo indisponível | origem=%s guild=%s erro=%s", selected, item.guild_id, _tts_safe_exception_detail(exc))
                    continue
                item._tts_actual_engine = "edge"
                item._tts_actual_item = None
                item._tts_audio_route = "local"
                item._tts_audio_origin = "generated"
                return path
            return None
        if self._edge_rate_limit_bypass(item):
            return None
        item._edge_vps_attempted = True
        try:
            path = await self._run_timed_generation(
                "edge", lambda: self._generate_edge_file(
                    item.text, item.voice, item.rate, item.pitch,
                    foreground=not bool(getattr(item, "_tts_prefetch", False)),
                ), guild_id=item.guild_id, item=item,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("[tts_edge] recuperação VPS após arquivo Phone falhou | guild=%s erro=%s", item.guild_id, _tts_safe_exception_detail(exc))
            return None
        item._tts_actual_engine = "edge"
        item._tts_actual_item = None
        item._tts_audio_route = "local"
        item._tts_audio_origin = "generated"
        return path

    def _edge_phone_policy(self) -> EdgeRateLimitPolicy:
        policy = getattr(self, "_tts_edge_phone_policy", None)
        if policy is None:
            policy = EdgeRateLimitPolicy(first_delay=TTS_EDGE_RATE_LIMIT_COOLDOWN_SECONDS)
            self._tts_edge_phone_policy = policy
        return policy

    def _edge_phone_available(self, item: QueueItem, *, streaming: bool) -> bool:
        if tts_first_audio_enabled_for(getattr(item, "guild_id", 0), "route"):
            return False
        if getattr(item, "_tts_music_worker_unavailable", False) or not self._tts_agent_route_available():
            return False
        route = self._tts_agent_route_state()
        if streaming and int(route.get("stream_protocol") or 0) < 2:
            return False
        available = {str(engine).strip().lower() for engine in (route.get("available_engines") or [])}
        if "edge" not in available:
            return False
        if time.monotonic() < getattr(self, "_tts_edge_phone_unavailable_until", 0.0):
            return False
        if getattr(item, "_edge_worker_attempted", False):
            return False
        return not self._edge_phone_policy().should_bypass()

    def _edge_phone_result(self, *, success: bool, error: Exception | None = None) -> None:
        policy = self._edge_phone_policy()
        metrics = self._get_metrics_store()
        if success:
            policy.success()
            self._tts_edge_phone_unavailable_until = 0.0
            metrics["edge_phone_recovery_success"] = int(metrics.get("edge_phone_recovery_success", 0) or 0) + 1
            return
        metrics["edge_phone_recovery_failures"] = int(metrics.get("edge_phone_recovery_failures", 0) or 0) + 1
        self._record_edge_phone_failure(error)

    def _record_edge_phone_failure(self, error: Exception | None) -> None:
        policy = self._edge_phone_policy()
        detail = str(error or "")
        if re.search(r"(?<!\d)429(?!\d)", detail):
            policy.failed_429()
        else:
            policy.failed_other()
            # Do not pay a second worker timeout for the next messages.
            self._tts_edge_phone_unavailable_until = time.monotonic() + 20.0

    async def _try_edge_phone_stream(self, state: GuildTTSState, item: QueueItem, *, store_in_cache: bool):
        if not self._edge_phone_available(item, streaming=True):
            return None
        setattr(item, "_edge_worker_attempted", True)
        setattr(item, "_edge_phone_recovery", True)
        item._edge_vps_recovery = False
        metrics = self._get_metrics_store()
        metrics["edge_phone_recovery_attempts"] = int(metrics.get("edge_phone_recovery_attempts", 0) or 0) + 1
        started = time.monotonic()
        try:
            handle = await self._prepare_edge_stream(state, item, store_in_cache=store_in_cache)
        except asyncio.CancelledError:
            self._edge_phone_policy().failed_other()
            raise
        except Exception as exc:
            self._edge_phone_result(success=False, error=exc)
            logger.warning("[tts_edge_phone] recuperação progressiva falhou | guild=%s erro=%s", item.guild_id, _tts_safe_exception_detail(exc))
            return None
        self._edge_phone_result(success=True)
        self._record_latency_sample("edge_phone_recovery_first_audio", (time.monotonic() - started) * 1000)
        return handle.fifo_path, True

    async def _try_edge_phone_file(self, item: QueueItem) -> str | None:
        if not self._edge_phone_available(item, streaming=False):
            return None
        setattr(item, "_edge_worker_attempted", True)
        setattr(item, "_edge_phone_recovery", True)
        self._observe_tts_route_decision(route="worker", reason="phone_recovery")
        metrics = self._get_metrics_store()
        metrics["edge_phone_recovery_attempts"] = int(metrics.get("edge_phone_recovery_attempts", 0) or 0) + 1
        started = time.monotonic()
        try:
            path = await self._generate_tts_agent_worker_file(item)
        except asyncio.CancelledError:
            self._edge_phone_policy().failed_other()
            raise
        except Exception as exc:
            self._record_route_engine_result("edge", "worker", (time.monotonic() - started) * 1000, error=exc)
            self._edge_phone_result(success=False, error=exc)
            logger.warning("[tts_edge_phone] recuperação por arquivo falhou | guild=%s erro=%s", item.guild_id, _tts_safe_exception_detail(exc))
            return None
        if str(getattr(item, "_tts_agent_selected_engine", "") or "").lower() != "edge":
            mismatch = RuntimeError("Phone Worker mudou a engine Edge")
            self._record_route_engine_result("edge", "worker", (time.monotonic() - started) * 1000, error=mismatch)
            self._edge_phone_result(success=False, error=mismatch)
            logger.warning("[tts_edge_phone] worker não preservou Edge; usando fallback | guild=%s", item.guild_id)
            return None
        duration = (time.monotonic() - started) * 1000
        cached = bool(getattr(item, "_tts_agent_synthesis_cache_hit", False))
        self._record_route_engine_result("edge", "worker", duration, cached=cached)
        if not cached:
            registrar_uso_tts(getattr(self, "bot", None), item, sintetizado=True)
            self._observe_tts_effective_route(route="worker", reason="phone_recovery")
        self._edge_phone_result(success=True)
        item._tts_actual_engine = "edge"
        item._tts_actual_item = None
        item._tts_audio_origin = "generated"
        item._tts_audio_route = "worker"
        return path

    def _edge_circuit_is_open(self) -> bool:
        if self._edge_sources_enabled():
            pool = self._edge_source_pool()
            now = time.monotonic()
            return bool(pool.states) and all(pool._circuit_open(state, now) for state in pool.states.values())
        if not TTS_EDGE_CIRCUIT_BREAKER_ENABLED:
            return False
        engine_metrics = self._get_engine_metrics("edge")
        failures = int(engine_metrics.get("consecutive_failures", 0) or 0)
        if failures < TTS_EDGE_CIRCUIT_BREAKER_FAILURES:
            return False
        last_error_at = float(engine_metrics.get("last_error_at", 0.0) or 0.0)
        return bool(
            last_error_at > 0.0
            and (time.time() - last_error_at) < TTS_EDGE_CIRCUIT_BREAKER_COOLDOWN_SECONDS
        )

    def _record_edge_circuit_bypass(self) -> None:
        metrics = self._get_metrics_store()
        metrics["edge_circuit_bypasses"] = int(metrics.get("edge_circuit_bypasses", 0) or 0) + 1

    def _edge_stream_handle_for_path(self, path: str | None) -> EdgeStreamHandle | None:
        if not path:
            return None
        return self._get_edge_stream_handles().get(os.path.abspath(str(path)))

    def _edge_streaming_allowed_for(self, item: QueueItem) -> tuple[bool, str]:
        if not (TTS_EDGE_VPS_FAST_PATH_ENABLED and TTS_EDGE_STREAMING_ENABLED):
            return False, "edge_stream_disabled"
        if str(getattr(item, "engine", "") or "").strip().lower() != "edge":
            return False, "not_edge"
        if os.name != "posix" or not callable(getattr(os, "mkfifo", None)):
            return False, "fifo_unsupported"
        guild_id = int(getattr(item, "guild_id", 0) or 0)
        guild = None
        get_guild = getattr(getattr(self, "bot", None), "get_guild", None)
        if guild_id and callable(get_guild):
            with contextlib.suppress(Exception):
                guild = get_guild(guild_id)
        get_vc = getattr(self, "_get_voice_client_for_guild", None)
        vc = get_vc(guild) if guild is not None and callable(get_vc) else None
        music_block = motivo_bloqueio_streaming_local(self.bot, guild_id, vc) if guild_id else None
        if music_block:
            return False, music_block
        return True, "allowed"

    def _gtts_streaming_allowed_for(self, item: QueueItem) -> tuple[bool, str]:
        if not TTS_GTTS_STREAMING_ENABLED:
            return False, "gtts_stream_disabled"
        if str(getattr(item, "engine", "") or "").strip().lower() != "gtts":
            return False, "not_gtts"
        if len(self._get_item_normalized_cache_text(item)) < TTS_GTTS_STREAM_MIN_CHARS:
            # Explicit opt-out for short-message decoder overlap.
            return False, "gtts_single_request"
        preferred, _ = self._tts_agent_should_try_worker(item)
        if preferred and int(self._tts_agent_route_state().get('stream_protocol') or 0) < 2:
            return False, "legacy_worker_file"
        if os.name != "posix" or not callable(getattr(os, "mkfifo", None)):
            return False, "fifo_unsupported"
        guild_id = int(getattr(item, "guild_id", 0) or 0)
        guild = None
        get_guild = getattr(getattr(self, "bot", None), "get_guild", None)
        if guild_id and callable(get_guild):
            with contextlib.suppress(Exception):
                guild = get_guild(guild_id)
        get_vc = getattr(self, "_get_voice_client_for_guild", None)
        vc = get_vc(guild) if guild is not None and callable(get_vc) else None
        music_block = motivo_bloqueio_streaming_local(self.bot, guild_id, vc) if guild_id else None
        if music_block:
            return False, music_block
        return True, "allowed"

    def _cleanup_stale_edge_stream_files(self) -> None:
        _ensure_tts_temp_dirs()
        active_paths: set[str] = set()
        try:
            active_handles = list(self._get_edge_stream_handles().values())
        except RuntimeError:
            # O warmup pode rodar em thread enquanto o loop registra um novo
            # stream. Nesse caso é mais seguro adiar a limpeza inteira.
            return
        for handle in active_handles:
            if handle.fifo_path:
                active_paths.add(os.path.abspath(handle.fifo_path))
            if handle.part_path:
                active_paths.add(os.path.abspath(handle.part_path))
        try:
            active_paths.update(self._get_stream_cache_parts())
        except RuntimeError:
            return
        try:
            with os.scandir(_RUNTIME_DIR) as iterator:
                entries = list(iterator)
        except FileNotFoundError:
            return
        for entry in entries:
            path = os.path.abspath(entry.path)
            if path in active_paths:
                continue
            is_stream_part = entry.name.endswith(".edge-stream.tmp")
            is_stream_fifo = entry.name.endswith(".edge-stream.mp3")
            if not (is_stream_part or is_stream_fifo):
                continue
            try:
                mode = entry.stat(follow_symlinks=False).st_mode
            except FileNotFoundError:
                continue
            if is_stream_part or stat.S_ISFIFO(mode):
                with contextlib.suppress(FileNotFoundError, OSError):
                    os.remove(path)

    def _make_runtime_unique_path(self, *, suffix: str) -> str:
        _ensure_tts_temp_dirs()
        for _ in range(16):
            path = os.path.join(_RUNTIME_DIR, f"tts_{uuid.uuid4().hex}{suffix}")
            if not os.path.lexists(path):
                return path
        raise RuntimeError("não foi possível reservar um nome temporário TTS")

    def _make_edge_stream_fifo(self) -> str:
        _ensure_tts_temp_dirs()
        for attempt in range(3):
            path = os.path.join(_RUNTIME_DIR, f'tts_{uuid.uuid4().hex}.edge-stream.mp3')
            try:
                os.mkfifo(path, mode=0o600)
                return path
            except FileNotFoundError:
                _ensure_tts_temp_dirs(force=True)
            except FileExistsError:
                continue
        raise RuntimeError('não foi possível criar FIFO temporário TTS')

    @staticmethod
    def _edge_stream_audio_chunk(message: Any) -> bytes:
        if not isinstance(message, dict) or str(message.get("type") or "").lower() != "audio":
            return b""
        data = message.get("data")
        if isinstance(data, bytes):
            return data
        if isinstance(data, (bytearray, memoryview)):
            return bytes(data)
        return b""

    async def _edge_stream_enqueue(self, handle: EdgeStreamHandle, data: bytes) -> None:
        if not data or handle.consumer_abandoned:
            return
        if len(data) <= TTS_EDGE_STREAM_CHUNK_BYTES:
            await handle.queue.put(data)
            return
        data_view = memoryview(data)
        for offset in range(0, len(data_view), TTS_EDGE_STREAM_CHUNK_BYTES):
            if handle.consumer_abandoned:
                return
            await handle.queue.put(data_view[offset:offset + TTS_EDGE_STREAM_CHUNK_BYTES])

    async def _signal_stream_end(self, handle: EdgeStreamHandle) -> None:
        handle.producer_done.set()
        if handle.consumer_abandoned:
            return
        await handle.queue.put(_TTS_STREAM_END)

    @staticmethod
    def _release_edge_stream_slot(handle: EdgeStreamHandle) -> None:
        # Cancelar um asyncio.Future retornado por run_in_executor não encerra a
        # requisição gTTS que já está rodando na thread. Mantenha a vaga física
        # ocupada até essa thread realmente devolver o controle.
        blocking_future = handle.blocking_future
        if (
            handle.engine == "gtts"
            and not handle.semaphore_released
            and blocking_future is not None
            and not blocking_future.done()
        ):
            if not handle.semaphore_release_deferred:
                handle.semaphore_release_deferred = True

                def _release_after_physical_stop(done_future: asyncio.Future) -> None:
                    handle.semaphore_release_deferred = False
                    if not handle.semaphore_released and handle.semaphore is not None:
                        handle.semaphore_released = True
                        handle.semaphore.release()
                    with contextlib.suppress(BaseException):
                        done_future.exception()

                blocking_future.add_done_callback(_release_after_physical_stop)
            return
        if not handle.semaphore_released and handle.semaphore is not None:
            handle.semaphore_released = True
            handle.semaphore.release()
        if not handle.prefetch_semaphore_released and handle.prefetch_semaphore is not None:
            handle.prefetch_semaphore_released = True
            handle.prefetch_semaphore.release()

    async def _edge_stream_pipe_writer(self, handle: EdgeStreamHandle) -> None:
        fd: int | None = None
        try:
            deadline = time.monotonic() + TTS_EDGE_STREAM_PIPE_OPEN_TIMEOUT_SECONDS
            while not handle.consumer_abandoned:
                try:
                    flags = os.O_WRONLY | os.O_NONBLOCK
                    flags |= getattr(os, "O_CLOEXEC", 0)
                    fd = os.open(handle.fifo_path, flags)
                    break
                except OSError as exc:
                    if exc.errno not in {errno.ENXIO, errno.ENOENT} or time.monotonic() >= deadline:
                        raise
                    await asyncio.sleep(0.001)

            if fd is None or handle.consumer_abandoned:
                return
            if fcntl is not None and hasattr(fcntl, "F_SETPIPE_SZ"):
                with contextlib.suppress(OSError, ValueError):
                    current_pipe_bytes = (
                        fcntl.fcntl(fd, fcntl.F_GETPIPE_SZ)
                        if hasattr(fcntl, "F_GETPIPE_SZ")
                        else 0
                    )
                    if current_pipe_bytes < TTS_EDGE_STREAM_PIPE_BYTES:
                        fcntl.fcntl(fd, fcntl.F_SETPIPE_SZ, TTS_EDGE_STREAM_PIPE_BYTES)
            handle.writer_ready.set()

            while not handle.consumer_abandoned:
                try:
                    chunk = handle.queue.get_nowait()
                except asyncio.QueueEmpty:
                    if handle.producer_done.is_set():
                        break
                    chunk = await handle.queue.get()

                if chunk is _TTS_STREAM_END:
                    handle.queue.task_done()
                    break

                view = memoryview(chunk)
                try:
                    while view and not handle.consumer_abandoned:
                        try:
                            written = os.write(fd, view)
                            view = view[written:]
                        except BlockingIOError:
                            await wait_writable(fd)
                finally:
                    handle.queue.task_done()
        except asyncio.CancelledError:
            raise
        except (BrokenPipeError, ConnectionError, OSError, FalhaFilaRust) as exc:
            handle.pipe_error = exc
            handle.consumer_abandoned = True
            if isinstance(exc, FalhaFilaRust):
                metricas = self._get_metrics_store()
                nome = "tts_fluxo_rust_falhas_em_reproducao"
                metricas[nome] = int(metricas.get(nome, 0)) + 1
            cancelar_fila = getattr(handle.queue, "cancelar", None)
            if callable(cancelar_fila):
                cancelar_fila()
            producer_task = handle.producer_task
            if producer_task is not None and not producer_task.done():
                producer_task.cancel()
            if TTS_DEBUG_LOGS:
                self._log_debug(
                    f"[tts_edge_stream] consumidor encerrou | guild={handle.item.guild_id} erro={type(exc).__name__}: {exc}"
                )
        finally:
            handle.writer_ready.set()
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)

    @staticmethod
    def _close_edge_stream_reader_anchor(handle: EdgeStreamHandle) -> None:
        with handle.reader_anchor_lock:
            fd = handle.reader_anchor_fd
            handle.reader_anchor_fd = None
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)

    async def _activate_edge_stream(self, handle: EdgeStreamHandle) -> None:
        if handle.activated:
            return
        from .source_rust import uses_native_source
        if uses_native_source(handle):
            # Native FFmpeg consumes the shared replay directly. The FIFO path
            # remains a lookup handle for legacy routing and cleanup only.
            handle.activated = True
            handle.writer_ready.set()
            return
        # O writer abre somente quando o leitor real do FFmpeg existe. Uma
        # âncora O_RDWR parecia antecipar o handoff, mas mantinha artificialmente
        # um writer vivo e podia impedir o EOF/primeiro PCM em áudios curtos.
        handle.activated = True
        handle.writer_task = asyncio.create_task(self._edge_stream_pipe_writer(handle))
        await asyncio.sleep(0)
        if handle.writer_task.done() and handle.pipe_error is not None:
            raise RuntimeError("escritor FIFO do TTS não iniciou") from handle.pipe_error

    async def _finalize_edge_stream(self, handle: EdgeStreamHandle, *, cancel: bool = False) -> None:
        if handle.cleaned:
            return
        native_source = getattr(handle, '_native_source', None)
        if native_source is not None:
            with contextlib.suppress(Exception):
                native_source.cleanup()
            handle._native_source = None
        early_source = getattr(handle, '_early_source', None)
        if early_source is not None:
            with contextlib.suppress(Exception):
                early_source.cleanup()
            handle._early_source = None
        early_read = getattr(handle, '_early_read', None)
        if early_read is not None and not early_read.done():
            early_read.add_done_callback(lambda future: future.exception() if not future.cancelled() else None)
        if getattr(handle, '_early_counted', False):
            self._tts_early_decoders = max(0, getattr(self, '_tts_early_decoders', 1) - 1)
            handle._early_counted = False
        if cancel:
            handle.consumer_abandoned = True
            handle.stop_requested.set()
            cancelar_fila = getattr(handle.queue, "cancelar", None)
            if callable(cancelar_fila):
                cancelar_fila()  # Desperta to_thread preso no Condvar Rust.
            blocking_future = handle.blocking_future
            if (
                handle.engine != "gtts"
                and blocking_future is not None
                and not blocking_future.done()
            ):
                blocking_future.cancel()
            for task in (handle.writer_task, handle.producer_task):
                if task is not None and not task.done():
                    task.cancel()

        tasks = [task for task in (handle.writer_task, handle.producer_task) if task is not None]
        if tasks:
            with contextlib.suppress(BaseException):
                await asyncio.gather(*tasks, return_exceptions=True)
        if handle.mecanismo_fila == "rust":
            with contextlib.suppress(Exception):
                dados_fila = handle.queue.estatisticas()
                metricas_fila = self._get_metrics_store()
                for campo in ("bytes_escritos", "bytes_lidos", "bytes_descartados",
                              "prazos_escrita_esgotados", "prazos_leitura_esgotados"):
                    nome = f"tts_fluxo_rust_{campo}"
                    metricas_fila[nome] = int(metricas_fila.get(nome, 0)) + int(dados_fila.get(campo, 0))
                nome = "tts_fluxo_rust_pico_bytes"
                metricas_fila[nome] = max(int(metricas_fila.get(nome, 0)),
                                          int(dados_fila.get("maior_ocupacao_bytes", 0)))
        self._release_edge_stream_slot(handle)
        self._close_edge_stream_reader_anchor(handle)

        handle.cleaned = True
        if handle.shared_job is not None:
            job = handle.shared_job
            self._release_shared_job(job)
            handle.shared_job = None
            if not job.references and job.item.engine == "edge" and job.task is not None:
                await asyncio.gather(job.task, return_exceptions=True)
                self._close_shared_job_when_idle(job)
        if handle.fifo_path:
            self._get_edge_stream_handles().pop(os.path.abspath(handle.fifo_path), None)
            with contextlib.suppress(FileNotFoundError, OSError):
                os.remove(handle.fifo_path)
        if handle.part_path and (handle.cache_task is None or handle.cache_task.done()):
            with contextlib.suppress(FileNotFoundError, OSError):
                os.remove(handle.part_path)

    async def _discard_edge_stream_path(self, path: str | None) -> None:
        cd_handle = getattr(self, '_cd_stream_for_path', lambda _: None)(path)
        if cd_handle is not None:
            await self._finalize_cd_pcm_stream(cd_handle, cancel=True)
            return
        handle = self._edge_stream_handle_for_path(path)
        if handle is not None:
            await self._finalize_edge_stream(handle, cancel=True)
            return
        if path:
            self._audio_leases().remove(path)

    def _cancel_edge_streams(self) -> None:
        handles = list(self._get_edge_stream_handles().values())
        self._get_edge_stream_handles().clear()
        for handle in handles:
            handle.consumer_abandoned = True
            handle.stop_requested.set()
            cancelar_fila = getattr(handle.queue, "cancelar", None)
            if callable(cancelar_fila):
                cancelar_fila()
            handle.cleaned = True
            native_source = getattr(handle, '_native_source', None)
            if native_source is not None:
                with contextlib.suppress(Exception):
                    native_source.cleanup()
                handle._native_source = None
            early = getattr(handle, '_early_source', None)
            if early is not None:
                with contextlib.suppress(Exception):
                    early.cleanup()
                handle._early_source = None
            if getattr(handle, '_early_counted', False):
                self._tts_early_decoders = max(0, getattr(self, '_tts_early_decoders', 1) - 1)
                handle._early_counted = False
            if handle.shared_job is not None:
                self._release_shared_job(handle.shared_job)
                handle.shared_job = None
            blocking_future = handle.blocking_future
            if (
                handle.engine != "gtts"
                and blocking_future is not None
                and not blocking_future.done()
            ):
                blocking_future.cancel()
            for task in (handle.writer_task, handle.producer_task):
                if task is not None and not task.done():
                    task.cancel()
            self._release_edge_stream_slot(handle)
            self._close_edge_stream_reader_anchor(handle)
            if handle.fifo_path:
                with contextlib.suppress(FileNotFoundError, OSError):
                    os.remove(handle.fifo_path)
            if handle.part_path and (handle.cache_task is None or handle.cache_task.done()):
                with contextlib.suppress(FileNotFoundError, OSError):
                    os.remove(handle.part_path)

    async def _get_phone_worker_http_session(self) -> aiohttp.ClientSession:
        session = getattr(self, "_phone_worker_http_session", None)
        if session is None or getattr(session, "closed", True):
            connector = aiohttp.TCPConnector(
                limit=8,
                ttl_dns_cache=300,
                keepalive_timeout=30,
                enable_cleanup_closed=True,
            )
            session = aiohttp.ClientSession(connector=connector, timeout=aiohttp.ClientTimeout(total=None))
            setattr(self, "_phone_worker_http_session", session)
        return session

    async def _get_phone_worker_bulk_http_session(self) -> aiohttp.ClientSession:
        if PHONE_WORKER_TRANSPORT != "ssh":
            return await self._get_phone_worker_http_session()
        session = getattr(self, "_phone_worker_bulk_http_session", None)
        if session is None or getattr(session, "closed", True):
            connector = aiohttp.TCPConnector(limit=4, ttl_dns_cache=15, keepalive_timeout=15)
            session = aiohttp.ClientSession(connector=connector, timeout=aiohttp.ClientTimeout(total=None))
            self._phone_worker_bulk_http_session = session
        return session

    def _retire_phone_worker_http_generation(self) -> None:
        """New requests use fresh pools; in-flight audio keeps its own session."""
        for name in ("_phone_worker_http_session", "_phone_worker_bulk_http_session"):
            old = getattr(self, name, None)
            if old is None or getattr(old, "closed", True):
                continue
            # Capture and detach before yielding. A late closer cannot detach
            # the pool created by a newer generation.
            setattr(self, name, None)
            async def retire(session=old):
                try:
                    while not session.closed and getattr(getattr(session, "connector", None), "_acquired", ()):
                        await asyncio.sleep(0.05)
                finally:
                    if not session.closed:
                        await session.close()
            asyncio.get_running_loop().create_task(retire())

    def _close_phone_worker_http_session(self) -> None:
        bulk = getattr(self, '_phone_worker_bulk_http_session', None)
        if bulk is not None and not getattr(bulk, 'closed', True):
            self._phone_worker_bulk_http_session = None
            try:
                asyncio.get_running_loop().create_task(bulk.close())
            except RuntimeError:
                pass
        session = getattr(self, '_phone_worker_http_session', None)
        if session is None or getattr(session, 'closed', True):
            return
        workers = [state.worker_task for state in self.guild_states.values()
                   if state.worker_task is not None and not state.worker_task.done()]
        async def close_after_cancellation():
            if workers:
                await asyncio.gather(*workers, return_exceptions=True)
            if getattr(self, '_phone_worker_http_session', None) is session:
                self._phone_worker_http_session = None
            await session.close()
        try:
            asyncio.get_running_loop().create_task(close_after_cancellation())
        except RuntimeError:
            pass

    @staticmethod
    def _parse_header_bool(value: Any) -> bool:
        return str(value or "").strip().lower() in {"1", "true", "yes", "sim", "on"}

    @staticmethod
    def _parse_header_float(value: Any) -> float | None:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            return float(text)
        except Exception:
            return None


    def _tts_agent_base_configured(self) -> bool:
        return bool(TTS_WORKER_AGENT_ENABLED and PHONE_WORKER_ENABLED and PHONE_WORKER_HOST and PHONE_WORKER_TOKEN)

    def _tts_agent_route_state(self) -> dict[str, Any]:
        state = getattr(self, "_tts_agent_route", None)
        if not isinstance(state, dict):
            state = {
                "route": "vps",
                "ok": False,
                "enabled": bool(TTS_WORKER_AGENT_ENABLED),
                "reason": "not_checked",
                "worker_id": "",
                "worker_version": "",
                "engine": "",
                "available_engines": [],
                "last_ok_monotonic": 0.0,
                "last_check_monotonic": 0.0,
                "disabled_until_monotonic": 0.0,
                "failure_count": 0,
                "last_error": "",
                "queue_active": 0,
                "queue_limit": 0,
                "avg_synth_ms": 0.0,
                "last_requested_engine": "",
                "last_selected_engine": "",
                "last_audio_format": "",
                "last_audio_bytes": 0,
                "last_cache_hit": None,
                "last_synth_ms": 0.0,
                "voice_agent": {},
            }
            setattr(self, "_tts_agent_route", state)
        return state

    def _tts_agent_public_snapshot(self) -> dict[str, Any]:
        state = dict(self._tts_agent_route_state())
        now = time.monotonic()
        last_ok = float(state.get("last_ok_monotonic") or 0.0)
        last_check = float(state.get("last_check_monotonic") or 0.0)
        disabled_until = float(state.get("disabled_until_monotonic") or 0.0)
        return {
            "enabled": bool(state.get("enabled")),
            "route": str(state.get("route") or "vps"),
            "ok": bool(state.get("ok")),
            "reason": str(state.get("reason") or ""),
            "worker_id": str(state.get("worker_id") or ""),
            "worker_version": str(state.get("worker_version") or ""),
            "engine": str(state.get("engine") or ""),
            "available_engines": list(state.get("available_engines") or [])[:8],
            "teto_backend": str(state.get("teto_backend") or ""),
            "teto_reading_mode": str(state.get("teto_reading_mode") or ""),
            "ttv_personal_settings": bool(state.get("ttv_personal_settings")),
            "ttv_performance_protocol": int(state.get("ttv_performance_protocol") or 0),
            "ttv_background_protocol": int(state.get("ttv_background_protocol") or 0),
            "ttv_pcm_stream_protocol": int(state.get("ttv_pcm_stream_protocol") or 0),
            "ttv_voices": list(state.get("ttv_voices") or [])[:25],
            "ttv_languages": list(state.get("ttv_languages") or [])[:2],
            "last_ok_age_seconds": round(now - last_ok, 1) if last_ok else None,
            "last_check_age_seconds": round(now - last_check, 1) if last_check else None,
            "cooldown_remaining_seconds": round(max(0.0, disabled_until - now), 1),
            "failure_count": int(state.get("failure_count") or 0),
            "last_error": str(state.get("last_error") or "")[:180],
            "queue_active": int(state.get("queue_active") or 0),
            "queue_limit": int(state.get("queue_limit") or 0),
            "avg_synth_ms": float(state.get("avg_synth_ms") or 0.0),
            "last_requested_engine": str(state.get("last_requested_engine") or ""),
            "last_selected_engine": str(state.get("last_selected_engine") or ""),
            "last_audio_format": str(state.get("last_audio_format") or ""),
            "last_audio_bytes": int(state.get("last_audio_bytes") or 0),
            "last_cache_hit": state.get("last_cache_hit") if isinstance(state.get("last_cache_hit"), bool) else None,
            "last_synth_ms": float(state.get("last_synth_ms") or 0.0),
            "last_route_decision": str(state.get("last_route_decision") or ""),
            "last_route_reason": str(state.get("last_route_reason") or ""),
            "last_effective_route": str(state.get("last_effective_route") or ""),
            "last_effective_reason": str(state.get("last_effective_reason") or ""),
            "connection": dict(state.get("connection") or {}),
            "voice_agent": dict(state.get("voice_agent") or {}),
        }

    def _tts_agent_set_route(
        self,
        *,
        route: str,
        ok: bool,
        reason: str,
        worker_id: str = "",
        worker_version: str = "",
        engine: str = "",
        available_engines: list[Any] | None = None,
        last_error: str = "",
        queue_active: int | None = None,
        queue_limit: int | None = None,
        avg_synth_ms: float | None = None,
        last_requested_engine: str | None = None,
        last_selected_engine: str | None = None,
        last_audio_format: str | None = None,
        last_audio_bytes: int | None = None,
        last_cache_hit: bool | None = None,
        last_synth_ms: float | None = None,
        reset_failures: bool = False,
    ) -> None:
        state = self._tts_agent_route_state()
        if worker_id and worker_id != state.get("worker_id"):
            state["stream_protocol"] = 0
            state["cache_binary_protocol"] = 0
            self._tts_route_measurements = RouteMeasurements()
        now = time.monotonic()
        state.update({
            "route": route if route in {"worker", "vps"} else "vps",
            "ok": bool(ok),
            "enabled": bool(TTS_WORKER_AGENT_ENABLED),
            "reason": str(reason or "unknown")[:160],
            "worker_id": str(worker_id or state.get("worker_id") or "")[:120],
            "worker_version": str(worker_version or state.get("worker_version") or "")[:80],
            "engine": str(engine or state.get("engine") or "")[:80],
            "available_engines": [str(x)[:40] for x in (available_engines if available_engines is not None else state.get("available_engines") or [])][:8],
            "last_check_monotonic": now,
            "last_error": str(last_error or "")[:220],
        })
        if ok:
            state["last_ok_monotonic"] = now
        if queue_active is not None:
            state["queue_active"] = int(queue_active)
        if queue_limit is not None:
            state["queue_limit"] = int(queue_limit)
        if avg_synth_ms is not None:
            state["avg_synth_ms"] = round(float(avg_synth_ms or 0.0), 2)
        if last_requested_engine is not None:
            state["last_requested_engine"] = str(last_requested_engine or "")[:80]
        if last_selected_engine is not None:
            state["last_selected_engine"] = str(last_selected_engine or "")[:80]
        if last_audio_format is not None:
            state["last_audio_format"] = str(last_audio_format or "")[:24]
        if last_audio_bytes is not None:
            state["last_audio_bytes"] = max(0, int(last_audio_bytes or 0))
        if last_cache_hit is not None:
            state["last_cache_hit"] = bool(last_cache_hit)
        if last_synth_ms is not None:
            state["last_synth_ms"] = round(float(last_synth_ms or 0.0), 2)
        if reset_failures:
            state["failure_count"] = 0
            state["disabled_until_monotonic"] = 0.0

    def _tts_agent_route_available(self) -> bool:
        if not self._tts_agent_base_configured():
            return False
        state = self._tts_agent_route_state()
        now = time.monotonic()
        if now < float(state.get("disabled_until_monotonic") or 0.0):
            return False
        if state.get("route") != "worker" or not bool(state.get("ok")):
            return False
        last_ok = float(state.get("last_ok_monotonic") or 0.0)
        if not last_ok or now - last_ok > TTS_WORKER_AGENT_STALE_SECONDS:
            return False
        return True

    def _tts_phone_worker_online_for_ui(self) -> bool:
        """Disponibilidade do aparelho para UI, sem exigir que a Teto esteja pronta.

        O registry é a fonte principal porque distingue "worker online" de
        "renderer indisponível" (bateria, assets, recurso pesado etc.). O estado
        do health TTS entra apenas como fallback quando o registry não puder ser
        lido. Nenhuma chamada de rede é feita ao abrir o painel.
        """
        try:
            from utility.commands.workers_registry import get_core_workers_registry

            snapshot = get_core_workers_registry().snapshot(lock_timeout_seconds=0.01)
            workers = snapshot.get("workers") if isinstance(snapshot, dict) else None
            if isinstance(workers, list):
                for worker in workers:
                    if not isinstance(worker, dict) or not bool(worker.get("online")):
                        continue
                    runtime_kind = str(worker.get("runtime_kind") or "").strip().lower()
                    source = str(worker.get("source") or "").strip().lower()
                    if runtime_kind == "apk" or source.startswith("core-worker-apk"):
                        continue
                    roles = {str(value or "").strip().lower() for value in (worker.get("roles") or [])}
                    capabilities = {
                        str(value or "").strip().lower() for value in (worker.get("capabilities") or [])
                    }
                    if "phone-worker" in (roles | capabilities):
                        return True
                return False
        except Exception:
            pass

        if not self._tts_agent_base_configured():
            return False
        state = self._tts_agent_route_state()
        last_check = float(state.get("last_check_monotonic") or 0.0)
        if not last_check or time.monotonic() - last_check > TTS_WORKER_AGENT_STALE_SECONDS:
            return False
        reason = str(state.get("reason") or "").strip().lower()
        return reason not in {
            "health_error", "worker_base_unavailable", "disabled_or_unconfigured", "not_checked"
        }

    def _ttv_voice_status(self, voice_id: str = DEFAULT_VOICE_ID) -> dict[str, Any]:
        """Read readiness advertised by the worker without doing network I/O."""
        result = worker_voice_details(self._tts_agent_route_state(), voice_id)
        online = self._tts_phone_worker_online_for_ui()
        result.update(online=online, ready=bool(online and self._tts_agent_route_available()
                                               and result["ready"] and result["available"]))
        return result

    async def _ttv_preview_mp3(self, guild_id: int, user_id: int, settings: dict | None = None) -> bytes:
        """Generate a private sample without joining voice or queuing a message."""
        if settings is None:
            db = self._get_db()
            if db is None:
                raise RuntimeError("Não consegui carregar seus ajustes de TTV.")
            settings = await self._maybe_await(db.resolve_tts(guild_id, user_id))
        preferences = resolve_preferences(settings, default_pitch=TTS_TETO_DEFAULT_PITCH_SEMITONES)
        status = self._ttv_voice_status(preferences["ttv_voice_id"])
        if not status["online"] or not status["ready"]:
            raise RuntimeError(f"{status['name']} está indisponível agora. Seus ajustes continuam salvos.")
        if not status["supports_personal_rate"]:
            raise RuntimeError("Atualize o worker para usar os ajustes pessoais de TTV.")
        language = preferences["ttv_language"]
        if language not in status["languages"]:
            raise RuntimeError(f"{get_voice(preferences['ttv_voice_id']).name} não está disponível em {language}. Confira a voicebank dessa voz no worker.")
        item = QueueItem(guild_id=int(guild_id), channel_id=0, author_id=int(user_id),
                         text="Hello. How are you?" if language == "en-US" else "Olá. Como você está?",
                         engine="teto", voice=preferences["ttv_voice_id"],
                         language=language, rate="1.0", pitch="+0Hz",
                         teto_pitch_semitones=preferences["ttv_pitch_semitones"], **preferences,
                         **payload_efeitos_tts(settings.get('advanced_nightcore_level', 0),
                             settings.get('advanced_slowed_level', 0), settings.get('advanced_reverb_level', 0)))
        self._snapshot_tts_item(item)
        effect_filter = self._tts_effect_filter(item)
        # A newly installed bank needs one cold native analysis. Keep this
        # larger budget private to the preview, outside ordinary voice queues.
        item._ttv_preview = True
        path = ""
        process = None
        try:
            path = await self._generate_tts_agent_worker_file(item)
            if not os.path.isfile(path) or not 0 < os.path.getsize(path) <= TTS_TETO_MAX_AUDIO_MB * 1024 * 1024:
                raise RuntimeError("A amostra retornou um arquivo de áudio inválido.")
            if os.path.splitext(path)[1].lower() == ".mp3" and not effect_filter:
                def read_mp3():
                    with open(path, "rb") as audio:
                        return audio.read()
                return await asyncio.to_thread(read_mp3)
            process = await asyncio.create_subprocess_exec(
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-i", path,
                *(["-af", effect_filter] if effect_filter else []),
                "-t", "15", "-vn", "-ac", "1", "-ar", "44100", "-codec:a", "libmp3lame",
                "-b:a", "192k", "-f", "mp3", "pipe:1",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            data, _error = await asyncio.wait_for(process.communicate(), timeout=20)
            if process.returncode != 0 or not data or len(data) > 1024 * 1024:
                raise RuntimeError("Não consegui converter a amostra para MP3.")
            return data
        finally:
            if process is not None and process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
            if path:
                with contextlib.suppress(FileNotFoundError, OSError):
                    os.remove(path)

    async def _ttv_message_mp3(self, item: QueueItem, *, max_bytes: int = 8 * 1024 * 1024) -> bytes:
        """Export the prepared voice payload without UI-only readiness gates.

        The real generator retains its route, voice, protocol and response-hash
        checks. Personal effects are applied once, when encoding the attachment.
        """
        item._ttv_export_stage = "validate"
        if str(item.engine or "").lower() != "teto":
            raise TTVSingingError("A exportação em MP3 usa o TextToVocaloid.")
        self._snapshot_tts_item(item)
        max_bytes = max(1, min(8 * 1024 * 1024, int(max_bytes)))
        max_duration = 120.0
        probe_limit = max_duration + 1.0
        arrangement = getattr(item, "ttv_arrangement", None)
        score = getattr(item, "ttv_score", None)
        musical = arrangement if isinstance(arrangement, dict) else score
        if isinstance(musical, dict) and float(musical.get("duration_ms") or 0) > max_duration * 1000:
            raise TTVSingingError("Use um trecho de até 2 minutos para exportar o MP3.", code="ttv_export_too_long")

        item._ttv_preview = True
        path, process = "", None
        try:
            # A missing/stale cached route may recover on this explicit request.
            # Let the generator decide whether its verified route or CD cache is
            # usable; the interface's separate worker registry is not involved.
            if not self._tts_agent_route_available() and self._tts_agent_base_configured():
                item._ttv_export_stage = "health"
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._probe_tts_agent_health_once(), timeout=10)
            item._ttv_export_stage = "render"
            try:
                path = await asyncio.wait_for(self._generate_tts_agent_worker_file(item), timeout=180)
            except RuntimeError as error:
                if str(error) == "TTS Agent indisponível pela rota cacheada":
                    raise TTVSingingError("O sintetizador está indisponível agora.", code="ttv_export_worker_unavailable") from error
                raise
            item._ttv_export_stage = "read"
            if not os.path.isfile(path) or not 0 < os.path.getsize(path) <= 32 * 1024 * 1024:
                raise TTVSingingError("O sintetizador retornou um arquivo de áudio inválido.", code="ttv_export_audio_invalid")

            # Decode dry audio with the FFmpeg already required for playback.
            # A bounded probe avoids a separate ffprobe dependency and rejects
            # long sources rather than delivering a silently truncated MP3.
            item._ttv_export_stage = "probe"
            try:
                process = await asyncio.create_subprocess_exec(
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-i", path,
                    "-vn", "-t", str(probe_limit), "-nostats", "-progress", "pipe:1", "-f", "null", "-",
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
            except FileNotFoundError as error:
                raise TTVSingingError("O conversor de áudio não está instalado no servidor.", code="ttv_export_ffmpeg_missing") from error
            duration_data, _ = await asyncio.wait_for(process.communicate(), timeout=10)
            if process.returncode != 0:
                raise TTVSingingError("Não consegui ler o áudio gerado para exportar.", code="ttv_export_probe_failed")
            durations = []
            for line in duration_data.decode("ascii", errors="replace").splitlines():
                key, separator, value = line.partition("=")
                if not separator:
                    continue
                try:
                    if key == "out_time_us":
                        duration = float(value) / 1_000_000
                    elif key == "out_time":
                        hours, minutes, seconds = value.split(":")
                        duration = float(hours) * 3600 + float(minutes) * 60 + float(seconds)
                    else:
                        continue
                except (ValueError, OverflowError):
                    continue
                if math.isfinite(duration) and duration > 0:
                    durations.append(duration)
            if not durations:
                raise TTVSingingError("Não consegui verificar a duração do áudio gerado.", code="ttv_export_probe_failed")
            duration = max(durations)
            speed, tail = self._tts_effect_timing(item)
            if duration >= probe_limit - 0.001 or duration / speed + tail > max_duration:
                raise TTVSingingError("O MP3 com esses efeitos deve ter até 2 minutos.", code="ttv_export_too_long")

            item._ttv_export_stage = "encode"
            effect_filter = self._tts_effect_filter(item)
            try:
                process = await asyncio.create_subprocess_exec(
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-i", path,
                    *(["-af", effect_filter] if effect_filter else []),
                    "-vn", "-map_metadata", "-1", "-ac", "2" if arrangement is not None else "1",
                    "-ar", "44100", "-codec:a", "libmp3lame", "-b:a", "192k",
                    "-fs", str(max_bytes + 1), "-f", "mp3", "pipe:1",
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
            except FileNotFoundError as error:
                raise TTVSingingError("O conversor de áudio não está instalado no servidor.", code="ttv_export_ffmpeg_missing") from error
            data, _ = await asyncio.wait_for(process.communicate(), timeout=25)
            if process.returncode != 0 or not data:
                raise TTVSingingError("Não consegui converter a mensagem para MP3.", code="ttv_export_encode_failed")
            if len(data) > max_bytes:
                raise TTVSingingError("O MP3 excede o limite de tamanho para anexos.", code="ttv_export_too_large")
            return data
        except asyncio.TimeoutError:
            raise TTVSingingError("A geração do MP3 demorou demais. Tente novamente.", code="ttv_singing_timeout") from None
        finally:
            if process is not None and process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
            if path:
                with contextlib.suppress(FileNotFoundError, OSError):
                    os.remove(path)

    async def _cd_preview_mp3(self, guild_id: int, user_id: int, *, melody_id: str = DEFAULT_MELODY_ID,
                              settings: dict | None = None) -> bytes:
        """Sing the selected melody privately through the verified worker route."""
        if settings is None:
            db = self._get_db()
            if db is None:
                raise TTVSingingError("Não consegui carregar seus ajustes de canto.")
            settings = await self._maybe_await(db.resolve_tts(guild_id, user_id))
        preferences = resolve_preferences(settings, default_pitch=TTS_TETO_DEFAULT_PITCH_SEMITONES)
        preferences.update(ttv_pitch_semitones="+0.0", ttv_speech_rate=1.0)
        status = self._ttv_voice_status(preferences["ttv_voice_id"])
        if not status["online"] or not status["ready"]:
            raise TTVSingingError("A vocaloid está indisponível para gerar a amostra.")
        if status.get("singing_available") is False:
            raise TTVSingingError("O banco de canto está indisponível.", code="ttv_singing_bank_missing")
        language = preferences["ttv_language"]
        if language not in status["languages"]:
            raise TTVSingingError("O idioma selecionado está indisponível para essa vocaloid.")
        from osaka_cd.runtime import pin_snapshot
        with pin_snapshot():
            score = score_for_melody(melody_id)
            text = preview_text_for_melody(melody_id, language)
            arrangement = execution_arrangement(arrangement_for_melody(melody_id, preview=True),
                                                preferences['ttv_voice_id'], message=False)
        item = QueueItem(guild_id=int(guild_id), channel_id=0, author_id=int(user_id),
            text=text, engine="teto", voice=preferences["ttv_voice_id"], language=language,
            rate="1.0", pitch="+0Hz", teto_pitch_semitones="+0.0", **preferences,
            ttv_score=score, ttv_performance_hash=performance_hash(text=text, score=score),
            ttv_arrangement=arrangement,
            **payload_efeitos_tts(settings.get('advanced_nightcore_level', 0),
                settings.get('advanced_slowed_level', 0), settings.get('advanced_reverb_level', 0)))
        self._snapshot_tts_item(item)
        effect_filter = self._tts_effect_filter(item)
        path, process = "", None
        try:
            path = await self._generate_tts_agent_worker_file(item)
            if not os.path.isfile(path) or not 0 < os.path.getsize(path) <= 8 * 1024 * 1024:
                raise TTVSingingError("A amostra retornou um arquivo de áudio inválido.")
            if arrangement is not None and os.path.splitext(path)[1].lower() == '.mp3' and not effect_filter:
                # The composition renderer already encoded the synchronized
                # stereo mix. Re-encoding delays delivery and loses quality.
                data = await asyncio.to_thread(Path(path).read_bytes)
                if not data or len(data) > 2_000_000:
                    raise TTVSingingError("A amostra composta excede o limite de áudio.")
                return data
            process = await asyncio.create_subprocess_exec(
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-i", path,
                *(["-af", effect_filter] if effect_filter else []),
                "-vn", "-ac", "2" if arrangement is not None else "1", "-ar", "44100", "-codec:a", "libmp3lame",
                "-b:a", "128k", "-f", "mp3", "pipe:1",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            data, _ = await asyncio.wait_for(process.communicate(), timeout=20)
            if process.returncode != 0 or not data or len(data) > 2_000_000:
                raise TTVSingingError("Não consegui converter a amostra de canto para MP3.")
            return data
        finally:
            if process is not None and process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
            if path:
                with contextlib.suppress(FileNotFoundError, OSError):
                    os.remove(path)

    def _observe_tts_route_decision(self, *, route: str, reason: str) -> None:
        state = self._tts_agent_route_state()
        state["last_route_decision"] = route if route in {"worker", "vps"} else ""
        state["last_route_reason"] = str(reason or "")[:120]

    def _observe_tts_effective_route(self, *, route: str, reason: str) -> None:
        if route not in {"worker", "vps"}:
            return
        state = self._tts_agent_route_state()
        state["last_effective_route"] = route
        state["last_effective_reason"] = str(reason or "")[:120]

    def _record_route_engine_result(
        self, engine: str, route: str, duration_ms: float,
        *, error: Exception | None = None, cached: bool = False,
    ) -> None:
        """Observação separada das métricas legadas, sem contabilizar cache como síntese."""
        if route not in {"worker", "vps"}:
            return
        name = str(engine or "other").strip().lower().removeprefix("tts_agent:") or "other"
        groups = self._get_metrics_store().setdefault("engines_by_route", {"worker": {}, "vps": {}})
        route_metrics = groups.setdefault(route, {}).setdefault(name, {
            "synth_count": 0, "synth_total_ms": 0.0, "synth_failures": 0,
            "consecutive_failures": 0, "cache_hits": 0,
            "last_error": "", "last_error_at": None,
        })
        if cached:
            route_metrics["cache_hits"] += 1
        elif error is not None:
            route_metrics["synth_failures"] += 1
            route_metrics["consecutive_failures"] += 1
            route_metrics["last_error"] = str(error).replace("\n", " ")[:160]
            route_metrics["last_error_at"] = time.time()
        else:
            route_metrics["synth_count"] += 1
            route_metrics["synth_total_ms"] += max(0.0, float(duration_ms))
            route_metrics["last_synth_ms"] = round(max(0.0, float(duration_ms)), 2)
            route_metrics["consecutive_failures"] = 0
            route_metrics["last_error"] = ""
            route_metrics["last_error_at"] = None

    def _record_tts_agent_route_sample(self, worker: bool) -> None:
        metrics = self._get_metrics_store()
        key = "tts_agent_route_worker_samples" if worker else "tts_agent_route_vps_samples"
        metrics[key] = int(metrics.get(key, 0) or 0) + 1

    def _mark_tts_agent_synth_failure(self, exc: Exception | str) -> None:
        if request_scoped_worker_rejection(exc):
            metrics = self._get_metrics_store()
            metrics["tts_agent_request_rejected"] = int(metrics.get("tts_agent_request_rejected", 0) or 0) + 1
            metrics["tts_agent_last_rejection_code"] = exc.worker_category
            logger.info("[tts_agent] requisição rejeitada sem suspender worker | code=%s status=%s type=%s",
                        exc.worker_category, exc.status, exc.worker_exception or type(exc).__name__)
            return
        state = self._tts_agent_route_state()
        state["failure_count"] = int(state.get("failure_count") or 0) + 1
        state["last_error"] = str(exc)[:220]
        state["reason"] = "synth_failed"
        metrics = self._get_metrics_store()
        metrics["tts_agent_synth_failed"] = int(metrics.get("tts_agent_synth_failed", 0) or 0) + 1
        metrics["tts_agent_last_failure_reason"] = str(exc)[:220]
        if int(state.get("failure_count") or 0) >= TTS_WORKER_AGENT_FAILURE_THRESHOLD:
            state["route"] = "vps"
            state["ok"] = False
            state["disabled_until_monotonic"] = time.monotonic() + TTS_WORKER_AGENT_FAILURE_COOLDOWN_SECONDS
            logger.warning(
                "[tts_agent] rota worker suspensa temporariamente; failures=%s cooldown=%.1fs erro=%s",
                state.get("failure_count"),
                TTS_WORKER_AGENT_FAILURE_COOLDOWN_SECONDS,
                exc,
            )

    def _record_tts_agent_synth_success(self, *, total_ms: float, data: dict[str, Any]) -> None:
        metrics = self._get_metrics_store()
        metrics["tts_agent_synth_ok"] = int(metrics.get("tts_agent_synth_ok", 0) or 0) + 1
        self._record_average_metric("tts_agent_synth_total_ms", "tts_agent_synth_samples", float(total_ms))
        requested_engine = str(data.get("requested_engine") or data.get("requested") or "").strip().lower()
        selected_engine = str(data.get("selected_engine") or data.get("engine") or "").strip().lower()
        audio_format = str(data.get("audio_format") or "").strip().lower()
        audio_bytes = int(data.get("audio_bytes_len") or 0)
        metrics["tts_agent_last_requested_engine"] = requested_engine
        metrics["tts_agent_last_selected_engine"] = selected_engine
        metrics["tts_agent_last_audio_format"] = audio_format
        metrics["tts_agent_last_audio_bytes"] = audio_bytes
        metrics["tts_agent_last_cache_hit"] = bool(data.get("cache_hit"))
        metrics["tts_agent_last_synth_ms"] = round(float(total_ms or 0.0), 2)
        state = self._tts_agent_route_state()
        state["failure_count"] = 0
        state["disabled_until_monotonic"] = 0.0
        metrics["tts_agent_last_failure_reason"] = ""
        self._tts_agent_set_route(
            route="worker",
            ok=True,
            reason="synth_ok",
            worker_id=str(data.get("worker_id") or state.get("worker_id") or ""),
            worker_version=str(data.get("worker_version") or state.get("worker_version") or ""),
            engine=str(selected_engine or state.get("engine") or ""),
            available_engines=[e for e in list(data.get("available_engines") or state.get("available_engines") or []) if str(e).strip().lower().replace("-", "_") not in {"gcloud", "google", "google_cloud", "googlecloud", "google_tts"}],
            avg_synth_ms=float(total_ms),
            last_requested_engine=requested_engine,
            last_selected_engine=selected_engine,
            last_audio_format=audio_format,
            last_audio_bytes=audio_bytes,
            last_cache_hit=bool(data.get("cache_hit")),
            last_synth_ms=float(total_ms),
            reset_failures=True,
        )

    def _tts_agent_note_transient_health_failure(self, *, reason: str, last_error: str) -> bool:
        """Keep a recently healthy worker route alive through a few probe glitches."""
        state = self._tts_agent_route_state()
        now = time.monotonic()
        state["failure_count"] = int(state.get("failure_count") or 0) + 1
        state["last_check_monotonic"] = now
        state["last_error"] = str(last_error or reason or "health_error")[:220]
        last_ok = float(state.get("last_ok_monotonic") or 0.0)
        recently_ok = bool(last_ok and (now - last_ok) <= TTS_WORKER_AGENT_STALE_SECONDS)
        if bool(state.get("ok")) and state.get("route") == "worker" and recently_ok and int(state.get("failure_count") or 0) < TTS_WORKER_AGENT_HEALTH_FAILURE_THRESHOLD:
            state["reason"] = str(f"{reason}_degraded")[:160]
            return True
        return False

    async def _fetch_tts_agent_light_health(self, *, base: str, headers: dict[str, str]) -> dict[str, Any]:
        timeout = aiohttp.ClientTimeout(total=TTS_WORKER_AGENT_HEALTH_TIMEOUT_SECONDS)
        session = await self._get_phone_worker_http_session()
        # Endpoint leve novo: não chama _system_status(), então não trava a rota TTS
        # por causa de music/boot/scripts/diagnósticos pesados do worker.
        try:
            async with session.get(f"{base}/tts-agent/health", headers=headers, timeout=timeout) as response:
                text = await response.text()
                if response.status == 404:
                    raise RuntimeError("light_health_404")
                if response.status < 200 or response.status >= 300:
                    raise RuntimeError(f"HTTP {response.status}: {text[:180]}")
                return json.loads(text or "{}")
        except RuntimeError as exc:
            if "light_health_404" not in str(exc):
                raise
        # Compatibilidade com worker antigo: ainda é mais leve que /health completo.
        data = await self._request_phone_worker_json(
            task="tts_agent_status",
            payload={},
            timeout_seconds=TTS_WORKER_AGENT_HEALTH_TIMEOUT_SECONDS,
            max_audio_mb=1,
            raise_on_worker_error=False,
        )
        return data

    async def _refresh_native_tts_existing_voice(self, *, base: str, headers: dict[str, str], worker_id: str, sequence: int) -> None:
        # A posse é confirmada no agente na hora de tocar. Este snapshot só
        # seleciona a tentativa e fica privado, sem publicar tokens de sessão.
        sessions = {}
        observed = time.monotonic()
        with contextlib.suppress(Exception):
            if worker_id:
                session = await self._get_phone_worker_http_session()
                timeout = aiohttp.ClientTimeout(total=min(2.0, TTS_WORKER_AGENT_HEALTH_TIMEOUT_SECONDS))
                async with session.get(f"{base}/music-agent/health", headers=headers, timeout=timeout) as response:
                    if response.status == 200:
                        data = json.loads(await response.text())
                        agent = data.get("voice_agent")
                        if data.get("ok") is True and data.get("worker_id") == worker_id and isinstance(agent, dict):
                            age = agent.get("observation_age_seconds")
                            version = agent.get("native_tts_existing_voice_protocol")
                            published = agent.get("native_tts_existing_sessions")
                            if (type(version) is int and version == 1 and type(age) in (int, float)
                                    and 0 <= age <= 5 and isinstance(published, list)):
                                observed -= age
                                for row in published[:32]:
                                    if not isinstance(row, dict):
                                        continue
                                    guild_id, channel_id, token = (row.get(key) for key in ("guild_id", "channel_id", "session"))
                                    if (isinstance(guild_id, str) and guild_id.isascii() and guild_id.isdecimal()
                                            and 1 <= len(guild_id) <= 20
                                            and isinstance(channel_id, str) and channel_id.isascii() and channel_id.isdecimal()
                                            and 1 <= len(channel_id) <= 20
                                            and isinstance(token, str) and re.fullmatch(r"[a-f0-9]{32}", token)):
                                        sessions[(int(guild_id), int(channel_id))] = token
        if sequence == self._tts_agent_probe_sequence:
            self._tts_native_existing_voice = (observed, worker_id, sessions)

    async def _probe_tts_agent_health_once(self) -> None:
        probe_sequence = int(getattr(self, "_tts_agent_probe_sequence", 0)) + 1
        self._tts_agent_probe_sequence = probe_sequence
        metrics = self._get_metrics_store()
        if not self._tts_agent_base_configured():
            self._tts_agent_set_route(route="vps", ok=False, reason="disabled_or_unconfigured")
            return
        base = self._phone_worker_tts_base_url()
        if not base:
            self._tts_agent_set_route(route="vps", ok=False, reason="worker_base_unavailable")
            return
        headers = {"Authorization": f"Bearer {PHONE_WORKER_TOKEN}", "Accept": "application/json"}
        started = time.monotonic()
        identity_mismatch = False
        try:
            data = await self._fetch_tts_agent_light_health(base=base, headers=headers)
            if probe_sequence != self._tts_agent_probe_sequence:
                return
            if PHONE_WORKER_TRANSPORT == "ssh":
                if not PHONE_WORKER_ID or str(data.get("worker_id") or "") != PHONE_WORKER_ID:
                    identity_mismatch = True
                    raise RuntimeError("identidade do worker SSH não confirmada")
                connection = data.get("connection")
                connection = dict(connection) if isinstance(connection, dict) else {}
                try:
                    generation = max(0, int(connection.get("generation") or 0))
                except (TypeError, ValueError):
                    generation = 0
                previous = int(getattr(self, "_tts_phone_verified_generation", 0))
                # A current authenticated probe may observe a lower counter
                # after the phone's transport state is recreated. The probe
                # sequence above already rejects late HTTP responses.
            agent = data.get("tts_agent") if isinstance(data, dict) else None
            if not isinstance(agent, dict) and isinstance(data, dict):
                # /task tts_agent_status devolve o snapshot direto.
                agent = data
            voice_agent = data.get("voice_agent") if isinstance(data, dict) else None
            if not isinstance(agent, dict):
                agent = {}
            if not isinstance(voice_agent, dict):
                voice_agent = {}
            if voice_agent:
                self._update_worker_voice_agent_snapshot(voice_agent)
            teto_state = agent.get("teto") if isinstance(agent.get("teto"), dict) else {}
            route = self._tts_agent_route_state()
            route["teto_backend"] = str(teto_state.get("backend") or "")
            route["teto_reading_mode"] = str(teto_state.get("reading_mode") or "")
            route["teto_fingerprint"] = str(teto_state.get("fingerprint") or "")
            route["ttv_personal_settings"] = bool(teto_state.get("ttv_personal_settings"))
            route["ttv_performance_protocol"] = int(teto_state.get("ttv_performance_protocol") or agent.get("ttv_performance_protocol") or 0)
            route["ttv_background_protocol"] = int(agent.get("ttv_background_protocol") or 0)
            route["ttv_pcm_stream_protocol"] = int(agent.get("ttv_pcm_stream_protocol") or 0)
            route["ttv_languages"] = [code for code in (teto_state.get("ttv_languages") or [])
                                      if code in {"pt-BR", "en-US"}]
            route["ttv_language_fingerprints"] = {
                code: value for code, value in (teto_state.get("ttv_language_fingerprints") or {}).items()
                if code in {"pt-BR", "en-US"} and isinstance(value, str)
            } if isinstance(teto_state.get("ttv_language_fingerprints"), dict) else {}
            route["ttv_voices"] = [entry for entry in (teto_state.get("ttv_voices") or [])
                                   if isinstance(entry, dict)][:25]
            ok = bool(data.get("ok", True) and agent.get("ok") and agent.get("available") and agent.get("synth_ready"))
            if ok:
                metrics["tts_agent_health_ok"] = int(metrics.get("tts_agent_health_ok", 0) or 0) + 1
                self._tts_agent_set_route(
                    route="worker",
                    ok=True,
                    reason=str(agent.get("state") or "health_ok"),
                    worker_id=str(data.get("worker_id") or agent.get("worker_id") or ""),
                    worker_version=str(data.get("version") or data.get("worker_version") or agent.get("worker_version") or ""),
                    engine=str(agent.get("preferred_engine") or agent.get("engine") or ""),
                    available_engines=[e for e in list(agent.get("available_engines") or []) if str(e).strip().lower().replace("-", "_") not in {"gcloud", "google", "google_cloud", "googlecloud", "google_tts"}],
                    queue_active=int(agent.get("active") or 0),
                    queue_limit=int(agent.get("concurrency_limit") or 0),
                    avg_synth_ms=float(agent.get("avg_synth_ms") or 0.0),
                    reset_failures=True,
                )
                route = self._tts_agent_route_state()
                route['stream_protocol'] = int(agent.get('stream_protocol') or 0)
                route['cache_binary_protocol'] = int(agent.get('cache_binary_protocol') or 0)
                if PHONE_WORKER_TRANSPORT == "ssh":
                    if generation and previous and generation != previous:
                        self._retire_phone_worker_http_generation()
                    if generation:
                        self._tts_phone_verified_generation = generation
                    route['connection'] = connection
                    # A successful HTTP response proves transport recovery; it
                    # must not reset the separate Microsoft 429 rate policy.
                    if 'edge' in route.get('available_engines', ()) and route['stream_protocol'] >= 2:
                        self._tts_edge_phone_unavailable_until = 0.0
                if TTS_NATIVE_EXISTING_VOICE_ENABLED:
                    await self._refresh_native_tts_existing_voice(base=base, headers=headers,
                        worker_id=str(data.get("worker_id") or agent.get("worker_id") or ""), sequence=probe_sequence)
            else:
                metrics["tts_agent_health_fail"] = int(metrics.get("tts_agent_health_fail", 0) or 0) + 1
                reason = str(agent.get("reason") or agent.get("state") or "tts_agent_not_ready")
                self._tts_agent_set_route(route="vps", ok=False, reason=reason, last_error=reason)
        except Exception as exc:
            if probe_sequence != self._tts_agent_probe_sequence:
                return
            metrics["tts_agent_health_fail"] = int(metrics.get("tts_agent_health_fail", 0) or 0) + 1
            error = f"{type(exc).__name__}: {exc}"
            kept = False if identity_mismatch else self._tts_agent_note_transient_health_failure(reason="health_error", last_error=error)
            if not kept:
                self._tts_agent_set_route(route="vps", ok=False,
                    reason="worker_identity_mismatch" if identity_mismatch else "health_error", last_error=error)
            if TTS_DEBUG_LOGS:
                self._log_debug(f"[tts_agent] health leve falhou após {(time.monotonic()-started)*1000.0:.1f}ms: {exc}; kept_worker={kept}")

    async def _tts_agent_health_loop(self) -> None:
        try:
            while True:
                await self._probe_tts_agent_health_once()
                await asyncio.sleep(5.0 if PHONE_WORKER_TRANSPORT == "ssh" else TTS_WORKER_AGENT_HEALTH_INTERVAL_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[tts_agent] health loop encerrou inesperadamente")

    def _ensure_tts_agent_health_task(self) -> None:
        if not self._tts_agent_base_configured():
            self._tts_agent_set_route(route="vps", ok=False, reason="disabled_or_unconfigured")
            return
        task = getattr(self, "_tts_agent_health_task", None)
        if task is None or task.done():
            self._tts_agent_health_task = asyncio.create_task(self._tts_agent_health_loop())

    def _cancel_tts_agent_health_task(self) -> None:
        task = getattr(self, "_tts_agent_health_task", None)
        if task is not None and not task.done():
            task.cancel()

    @staticmethod
    def _tts_chunk_size(text: str, engine: str) -> int:
        if engine == "edge":
            return len(html.escape(str(text or ""), quote=False).encode("utf-8"))
        return len(str(text or ""))

    def _split_tts_text_chunks(self, text: str, *, engine: str = "") -> list[str]:
        normalized = " ".join(str(text or "").split())
        if not normalized:
            return []
        if not TTS_LONG_TEXT_CHUNK_ENABLED:
            return [normalized]
        edge = str(engine or "").strip().lower() == "edge"
        return split_text(normalized, escaped_utf8=edge,
                          limit=TTS_EDGE_LONG_TEXT_CHUNK_MAX_BYTES if edge else TTS_LONG_TEXT_CHUNK_MAX_CHARS,
                          max_parts=TTS_LONG_TEXT_CHUNK_MAX_PARTS)

    def _expand_tts_queue_item(self, item: QueueItem) -> list[QueueItem]:
        if _ttv_performance_payload(item):
            return [item]
        chunks = self._split_tts_text_chunks(item.text, engine=item.engine)
        if len(chunks) <= 1:
            return [item]
        expanded = []
        for index, chunk in enumerate(chunks, 1):
            clone = replace(item, text=chunk, _normalized_cache_text=None,
                            _cache_key_value=None, _dedup_signature=None)
            clone._chunk_index = index
            clone._chunk_total = len(chunks)
            expanded.append(clone)
        return expanded

    def _get_global_cache_order(self) -> OrderedDict[str, float]:
        cache_order = getattr(self, "_tts_cache_order", None)
        if cache_order is None:
            cache_order = OrderedDict()
            setattr(self, "_tts_cache_order", cache_order)
        return cache_order

    def _get_global_cache_paths(self) -> dict[str, str]:
        cache_paths = getattr(self, "_tts_cache_paths", None)
        if cache_paths is None:
            cache_paths = {}
            setattr(self, "_tts_cache_paths", cache_paths)
        return cache_paths

    def _get_worker_cache_store_tasks(self) -> set[asyncio.Task]:
        tasks = getattr(self, "_tts_worker_cache_store_tasks", None)
        if tasks is None:
            tasks = set()
            setattr(self, "_tts_worker_cache_store_tasks", tasks)
        return tasks

    def _get_worker_cache_store_semaphore(self) -> asyncio.Semaphore:
        semaphore = getattr(self, "_tts_worker_cache_store_semaphore", None)
        if semaphore is None:
            semaphore = asyncio.Semaphore(TTS_TURBO_WORKER_CACHE_STORE_CONCURRENCY)
            setattr(self, "_tts_worker_cache_store_semaphore", semaphore)
        return semaphore

    def _get_long_text_repeat_counts(self) -> dict[str, int]:
        counts = getattr(self, "_tts_long_text_repeat_counts", None)
        if counts is None:
            counts = {}
            setattr(self, "_tts_long_text_repeat_counts", counts)
        return counts

    def _remember_long_text_repeat(self, key: str) -> int:
        counts = self._get_long_text_repeat_counts()
        seen_count = int(counts.get(key, 0) or 0) + 1
        counts[key] = seen_count

        max_entries = max(TTS_AUDIO_CACHE_SIZE * 8, 256)
        if len(counts) > max_entries:
            overflow = len(counts) - max_entries
            for stale_key in list(counts.keys())[:overflow]:
                counts.pop(stale_key, None)

        return seen_count

    def _get_inflight_cache_tasks(self) -> dict[str, asyncio.Task]:
        tasks = getattr(self, "_tts_inflight_cache_tasks", None)
        if tasks is None:
            tasks = {}
            setattr(self, "_tts_inflight_cache_tasks", tasks)
        return tasks
    def _get_cache_frequency_map(self) -> dict[str, int]:
        frequencies = getattr(self, "_tts_cache_frequency", None)
        if frequencies is None:
            frequencies = {}
            setattr(self, "_tts_cache_frequency", frequencies)
        return frequencies

    def _get_metrics_store(self) -> dict[str, object]:
        metrics = getattr(self, "_tts_metrics", None)
        if metrics is None:
            metrics = {
                "queue_enqueued": 0,
                "queue_deduplicated": 0,
                "queue_dropped": 0,
                "cache_hits": 0,
                "cache_misses": 0,
                "cache_stores": 0,
                "edge_stream_started": 0,
                "edge_stream_completed": 0,
                "edge_stream_failures": 0,
                "edge_stream_fallbacks": 0,
                "edge_stream_first_audio_total_ms": 0.0,
                "edge_stream_first_audio_samples": 0,
                "edge_stream_audio_bytes": 0,
                "edge_slot_wait_total_ms": 0.0,
                "edge_slot_wait_samples": 0,
                "edge_network_first_audio_total_ms": 0.0,
                "edge_network_first_audio_samples": 0,
                "edge_local_handoff_total_ms": 0.0,
                "edge_local_handoff_samples": 0,
                "edge_prebuffer_fill_total_ms": 0.0,
                "edge_prebuffer_fill_samples": 0,
                "edge_first_chunk_bytes_total": 0,
                "edge_first_chunk_bytes_samples": 0,
                "edge_stream_starvations": 0,
                "edge_source_read_stalls": 0,
                "edge_prebuffer_raised": 0,
                "edge_prebuffer_lowered": 0,
                "edge_circuit_bypasses": 0,
                "gtts_stream_started": 0,
                "gtts_stream_completed": 0,
                "gtts_stream_failures": 0,
                "gtts_stream_fallbacks": 0,
                "gtts_stream_first_audio_total_ms": 0.0,
                "gtts_stream_first_audio_samples": 0,
                "gtts_stream_audio_bytes": 0,
                "queue_wait_total_ms": 0.0,
                "queue_wait_samples": 0,
                "dispatch_total_ms": 0.0,
                "dispatch_samples": 0,
                "source_setup_total_ms": 0.0,
                "source_setup_samples": 0,
                "play_call_total_ms": 0.0,
                "play_call_samples": 0,
                "first_frame_unobserved": 0,
                "playback_total_ms": 0.0,
                "playback_samples": 0,
                "total_to_playback_total_ms": 0.0,
                "total_to_playback_samples": 0,
                "queue_depth_total": 0,
                "queue_depth_samples": 0,
                "queue_depth_max": 0,
                "prefetch_started": 0,
                "prefetch_promoted": 0,
                "prefetch_waiter_promoted": 0,
                "worker_cache_lookup_hits": 0,
                "worker_cache_lookup_misses": 0,
                "worker_cache_lookup_skipped": 0,
                "worker_cache_lookup_errors": 0,
                "worker_cache_store_ok": 0,
                "worker_cache_store_failed": 0,
                "worker_cache_hit_total_ms": 0.0,
                "worker_cache_hit_samples": 0,
                "tts_agent_health_ok": 0,
                "tts_agent_health_fail": 0,
                "tts_agent_synth_attempts": 0,
                "tts_agent_synth_ok": 0,
                "tts_agent_synth_failed": 0,
                "tts_agent_busy_retries": 0,
                "tts_agent_last_failure_reason": "",
                "tts_agent_synth_total_ms": 0.0,
                "tts_agent_synth_samples": 0,
                "tts_agent_route_worker_samples": 0,
                "tts_agent_route_vps_samples": 0,
                "worker_voice_agent": {},
                "worker_voice_session_reports_ok": 0,
                "worker_voice_session_reports_failed": 0,
                "worker_voice_session_skipped": 0,
                "worker_voice_session_handoff_ok": 0,
                "worker_voice_session_handoff_failed": 0,
                "worker_voice_session_handoff_skipped": 0,
                "worker_voice_session_connection_probe_ok": 0,
                "worker_voice_session_connection_probe_failed": 0,
                "worker_voice_session_connection_probe_skipped": 0,
                "worker_voice_session_transfer_prepare_ok": 0,
                "worker_voice_session_transfer_prepare_failed": 0,
                "worker_voice_session_transfer_prepare_skipped": 0,
                "worker_voice_session_clears_ok": 0,
                "worker_voice_session_clears_failed": 0,
                "message_gate_seen": 0,
                "message_gate_matched": 0,
                "message_gate_ignored": 0,
                "last_message_gate_reason": "",
                "last_message_gate_guild_id": 0,
                "last_message_gate_channel_id": 0,
                "last_message_gate_author_id": 0,
                "last_message_gate_seen_at": None,
                "boot_warmups": 0,
                "last_warmup_started_at": None,
                "last_warmup_completed_at": None,
                "last_warmup_duration_ms": None,
                "engines": {},
            }
            setattr(self, "_tts_metrics", metrics)
        return metrics

    def _get_engine_metrics(self, engine: str) -> dict[str, object]:
        engine = (engine or "gtts").strip().lower()
        metrics = self._get_metrics_store()
        engines = metrics.setdefault("engines", {})
        if engine not in engines:
            engines[engine] = {
                "synth_count": 0,
                "synth_failures": 0,
                "slow_alerts": 0,
                "cache_hits": 0,
                "cache_misses": 0,
                "synth_total_ms": 0.0,
                "last_synth_ms": None,
                "last_error": None,
                "last_error_at": None,
                "consecutive_failures": 0,
            }
        return engines[engine]

    def _record_average_metric(self, total_key: str, samples_key: str, value_ms: float) -> None:
        metrics = self._get_metrics_store()
        metrics[total_key] = float(metrics.get(total_key, 0.0) or 0.0) + float(value_ms)
        metrics[samples_key] = int(metrics.get(samples_key, 0) or 0) + 1

    def _record_latency_sample(self, name: str, value_ms: float | None) -> None:
        if value_ms is None:
            return
        try:
            value = max(0.0, float(value_ms))
        except (TypeError, ValueError):
            return
        samples = getattr(self, "_tts_latency_samples", None)
        if not isinstance(samples, dict):
            samples = {}
            setattr(self, "_tts_latency_samples", samples)
        if name not in samples and len(samples) >= 128:
            name = "other"
        bucket = samples.get(name)
        if not isinstance(bucket, deque):
            bucket = deque(maxlen=TTS_LATENCY_SAMPLE_WINDOW)
            samples[name] = bucket
        bucket.append(value)
        self._tts_latency_version = getattr(self, "_tts_latency_version", 0) + 1

    def _record_worker_first_frame_timing(self, result: Any, *, engine: str) -> None:
        """Record a duration measured by the remote player, on its own clock."""
        if not isinstance(result, dict) or result.get("ok") is False:
            return
        sample = result
        if "first_frame_observed" not in sample:
            sample = result.get("worker_result")
        if not isinstance(sample, dict) or sample.get("ok") is False or sample.get("first_frame_observed") is not True:
            return
        raw = sample.get("first_frame_ms")
        if isinstance(raw, bool):
            return
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return
        if not math.isfinite(value) or value < 0:
            return
        self._record_latency_sample("worker_command_to_first_frame", value)
        actual_engine = str(sample.get("engine") or engine).strip().lower().removesuffix("-cache").replace("-", "_")
        actual_engine = {"edge_tts": "edge", "google": "gtts"}.get(actual_engine, actual_engine)
        if actual_engine in {"edge", "gtts", "teto", "android_native", "piper"}:
            self._record_latency_sample(f"worker_command_to_first_frame_{actual_engine}", value)
        if sample.get("native_stream") is True:
            self._record_latency_sample("worker_command_to_first_frame_rust_stream", value)
        phases = sample.get("startup_timing_ms")
        if isinstance(phases, dict):
            for key in (
                "first_mp3_body", "first_pcm_ready", "first_pcm_signal", "first_voice_packet",
                "worker_reported_first_audio", "worker_provider_admission", "worker_first_provider_audio",
            ):
                duration = phases.get(key)
                if type(duration) in (float, int) and 0 <= duration <= 120_000:
                    self._record_latency_sample(f"worker_startup_{key}", duration)

    @staticmethod
    def _latency_percentile(values: list[float], percentile: float) -> float:
        if not values:
            return 0.0
        ordered = sorted(float(value) for value in values)
        if len(ordered) == 1:
            return ordered[0]
        position = (len(ordered) - 1) * max(0.0, min(1.0, percentile))
        lower = int(position)
        upper = min(len(ordered) - 1, lower + 1)
        fraction = position - lower
        return ordered[lower] + ((ordered[upper] - ordered[lower]) * fraction)

    def _latency_percentiles_snapshot(self) -> dict[str, dict[str, float | int]]:
        version = getattr(self, '_tts_latency_version', 0)
        cached = getattr(self, '_tts_latency_snapshot_cache', None)
        if cached is not None and cached[0] == version:
            return {name: dict(values) for name, values in cached[1].items()}
        samples = getattr(self, '_tts_latency_samples', None)
        if not isinstance(samples, dict):
            return {}
        result = {}
        for name, bucket in list(samples.items()):
            ordered = sorted(tuple(bucket))
            if not ordered:
                continue
            def percentile(fraction):
                position = (len(ordered) - 1) * fraction
                lower = int(position)
                upper = min(len(ordered) - 1, lower + 1)
                return round(ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower), 2)
            result[str(name)] = {'samples': len(ordered), 'p50': percentile(.5),
                                 'p95': percentile(.95), 'p99': percentile(.99)}
        self._tts_latency_snapshot_cache = (version, result)
        return {name: dict(values) for name, values in result.items()}

    def _queue_signature(self, item: QueueItem) -> str:
        cached = getattr(item, "_dedup_signature", None)
        if cached is not None:
            return cached
        cached = f"{int(item.channel_id)}|{self._cache_key(item)}"
        item._dedup_signature = cached
        return cached

    def _increment_pending_signature(self, state: GuildTTSState, item: QueueItem) -> None:
        if getattr(state.queue, "native_policy", False):
            return
        signature = self._queue_signature(item)
        state.pending_signatures[signature] = int(state.pending_signatures.get(signature, 0) or 0) + 1

    def _decrement_pending_signature(self, state: GuildTTSState, item: QueueItem) -> None:
        if getattr(state.queue, "native_policy", False):
            return
        signature = self._queue_signature(item)
        count = int(state.pending_signatures.get(signature, 0) or 0)
        if count <= 1:
            state.pending_signatures.pop(signature, None)
        else:
            state.pending_signatures[signature] = count - 1

    def _record_queue_enqueue(self, *, dropped: int = 0, deduplicated: bool = False, queue_depth: int | None = None) -> None:
        metrics = self._get_metrics_store()
        if deduplicated:
            metrics["queue_deduplicated"] = int(metrics.get("queue_deduplicated", 0) or 0) + 1
            return
        metrics["queue_enqueued"] = int(metrics.get("queue_enqueued", 0) or 0) + 1
        if dropped:
            metrics["queue_dropped"] = int(metrics.get("queue_dropped", 0) or 0) + int(dropped)
        if queue_depth is not None:
            queue_depth = max(0, int(queue_depth))
            metrics["queue_depth_total"] = int(metrics.get("queue_depth_total", 0) or 0) + queue_depth
            metrics["queue_depth_samples"] = int(metrics.get("queue_depth_samples", 0) or 0) + 1
            metrics["queue_depth_max"] = max(int(metrics.get("queue_depth_max", 0) or 0), queue_depth)

    def _record_prefetch_started(self) -> None:
        metrics = self._get_metrics_store()
        metrics["prefetch_started"] = int(metrics.get("prefetch_started", 0) or 0) + 1

    def _record_cache_hit(self, engine: str) -> None:
        metrics = self._get_metrics_store()
        metrics["cache_hits"] = int(metrics.get("cache_hits", 0) or 0) + 1
        engine_metrics = self._get_engine_metrics(engine)
        engine_metrics["cache_hits"] = int(engine_metrics.get("cache_hits", 0) or 0) + 1

    def _record_cache_miss(self, engine: str) -> None:
        metrics = self._get_metrics_store()
        metrics["cache_misses"] = int(metrics.get("cache_misses", 0) or 0) + 1
        engine_metrics = self._get_engine_metrics(engine)
        engine_metrics["cache_misses"] = int(engine_metrics.get("cache_misses", 0) or 0) + 1

    def _record_cache_store(self) -> None:
        metrics = self._get_metrics_store()
        metrics["cache_stores"] = int(metrics.get("cache_stores", 0) or 0) + 1

    def _record_worker_cache_lookup(self, status: str, *, total_ms: float | None = None) -> None:
        metrics = self._get_metrics_store()
        key_map = {
            "hit": "worker_cache_lookup_hits",
            "miss": "worker_cache_lookup_misses",
            "skip": "worker_cache_lookup_skipped",
            "error": "worker_cache_lookup_errors",
        }
        metric_key = key_map.get(str(status or "").strip().lower())
        if metric_key:
            metrics[metric_key] = int(metrics.get(metric_key, 0) or 0) + 1
        if status == "hit" and total_ms is not None:
            self._record_average_metric("worker_cache_hit_total_ms", "worker_cache_hit_samples", float(total_ms))

    def _record_worker_cache_store(self, ok: bool) -> None:
        metrics = self._get_metrics_store()
        key = "worker_cache_store_ok" if ok else "worker_cache_store_failed"
        metrics[key] = int(metrics.get(key, 0) or 0) + 1

    def _get_worker_cache_index(self) -> OrderedDict[str, dict[str, Any]]:
        index = getattr(self, "_tts_worker_cache_index", None)
        if index is None:
            index = OrderedDict()
            setattr(self, "_tts_worker_cache_index", index)
        return index

    def _prune_worker_cache_index(self) -> None:
        index = self._get_worker_cache_index()
        now = time.monotonic()
        for key in list(index.keys()):
            entry = index.get(key) or {}
            expires_at = float(entry.get("expires_at", 0.0) or 0.0)
            if expires_at and expires_at <= now:
                index.pop(key, None)
        while len(index) > TTS_TURBO_WORKER_CACHE_INDEX_MAX_ENTRIES:
            index.popitem(last=False)

    def _mark_worker_cache_index(self, key: str, status: str, *, ttl: float | None = None, meta: dict[str, Any] | None = None) -> None:
        clean_key = str(key or "").strip()
        if not clean_key:
            return
        status = str(status or "").strip().lower() or "unknown"
        if ttl is None:
            if status == "miss":
                ttl = TTS_TURBO_WORKER_CACHE_MISS_COOLDOWN_SECONDS
            elif status == "error":
                ttl = TTS_TURBO_WORKER_CACHE_ERROR_COOLDOWN_SECONDS
            else:
                ttl = max(float(TTS_AUDIO_CACHE_TTL_SECONDS), 3600.0)
        index = self._get_worker_cache_index()
        index[clean_key] = {
            "status": status,
            "updated_at": time.monotonic(),
            "expires_at": time.monotonic() + max(1.0, float(ttl)),
            **(meta or {}),
        }
        index.move_to_end(clean_key)
        self._prune_worker_cache_index()

    def _worker_cache_recent_negative_status(self, key: str) -> str:
        clean_key = str(key or "").strip()
        if not clean_key:
            return ""
        self._prune_worker_cache_index()
        entry = self._get_worker_cache_index().get(clean_key) or {}
        status = str(entry.get("status") or "").strip().lower()
        if status in {"miss", "error"}:
            return status
        return ""

    def _get_engine_alert_state(self) -> dict[str, float]:
        state = getattr(self, "_tts_engine_alert_last_sent", None)
        if state is None:
            state = {}
            setattr(self, "_tts_engine_alert_last_sent", state)
        return state

    def _schedule_alert_script(self, alert_type: str, title: str, body: str) -> None:
        script_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "alert.sh")
        if not os.path.exists(script_path):
            return

        async def _runner() -> None:
            try:
                process = await asyncio.create_subprocess_exec(
                    "bash",
                    script_path,
                    alert_type,
                    title,
                    body,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await process.communicate()
            except Exception:
                logger.exception("[tts_voice] Falha ao enviar alerta de engine via webhook")

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.create_task(_runner())

    def _maybe_send_engine_alert(self, alert_key: str, alert_type: str, title: str, body: str) -> None:
        state = self._get_engine_alert_state()
        now = time.monotonic()
        last_sent = float(state.get(alert_key, 0.0) or 0.0)
        if (now - last_sent) < TTS_ENGINE_ALERT_COOLDOWN_SECONDS:
            return
        state[alert_key] = now
        self._schedule_alert_script(alert_type, title, body)

    def _record_engine_success(self, engine: str, duration_ms: float, *, route: str = "local") -> None:
        engine_metrics = self._get_engine_metrics(engine)
        engine_metrics["synth_count"] = int(engine_metrics.get("synth_count", 0) or 0) + 1
        engine_metrics["synth_total_ms"] = float(engine_metrics.get("synth_total_ms", 0.0) or 0.0) + float(duration_ms)
        engine_metrics["last_synth_ms"] = round(float(duration_ms), 2)
        if route != "worker":
            engine_metrics["consecutive_failures"] = 0
        if engine == "edge" and route != "worker" and not self._edge_sources_enabled():
            self._edge_rate_limit_policy().success()

        if duration_ms >= TTS_ENGINE_SLOW_WARN_SECONDS * 1000.0:
            engine_metrics["slow_alerts"] = int(engine_metrics.get("slow_alerts", 0) or 0) + 1
            title = f"Engine TTS lenta: {engine}"
            body = (
                f"Engine: {engine}\n"
                f"Duração da síntese: {round(duration_ms, 2)} ms\n"
                f"Limite de alerta: {round(TTS_ENGINE_SLOW_WARN_SECONDS * 1000.0, 2)} ms"
            )
            self._maybe_send_engine_alert(f"slow:{engine}", "warn", title, body)

    async def _record_persistent_synt_success(
        self,
        guild_id: int | None,
        engine: str,
        amount: int = 1,
    ) -> None:
        try:
            gid = int(guild_id or 0)
        except Exception:
            gid = 0
        if gid <= 0:
            return

        db = getattr(getattr(self, "bot", None), "settings_db", None)
        increment = getattr(db, "increment_tts_synt_count", None)
        if not callable(increment):
            return

        try:
            result = increment(gid, engine, max(1, int(amount or 1)))
            if inspect.isawaitable(result):
                await result
        except Exception:
            logger.exception("[tts_voice] Falha ao persistir synt TTS | guild=%s engine=%s", gid, engine)

    def _get_tts_background_tasks(self) -> set[asyncio.Task]:
        tasks = getattr(self, "_tts_background_tasks", None)
        if not isinstance(tasks, set):
            tasks = set()
            setattr(self, "_tts_background_tasks", tasks)
        return tasks

    def _schedule_tts_background(self, coroutine) -> asyncio.Task | None:
        try:
            task = asyncio.create_task(coroutine)
        except RuntimeError:
            close = getattr(coroutine, "close", None)
            if callable(close):
                close()
            return None
        tasks = self._get_tts_background_tasks()
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return task

    async def _flush_persistent_synt_successes(self) -> None:
        await asyncio.sleep(TTS_PERSISTENT_STATS_FLUSH_SECONDS)
        while True:
            pending = getattr(self, "_tts_persistent_synt_pending", None)
            if not isinstance(pending, dict) or not pending:
                return
            batch = dict(pending)
            pending.clear()
            for (guild_id, engine), amount in batch.items():
                await self._record_persistent_synt_success(guild_id, engine, amount)
            if not pending:
                return
            await asyncio.sleep(TTS_PERSISTENT_STATS_FLUSH_SECONDS)

    def _schedule_persistent_synt_success(self, guild_id: int | None, engine: str) -> None:
        try:
            gid = int(guild_id or 0)
        except Exception:
            gid = 0
        if gid <= 0:
            return
        key = (gid, str(engine or "gtts").strip().lower() or "gtts")
        pending = getattr(self, "_tts_persistent_synt_pending", None)
        if not isinstance(pending, dict):
            pending = {}
            setattr(self, "_tts_persistent_synt_pending", pending)
        pending[key] = int(pending.get(key, 0) or 0) + 1

        task = getattr(self, "_tts_persistent_synt_flush_task", None)
        if task is not None and not task.done():
            return
        task = self._schedule_tts_background(self._flush_persistent_synt_successes())
        setattr(self, "_tts_persistent_synt_flush_task", task)

    def _schedule_cache_maintenance(
        self,
        state: GuildTTSState,
        *,
        protected_paths: Optional[set[str]] = None,
    ) -> None:
        protected = getattr(self, "_tts_cache_maintenance_protected", None)
        if not isinstance(protected, set):
            protected = set()
            setattr(self, "_tts_cache_maintenance_protected", protected)
        protected.update(os.path.abspath(path) for path in (protected_paths or set()) if path)

        task = getattr(self, "_tts_cache_maintenance_task", None)
        if task is not None and not task.done():
            return

        async def _runner() -> None:
            try:
                await asyncio.sleep(TTS_CACHE_MAINTENANCE_DELAY_SECONDS)
                grace_deadline = time.monotonic() + 3.0
                while True:
                    active_playbacks = int(getattr(self, "_tts_active_playbacks", 0) or 0)
                    active_streams = len(self._get_edge_stream_handles())
                    queued_items = sum(guild_state.queue.qsize() for guild_state in self.guild_states.values())
                    if (active_playbacks <= 0 and active_streams <= 0 and queued_items <= 0) or time.monotonic() >= grace_deadline:
                        break
                    await asyncio.sleep(TTS_CACHE_MAINTENANCE_DELAY_SECONDS)
                paths = set(getattr(self, "_tts_cache_maintenance_protected", set()) or set())
                paths.update(self._audio_leases().protected_paths)
                getattr(self, "_tts_cache_maintenance_protected", set()).clear()
                # O índice é pequeno e permanece no event loop; a varredura dos
                # diretórios e as remoções, que podem bloquear em disco lento,
                # são executadas em lotes fora dele.
                try:
                    self._purge_cache(state, protected_paths=paths, prune_tmp=False)
                except TypeError as exc:
                    # Preserva subclasses/mocks antigos que sobrescrevem o
                    # helper sem o novo argumento. A implementação normal
                    # nunca percorre o disco neste fallback.
                    if "prune_tmp" not in str(exc):
                        raise
                    self._purge_cache(state, protected_paths=paths)
                await self._prune_tmp_audio_dir_async(protected_paths=paths)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("[tts_voice] manutenção adiada do cache falhou")

        task = asyncio.create_task(_runner())
        setattr(self, "_tts_cache_maintenance_task", task)

    def _shutdown_tts_runtime(self) -> None:
        self._tts_shutting_down = True
        cancel_cd = getattr(self, '_cancel_cd_pcm_streams', None)
        if callable(cancel_cd):
            cancel_cd()
        prepared_cache = getattr(self, "_tts_prepared_opus", None)
        if prepared_cache is not None:
            prepared_cache.close()
        for state in list(self.guild_states.values()):
            state.generation += 1
            state.accepting = False
            for task in (state.worker_task, state.prefetch_task):
                cancel_task_once(task)
        for task in list(getattr(self, "_tts_message_tasks", {}).values()):
            if not task.done():
                task.cancel()
        for task in list(self._get_inflight_cache_tasks().values()):
            if not task.done():
                task.cancel()
        self._cancel_edge_streams()
        self._shutdown_shared_synthesis()
        maintenance = getattr(self, "_tts_cache_maintenance_task", None)
        if maintenance is not None and not maintenance.done():
            maintenance.cancel()
        for task in list(self._get_tts_background_tasks()):
            if not task.done():
                task.cancel()
        pending_stats = getattr(self, "_tts_persistent_synt_pending", None)
        if isinstance(pending_stats, dict):
            pending_stats.clear()
        executor = getattr(self, "_tts_gtts_executor", None)
        if executor is not None:
            setattr(self, "_tts_gtts_executor", None)
            executor.shutdown(wait=False, cancel_futures=True)

    def _record_engine_failure(self, engine: str, error: Exception, duration_ms: float | None = None, *, item: QueueItem | None = None, route: str = "local") -> None:
        if engine == "edge" and isinstance(error, EdgeSourceUnavailable):
            return
        if engine == "edge" and route != "worker":
            policy = self._edge_rate_limit_policy() if not self._edge_sources_enabled() else None
            if getattr(error, "status", None) == 429:
                metrics = self._get_metrics_store()
                metrics["edge_rate_limit_429"] = int(metrics.get("edge_rate_limit_429", 0) or 0) + 1
                if policy is not None:
                    duration, escalated = policy.failed_429()
                    if escalated:
                        logger.warning("[tts_edge] HTTP 429; cooldown global=%ss nivel=%s", duration, policy.level)
            elif policy is not None:
                policy.failed_other()
            if self._edge_sources_enabled() and item is not None:
                self._edge_source_failed(item, error, duration_ms or 0.0)
        engine_metrics = self._get_engine_metrics(engine)
        engine_metrics["synth_failures"] = int(engine_metrics.get("synth_failures", 0) or 0) + 1
        engine_metrics["consecutive_failures"] = int(engine_metrics.get("consecutive_failures", 0) or 0) + 1
        engine_metrics["last_error"] = _tts_safe_exception_detail(error)
        engine_metrics["last_error_at"] = time.time()
        if duration_ms is not None:
            engine_metrics["last_synth_ms"] = round(float(duration_ms), 2)

        if int(engine_metrics.get("consecutive_failures", 0) or 0) >= TTS_ENGINE_FAILURE_ALERT_THRESHOLD:
            title = f"Falhas repetidas na engine TTS: {engine}"
            body = (
                f"Engine: {engine}\n"
                f"Falhas consecutivas: {engine_metrics['consecutive_failures']}\n"
                f"Último erro: {engine_metrics['last_error']}"
            )
            if duration_ms is not None:
                body += f"\nDuração até falhar: {round(float(duration_ms), 2)} ms"
            self._maybe_send_engine_alert(f"fail:{engine}", "error", title, body)

    def _record_queue_timing(
        self,
        *,
        queue_wait_ms: float | None = None,
        dispatch_ms: float | None = None,
        source_setup_ms: float | None = None,
        play_call_ms: float | None = None,
        playback_ms: float | None = None,
        total_to_playback_ms: float | None = None,
    ) -> None:
        if queue_wait_ms is not None:
            self._record_average_metric("queue_wait_total_ms", "queue_wait_samples", queue_wait_ms)
            self._record_latency_sample("queue_wait", queue_wait_ms)
        if dispatch_ms is not None:
            self._record_average_metric("dispatch_total_ms", "dispatch_samples", dispatch_ms)
            self._record_latency_sample("dispatch", dispatch_ms)
        if source_setup_ms is not None:
            self._record_average_metric("source_setup_total_ms", "source_setup_samples", source_setup_ms)
        if play_call_ms is not None:
            self._record_average_metric("play_call_total_ms", "play_call_samples", play_call_ms)
        if playback_ms is not None:
            self._record_average_metric("playback_total_ms", "playback_samples", playback_ms)
        if total_to_playback_ms is not None:
            self._record_average_metric("total_to_playback_total_ms", "total_to_playback_samples", total_to_playback_ms)
            self._record_latency_sample("total_to_playback", total_to_playback_ms)

    def _hydrate_cache_index(self) -> None:
        cache_order = self._get_global_cache_order()
        cache_paths = self._get_global_cache_paths()
        cache_frequency = self._get_cache_frequency_map()
        cache_order.clear()
        cache_paths.clear()
        cache_frequency.clear()
        if not os.path.isdir(_CACHE_DIR):
            return
        cache_files: list[tuple[float, str, str]] = []
        try:
            with os.scandir(_CACHE_DIR) as entries:
                for entry in entries:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    suffix = os.path.splitext(entry.name)[1].lower()
                    if suffix not in _TTS_CACHE_SUFFIXES:
                        continue
                    try:
                        stat = entry.stat()
                    except FileNotFoundError:
                        continue
                    cache_files.append((stat.st_mtime, os.path.splitext(entry.name)[0], os.path.abspath(entry.path)))
        except FileNotFoundError:
            return

        for modified_ts, key, path in sorted(cache_files, key=lambda item: item[0]):
            cache_order[key] = modified_ts
            cache_order.move_to_end(key)
            cache_paths[key] = path
            cache_frequency[key] = 1

    def _prime_tts_runtime(self) -> None:
        if getattr(self, "_tts_runtime_primed", False):
            return
        self._tts_runtime_primed = True
        self._get_synth_semaphore()
        self._get_gtts_semaphore()
        self._get_gtts_rate_lock()
        self._get_global_cache_order()
        self._get_global_cache_paths()
        self._get_cache_frequency_map()
        self._get_inflight_cache_tasks()
        self._get_worker_cache_store_tasks()
        self._get_worker_cache_store_semaphore()
        self._get_worker_cache_index()
        self._get_metrics_store()
        self._get_edge_stream_handles()
        self._cleanup_stale_edge_stream_files()
        self._hydrate_cache_index()

    async def _boot_warmup(self) -> None:
        metrics = self._get_metrics_store()
        started_at = time.monotonic()
        metrics["boot_warmups"] = int(metrics.get("boot_warmups", 0) or 0) + 1
        metrics["last_warmup_started_at"] = time.time()

        try:
            await asyncio.to_thread(self._prime_tts_runtime)
            await self._prune_tmp_audio_dir_async(force=True)
        finally:
            duration_ms = (time.monotonic() - started_at) * 1000.0
            metrics["last_warmup_completed_at"] = time.time()
            metrics["last_warmup_duration_ms"] = round(duration_ms, 2)

    def get_tts_metrics_snapshot(self) -> dict[str, object]:
        metrics = self._get_metrics_store()
        snapshot = {
            "tts_fluxo_rust_habilitado": os.environ.get("TTS_FLUXO_RUST", "0").strip() == "1",
            "tts_fluxo_rust_streams": int(metrics.get("tts_fluxo_rust_streams", 0) or 0),
            "tts_fluxo_python_streams": int(metrics.get("tts_fluxo_python_streams", 0) or 0),
            "tts_fluxo_rust_fallbacks_inicializacao": int(metrics.get("tts_fluxo_rust_fallbacks_inicializacao", 0) or 0),
            "tts_fluxo_rust_falhas_em_reproducao": int(metrics.get("tts_fluxo_rust_falhas_em_reproducao", 0) or 0),
            "tts_fluxo_rust_bytes_escritos": int(metrics.get("tts_fluxo_rust_bytes_escritos", 0) or 0),
            "tts_fluxo_rust_bytes_lidos": int(metrics.get("tts_fluxo_rust_bytes_lidos", 0) or 0),
            "tts_fluxo_rust_bytes_descartados": int(metrics.get("tts_fluxo_rust_bytes_descartados", 0) or 0),
            "tts_fluxo_rust_pico_bytes": int(metrics.get("tts_fluxo_rust_pico_bytes", 0) or 0),
            "tts_fluxo_rust_prazos_escrita_esgotados": int(metrics.get("tts_fluxo_rust_prazos_escrita_esgotados", 0) or 0),
            "tts_fluxo_rust_prazos_leitura_esgotados": int(metrics.get("tts_fluxo_rust_prazos_leitura_esgotados", 0) or 0),
            "queue_enqueued": int(metrics.get("queue_enqueued", 0) or 0),
            "queue_deduplicated": int(metrics.get("queue_deduplicated", 0) or 0),
            "queue_dropped": int(metrics.get("queue_dropped", 0) or 0),
            "cache_hits": int(metrics.get("cache_hits", 0) or 0),
            "cache_misses": int(metrics.get("cache_misses", 0) or 0),
            "cache_stores": int(metrics.get("cache_stores", 0) or 0),
            "edge_stream_started": int(metrics.get("edge_stream_started", 0) or 0),
            "edge_stream_completed": int(metrics.get("edge_stream_completed", 0) or 0),
            "edge_stream_failures": int(metrics.get("edge_stream_failures", 0) or 0),
            "edge_stream_fallbacks": int(metrics.get("edge_stream_fallbacks", 0) or 0),
            "avg_edge_stream_first_audio_ms": round(
                float(metrics.get("edge_stream_first_audio_total_ms", 0.0) or 0.0)
                / int(metrics.get("edge_stream_first_audio_samples", 0) or 1),
                2,
            ) if int(metrics.get("edge_stream_first_audio_samples", 0) or 0) else 0.0,
            "edge_stream_audio_bytes": int(metrics.get("edge_stream_audio_bytes", 0) or 0),
            "avg_edge_slot_wait_ms": round(
                float(metrics.get("edge_slot_wait_total_ms", 0.0) or 0.0)
                / int(metrics.get("edge_slot_wait_samples", 0) or 1),
                2,
            ) if int(metrics.get("edge_slot_wait_samples", 0) or 0) else 0.0,
            "avg_edge_network_first_audio_ms": round(
                float(metrics.get("edge_network_first_audio_total_ms", 0.0) or 0.0)
                / int(metrics.get("edge_network_first_audio_samples", 0) or 1),
                2,
            ) if int(metrics.get("edge_network_first_audio_samples", 0) or 0) else 0.0,
            "avg_edge_local_handoff_ms": round(
                float(metrics.get("edge_local_handoff_total_ms", 0.0) or 0.0)
                / int(metrics.get("edge_local_handoff_samples", 0) or 1),
                2,
            ) if int(metrics.get("edge_local_handoff_samples", 0) or 0) else 0.0,
            "avg_edge_prebuffer_fill_ms": round(
                float(metrics.get("edge_prebuffer_fill_total_ms", 0.0) or 0.0)
                / int(metrics.get("edge_prebuffer_fill_samples", 0) or 1),
                2,
            ) if int(metrics.get("edge_prebuffer_fill_samples", 0) or 0) else 0.0,
            "avg_edge_first_chunk_bytes": round(
                float(metrics.get("edge_first_chunk_bytes_total", 0.0) or 0.0)
                / int(metrics.get("edge_first_chunk_bytes_samples", 0) or 1),
                2,
            ) if int(metrics.get("edge_first_chunk_bytes_samples", 0) or 0) else 0.0,
            "edge_stream_starvations": int(metrics.get("edge_stream_starvations", 0) or 0),
            "edge_source_read_stalls": int(metrics.get("edge_source_read_stalls", 0) or 0),
            "edge_prebuffer_raised": int(metrics.get("edge_prebuffer_raised", 0) or 0),
            "edge_prebuffer_lowered": int(metrics.get("edge_prebuffer_lowered", 0) or 0),
            "edge_prebuffer_profiles": int(len(self._get_edge_prebuffer_profiles())),
            "edge_circuit_bypasses": int(metrics.get("edge_circuit_bypasses", 0) or 0),
            "edge_rate_limit_429": int(metrics.get("edge_rate_limit_429", 0) or 0),
            "edge_rate_limit_level": max([0] + [state.policy.level for state in self._edge_source_pool().states.values()]) if self._edge_sources_enabled() else self._edge_rate_limit_policy().level,
            "edge_rate_limit_remaining_seconds": max([0] + [state.policy.remaining_seconds() for state in self._edge_source_pool().states.values()]) if self._edge_sources_enabled() else self._edge_rate_limit_policy().remaining_seconds(),
            "edge_sources_enabled": self._edge_sources_enabled(),
            "edge_sources": self._edge_source_pool().snapshot() if self._edge_sources_enabled() else {},
            "edge_sources_config_error": self._edge_source_pool().config_error if self._edge_sources_enabled() else "",
            "edge_endpoint_telemetry": edge_endpoint_telemetry.snapshot() if "edge_endpoint_telemetry" in globals() else {},
            "edge_phone_rate_limit_level": self._edge_phone_policy().level,
            "edge_phone_rate_limit_remaining_seconds": self._edge_phone_policy().remaining_seconds(),
            "edge_phone_recovery_attempts": int(metrics.get("edge_phone_recovery_attempts", 0) or 0),
            "edge_phone_recovery_success": int(metrics.get("edge_phone_recovery_success", 0) or 0),
            "edge_phone_recovery_failures": int(metrics.get("edge_phone_recovery_failures", 0) or 0),
            "gtts_stream_started": int(metrics.get("gtts_stream_started", 0) or 0),
            "gtts_stream_completed": int(metrics.get("gtts_stream_completed", 0) or 0),
            "gtts_stream_failures": int(metrics.get("gtts_stream_failures", 0) or 0),
            "gtts_stream_fallbacks": int(metrics.get("gtts_stream_fallbacks", 0) or 0),
            "avg_gtts_stream_first_audio_ms": round(
                float(metrics.get("gtts_stream_first_audio_total_ms", 0.0) or 0.0)
                / int(metrics.get("gtts_stream_first_audio_samples", 0) or 1),
                2,
            ) if int(metrics.get("gtts_stream_first_audio_samples", 0) or 0) else 0.0,
            "gtts_stream_audio_bytes": int(metrics.get("gtts_stream_audio_bytes", 0) or 0),
            "edge_streams_active": int(len(self._get_edge_stream_handles())),
            "avg_queue_wait_ms": round((float(metrics.get("queue_wait_total_ms", 0.0) or 0.0) / int(metrics.get("queue_wait_samples", 0) or 1)), 2) if int(metrics.get("queue_wait_samples", 0) or 0) else 0.0,
            "avg_dispatch_ms": round((float(metrics.get("dispatch_total_ms", 0.0) or 0.0) / int(metrics.get("dispatch_samples", 0) or 1)), 2) if int(metrics.get("dispatch_samples", 0) or 0) else 0.0,
            "avg_source_setup_ms": round((float(metrics.get("source_setup_total_ms", 0.0) or 0.0) / int(metrics.get("source_setup_samples", 0) or 1)), 2) if int(metrics.get("source_setup_samples", 0) or 0) else 0.0,
            "avg_play_call_ms": round((float(metrics.get("play_call_total_ms", 0.0) or 0.0) / int(metrics.get("play_call_samples", 0) or 1)), 2) if int(metrics.get("play_call_samples", 0) or 0) else 0.0,
            "first_frame_unobserved": int(metrics.get("first_frame_unobserved", 0) or 0),
            "avg_playback_ms": round((float(metrics.get("playback_total_ms", 0.0) or 0.0) / int(metrics.get("playback_samples", 0) or 1)), 2) if int(metrics.get("playback_samples", 0) or 0) else 0.0,
            "avg_total_to_playback_ms": round((float(metrics.get("total_to_playback_total_ms", 0.0) or 0.0) / int(metrics.get("total_to_playback_samples", 0) or 1)), 2) if int(metrics.get("total_to_playback_samples", 0) or 0) else 0.0,
            "avg_queue_depth_at_enqueue": round((float(metrics.get("queue_depth_total", 0.0) or 0.0) / int(metrics.get("queue_depth_samples", 0) or 1)), 2) if int(metrics.get("queue_depth_samples", 0) or 0) else 0.0,
            "max_queue_depth_seen": int(metrics.get("queue_depth_max", 0) or 0),
            "prefetch_started": int(metrics.get("prefetch_started", 0) or 0),
            "prefetch_promoted": int(metrics.get("prefetch_promoted", 0) or 0),
            "prefetch_waiter_promoted": int(metrics.get("prefetch_waiter_promoted", 0) or 0),
            "worker_cache_lookup_hits": int(metrics.get("worker_cache_lookup_hits", 0) or 0),
            "worker_cache_lookup_misses": int(metrics.get("worker_cache_lookup_misses", 0) or 0),
            "worker_cache_lookup_skipped": int(metrics.get("worker_cache_lookup_skipped", 0) or 0),
            "worker_cache_lookup_errors": int(metrics.get("worker_cache_lookup_errors", 0) or 0),
            "worker_cache_store_ok": int(metrics.get("worker_cache_store_ok", 0) or 0),
            "worker_cache_store_failed": int(metrics.get("worker_cache_store_failed", 0) or 0),
            "avg_worker_cache_hit_ms": round((float(metrics.get("worker_cache_hit_total_ms", 0.0) or 0.0) / int(metrics.get("worker_cache_hit_samples", 0) or 1)), 2) if int(metrics.get("worker_cache_hit_samples", 0) or 0) else 0.0,
            "worker_cache_index_entries": int(len(self._get_worker_cache_index())),
            "tts_agent": self._tts_agent_public_snapshot(),
            "tts_agent_health_ok": int(metrics.get("tts_agent_health_ok", 0) or 0),
            "tts_agent_health_fail": int(metrics.get("tts_agent_health_fail", 0) or 0),
            "tts_agent_synth_attempts": int(metrics.get("tts_agent_synth_attempts", 0) or 0),
            "tts_agent_synth_ok": int(metrics.get("tts_agent_synth_ok", 0) or 0),
            "tts_agent_synth_failed": int(metrics.get("tts_agent_synth_failed", 0) or 0),
            "tts_agent_busy_retries": int(metrics.get("tts_agent_busy_retries", 0) or 0),
            "tts_agent_last_failure_reason": str(metrics.get("tts_agent_last_failure_reason") or ""),
            "avg_tts_agent_synth_ms": round((float(metrics.get("tts_agent_synth_total_ms", 0.0) or 0.0) / int(metrics.get("tts_agent_synth_samples", 0) or 1)), 2) if int(metrics.get("tts_agent_synth_samples", 0) or 0) else 0.0,
            "tts_agent_last_requested_engine": str(metrics.get("tts_agent_last_requested_engine") or ""),
            "tts_agent_last_selected_engine": str(metrics.get("tts_agent_last_selected_engine") or ""),
            "tts_agent_last_audio_format": str(metrics.get("tts_agent_last_audio_format") or ""),
            "tts_agent_last_audio_bytes": int(metrics.get("tts_agent_last_audio_bytes", 0) or 0),
            "tts_agent_last_cache_hit": bool(metrics.get("tts_agent_last_cache_hit")),
            "tts_agent_last_synth_ms": float(metrics.get("tts_agent_last_synth_ms", 0.0) or 0.0),
            "tts_agent_last_timing_ms": dict(metrics.get("tts_agent_last_timing_ms") or {}),
            "tts_agent_route_worker_samples": int(metrics.get("tts_agent_route_worker_samples", 0) or 0),
            "tts_agent_route_vps_samples": int(metrics.get("tts_agent_route_vps_samples", 0) or 0),
            "worker_voice_agent": dict(metrics.get("worker_voice_agent") or self._tts_agent_route_state().get("voice_agent") or {}),
            "worker_voice_session_reports_ok": int(metrics.get("worker_voice_session_reports_ok", 0) or 0),
            "worker_voice_session_reports_failed": int(metrics.get("worker_voice_session_reports_failed", 0) or 0),
            "worker_voice_session_skipped": int(metrics.get("worker_voice_session_skipped", 0) or 0),
            "worker_voice_session_handoff_ok": int(metrics.get("worker_voice_session_handoff_ok", 0) or 0),
            "worker_voice_session_handoff_failed": int(metrics.get("worker_voice_session_handoff_failed", 0) or 0),
            "worker_voice_session_handoff_skipped": int(metrics.get("worker_voice_session_handoff_skipped", 0) or 0),
            "worker_voice_session_connection_probe_ok": int(metrics.get("worker_voice_session_connection_probe_ok", 0) or 0),
            "worker_voice_session_connection_probe_failed": int(metrics.get("worker_voice_session_connection_probe_failed", 0) or 0),
            "worker_voice_session_connection_probe_skipped": int(metrics.get("worker_voice_session_connection_probe_skipped", 0) or 0),
            "worker_voice_session_transfer_prepare_ok": int(metrics.get("worker_voice_session_transfer_prepare_ok", 0) or 0),
            "worker_voice_session_transfer_prepare_failed": int(metrics.get("worker_voice_session_transfer_prepare_failed", 0) or 0),
            "worker_voice_session_transfer_prepare_skipped": int(metrics.get("worker_voice_session_transfer_prepare_skipped", 0) or 0),
            "worker_voice_session_clears_ok": int(metrics.get("worker_voice_session_clears_ok", 0) or 0),
            "worker_voice_session_clears_failed": int(metrics.get("worker_voice_session_clears_failed", 0) or 0),
            "message_gate_seen": int(metrics.get("message_gate_seen", 0) or 0),
            "message_gate_matched": int(metrics.get("message_gate_matched", 0) or 0),
            "message_gate_ignored": int(metrics.get("message_gate_ignored", 0) or 0),
            "last_message_gate_reason": str(metrics.get("last_message_gate_reason") or ""),
            "last_message_gate_guild_id": int(metrics.get("last_message_gate_guild_id", 0) or 0),
            "last_message_gate_channel_id": int(metrics.get("last_message_gate_channel_id", 0) or 0),
            "last_message_gate_author_id": int(metrics.get("last_message_gate_author_id", 0) or 0),
            "last_message_gate_seen_at": metrics.get("last_message_gate_seen_at"),
            "boot_warmups": int(metrics.get("boot_warmups", 0) or 0),
            "last_warmup_duration_ms": metrics.get("last_warmup_duration_ms"),
            "queued_items_current": int(sum(state.queue.qsize() for state in self.guild_states.values())),
            "guild_states_current": int(len(self.guild_states)),
            "latency_percentiles_ms": self._latency_percentiles_snapshot(),
            "engines": {},
            "temp_dirs": _tts_temp_dirs_snapshot(),
        }
        for engine, engine_metrics in dict(metrics.get("engines", {})).items():
            synth_count = int(engine_metrics.get("synth_count", 0) or 0)
            total_ms = float(engine_metrics.get("synth_total_ms", 0.0) or 0.0)
            snapshot["engines"][engine] = {
                "synth_count": synth_count,
                "synth_failures": int(engine_metrics.get("synth_failures", 0) or 0),
                "slow_alerts": int(engine_metrics.get("slow_alerts", 0) or 0),
                "cache_hits": int(engine_metrics.get("cache_hits", 0) or 0),
                "cache_misses": int(engine_metrics.get("cache_misses", 0) or 0),
                "avg_synth_ms": round(total_ms / synth_count, 2) if synth_count else 0.0,
                "last_synth_ms": engine_metrics.get("last_synth_ms"),
                "last_error": engine_metrics.get("last_error"),
                "last_error_at": engine_metrics.get("last_error_at"),
                "consecutive_failures": int(engine_metrics.get("consecutive_failures", 0) or 0),
            }
        by_route = metrics.get("engines_by_route")
        if isinstance(by_route, dict):
            snapshot["engines_by_route"] = {
                route: {
                    name: {**dict(row), "avg_synth_ms": round(float(row.get("synth_total_ms") or 0.0) / int(row.get("synth_count") or 1), 2)}
                    for name, row in dict(by_route.get(route) or {}).items()
                } for route in ("worker", "vps")
            }
        for suffix in ("transfer_begin_ok", "transfer_begin_failed", "transfer_release_ok", "transfer_release_failed",
                       "direct_tts_ok", "direct_tts_failed", "direct_tts_skipped"):
            snapshot[f"worker_voice_session_{suffix}"] = int(metrics.get(f"worker_voice_session_{suffix}", 0) or 0)
        snapshot["worker_voice_direct_last_skip_reason"] = str(metrics.get("worker_voice_direct_last_skip_reason") or "")[:120]
        return snapshot

    def _should_prune_tmp_audio_dir(self, *, force: bool = False) -> bool:
        if force:
            setattr(self, "_tts_last_prune_ts", time.monotonic())
            return True

        now = time.monotonic()
        last_prune = float(getattr(self, "_tts_last_prune_ts", 0.0) or 0.0)
        if (now - last_prune) < TTS_TEMP_PRUNE_INTERVAL_SECONDS:
            return False

        setattr(self, "_tts_last_prune_ts", now)
        return True

    def _make_runtime_temp_file(self, suffix: str = ".mp3") -> str:
        _ensure_tts_temp_dirs()
        try:
            fd, path = tempfile.mkstemp(prefix="tts_", suffix=suffix, dir=_RUNTIME_DIR)
        except FileNotFoundError:
            # A cleanup job may have deleted an empty runtime dir between the
            # import-time mkdir and this synthesis request. Recreate and retry
            # once so Edge/gTTS do not all fail for the same infra issue.
            _ensure_tts_temp_dirs(force=True)
            fd, path = tempfile.mkstemp(prefix="tts_", suffix=suffix, dir=_RUNTIME_DIR)
        os.close(fd)
        return path

    def _list_tmp_audio_files(self) -> list[tuple[int, float, int, str]]:
        _ensure_tts_temp_dirs()
        result: list[tuple[int, float, int, str]] = []
        for directory, priority in ((_RUNTIME_DIR, 0), (_CACHE_DIR, 1)):
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        if not entry.name.lower().endswith((".mp3", ".wav", ".ogg", ".tmp")):
                            continue
                        try:
                            stat = entry.stat()
                        except FileNotFoundError:
                            continue
                        result.append((priority, stat.st_mtime, stat.st_size, entry.path))
            except FileNotFoundError:
                continue
        return result

    def _prune_tmp_audio_dir(self, *, protected_paths: Optional[set[str]] = None, force: bool = False) -> None:
        if not self._should_prune_tmp_audio_dir(force=force):
            return
        protected = {os.path.abspath(path) for path in protected_paths or () if path}
        protected.update(self._audio_leases().protected_paths)
        for handle in list(self._get_edge_stream_handles().values()):
            protected.update(os.path.abspath(path) for path in (handle.part_path, handle.fifo_path) if path)
        protected.update(self._get_stream_cache_parts())
        for path in self._tmp_prune_candidates(self._list_tmp_audio_files(), protected):
            self._audio_leases().remove(path)
            if os.path.dirname(os.path.abspath(path)) == os.path.abspath(_CACHE_DIR):
                self._forget_cache_entry(os.path.splitext(os.path.basename(path))[0], path=path)

    @staticmethod
    def _tmp_prune_candidates(files, protected):
        result = []
        now = time.time()
        for piper, max_files, max_bytes in ((False, TTS_TEMP_MAX_FILES, TTS_TEMP_MAX_BYTES),
                (True, TTS_PIPER_VPS_CACHE_SIZE, TTS_PIPER_VPS_CACHE_MAX_BYTES)):
            group = [entry for entry in files if os.path.basename(entry[3]).startswith('piper_') == piper]
            count = len(group)
            total = sum(entry[2] for entry in group)
            if count <= max_files and total <= max_bytes:
                continue
            for priority, modified, size, path in sorted(group, key=lambda entry: (entry[0], entry[1])):
                if os.path.abspath(path) in protected or now - modified < 180.0:
                    continue
                result.append(path)
                count -= 1
                total -= size
                if count <= max_files and total <= max_bytes:
                    break
        return result

    def _tts_foreground_work_pending(self) -> bool:
        return bool(
            int(getattr(self, "_tts_active_playbacks", 0) or 0) > 0
            or self._get_edge_stream_handles()
            or any(state.queue.qsize() > 0 for state in self.guild_states.values())
        )

    async def _prune_tmp_audio_dir_async(self, *, protected_paths: Optional[set[str]] = None, force: bool = False) -> None:
        if not force and not self._should_prune_tmp_audio_dir():
            return
        protected = {os.path.abspath(path) for path in protected_paths or () if path}
        protected.update(self._audio_leases().protected_paths)
        for handle in list(self._get_edge_stream_handles().values()):
            protected.update(os.path.abspath(path) for path in (handle.part_path, handle.fifo_path) if path)
        protected.update(self._get_stream_cache_parts())
        files = await asyncio.to_thread(self._list_tmp_audio_files)
        candidates = self._tmp_prune_candidates(files, protected)
        for offset in range(0, len(candidates), 8):
            batch = [path for path in candidates[offset:offset + 8]
                     if os.path.abspath(path) not in self._audio_leases().protected_paths]
            def remove():
                for path in batch:
                    unlink_if_unlocked(path)
            await asyncio.to_thread(remove)
            for path in batch:
                if os.path.dirname(os.path.abspath(path)) == os.path.abspath(_CACHE_DIR):
                    self._forget_cache_entry(os.path.splitext(os.path.basename(path))[0], path=path)
            await asyncio.sleep(0)


    def _touch_cache_entry(self, state: GuildTTSState, key: str, *, path: str | None = None) -> None:
        cache_order = self._get_global_cache_order()
        cache_paths = self._get_global_cache_paths()
        cache_frequency = self._get_cache_frequency_map()
        getattr(self, "_tts_cache_missing", {}).pop(key, None)
        now = time.time()
        cache_order[key] = now
        cache_order.move_to_end(key)
        cache_frequency[key] = int(cache_frequency.get(key, 0) or 0) + 1
        if path:
            cache_paths[key] = os.path.abspath(path)

    def _forget_cache_entry(self, key: str, *, path: str | None = None) -> None:
        cache_paths = self._get_global_cache_paths()
        mapped = str(cache_paths.get(key) or "")
        if path is not None and mapped and os.path.abspath(mapped) != os.path.abspath(path):
            # A cleanup may remove an older duplicate with another extension.
            # Keep the active cache entry and its usage metadata in that case.
            return
        self._get_global_cache_order().pop(key, None)
        self._get_cache_frequency_map().pop(key, None)
        cache_paths.pop(key, None)

    def _is_piper_cache_key(self, key: str) -> bool:
        return str(key or "").startswith("piper_")

    def _cache_quota_overflow(self, cache_order: OrderedDict[str, float]) -> tuple[bool, bool, bool]:
        piper_count = sum(1 for key in cache_order if self._is_piper_cache_key(key))
        normal_count = max(0, len(cache_order) - piper_count)
        piper_over = piper_count > TTS_PIPER_VPS_CACHE_SIZE
        normal_over = normal_count > TTS_AUDIO_CACHE_SIZE
        total_over = len(cache_order) > (TTS_AUDIO_CACHE_SIZE + TTS_PIPER_VPS_CACHE_SIZE)
        return normal_over, piper_over, total_over

    def _cache_path_for_key(self, key: str, *, item: QueueItem | None = None) -> str | None:
        paths = self._get_global_cache_paths()
        missing = getattr(self, '_tts_cache_missing', None)
        if missing is None:
            missing = self._tts_cache_missing = OrderedDict()
        mapped = paths.get(key)
        now = time.monotonic()
        if not mapped and missing.get(key, 0.0) > now:
            return None
        suffixes = self._cache_suffix_candidates_for_item(item) if item is not None else _TTS_CACHE_SUFFIXES
        candidates = [mapped] if mapped else []
        candidates.extend(self._cache_path(key, suffix=suffix) for suffix in suffixes
                          if not mapped or self._cache_path(key, suffix=suffix) != mapped)
        for path in candidates:
            try:
                info = os.stat(path)
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode) and info.st_size > 0:
                paths[key] = path
                missing.pop(key, None)
                self._tts_last_lookup_stat = (key, path, info)
                return path
        paths.pop(key, None)
        missing[key] = now + 2.0
        missing.move_to_end(key)
        while len(missing) > 1024:
            missing.popitem(last=False)
        return None

    def _cache_index_sweep_due(self, *, force: bool = False) -> bool:
        if force:
            setattr(self, "_tts_last_cache_index_sweep_monotonic", time.monotonic())
            return True
        now = time.monotonic()
        last = float(getattr(self, "_tts_last_cache_index_sweep_monotonic", 0.0) or 0.0)
        if (now - last) < TTS_CACHE_INDEX_SWEEP_INTERVAL_SECONDS:
            return False
        setattr(self, "_tts_last_cache_index_sweep_monotonic", now)
        return True

    def _remove_cache_file(self, key: str, path: str | None) -> None:
        self._forget_cache_entry(key, path=path)
        if path:
            self._audio_leases().remove(path)

    def _purge_cache(self, state: GuildTTSState, *, protected_paths: Optional[set[str]] = None,
                     force_tmp_prune: bool = False, prune_tmp: bool = True) -> None:
        order = self._get_global_cache_order()
        frequency = self._get_cache_frequency_map()
        protected = {os.path.abspath(path) for path in protected_paths or () if path}
        protected.update(self._audio_leases().protected_paths)
        if self._cache_index_sweep_due(force=force_tmp_prune):
            now = time.time()
            entries = list(order.items())
            if not force_tmp_prune:
                entries = entries[:TTS_CACHE_INDEX_SWEEP_MAX_ENTRIES]
            for key, used in entries:
                path = self._cache_path_for_key(key)
                if not path:
                    self._forget_cache_entry(key)
                elif TTS_AUDIO_CACHE_TTL_SECONDS > 0 and now - used > TTS_AUDIO_CACHE_TTL_SECONDS and os.path.abspath(path) not in protected:
                    self._remove_cache_file(key, path)
        # Score each candidate once. Quotas remain separate for legacy Piper data.
        for piper, maximum in ((False, TTS_AUDIO_CACHE_SIZE), (True, TTS_PIPER_VPS_CACHE_SIZE)):
            keys = [key for key in order if self._is_piper_cache_key(key) == piper]
            overflow = len(keys) - maximum
            if overflow <= 0:
                continue
            keys.sort(key=lambda key: (frequency.get(key, 0), order[key]))
            for key in keys:
                path = self._get_global_cache_paths().get(key)
                if path and os.path.abspath(path) in protected:
                    continue
                self._remove_cache_file(key, path)
                overflow -= 1
                if overflow <= 0:
                    break
        if prune_tmp:
            self._prune_tmp_audio_dir(protected_paths=protected, force=force_tmp_prune)

    async def _store_in_cache(self, state: GuildTTSState, item: QueueItem, source_path: str) -> str:
        key = self._cache_key(item)
        path = self._cache_path(key, suffix=self._cache_suffix_from_path(source_path))
        getattr(self, '_tts_cache_missing', {}).pop(key, None)
        existing = self._cache_path_for_key(key, item=item)
        if existing:
            if os.path.abspath(existing) != os.path.abspath(source_path):
                self._audio_leases().remove(source_path)
            self._touch_cache_entry(state, key, path=existing)
            self._schedule_cache_maintenance(state, protected_paths={existing})
            return existing
        def publish():
            try:
                os.replace(source_path, path)
            except FileNotFoundError:
                _ensure_tts_temp_dirs(force=True)
                os.replace(source_path, path)
            except OSError:
                staging = path + f'.{uuid.uuid4().hex}.part'
                try:
                    shutil.copyfile(source_path, staging)
                    os.replace(staging, path)
                    with contextlib.suppress(OSError):
                        os.remove(source_path)
                finally:
                    with contextlib.suppress(OSError):
                        os.remove(staging)
        publishing = asyncio.create_task(asyncio.to_thread(publish))
        try:
            await await_physical_completion(publishing)
        except OSError:
            return source_path
        self._touch_cache_entry(state, key, path=path)
        self._record_cache_store()
        self._schedule_cache_maintenance(state, protected_paths={path})
        return path



    def _snapshot_tts_item(self, item: QueueItem) -> None:
        if item.engine == "piper" and getattr(item, "piper_model", "") != TTS_PIPER_MODEL_NAME:
            item.piper_model = TTS_PIPER_MODEL_NAME
            item._cache_key_value = None
            item._dedup_signature = None
        if getattr(item, "_tts_settings_frozen", False):
            _ttv_performance_payload(item)
            frozen_arrangement(item)
            return
        item.engine = str(item.engine or "gtts").strip().lower().replace("-", "_")
        if item.engine == "edge":
            item.voice = validate_voice(item.voice, getattr(self, "edge_voice_names", set()))
            item.rate = self._normalize_edge_rate(item.rate)
            item.pitch = self._normalize_edge_pitch(item.pitch)
        elif item.engine == "gtts":
            item.language = str(item.language or GTTS_DEFAULT_LANGUAGE).strip().lower().replace("_", "-")
            if item.language == "pt-br":
                item.language = "pt"
        elif item.engine == "teto":
            preferences = _ttv_item_preferences(item)
            item.ttv_voice_id = preferences["ttv_voice_id"]
            item.ttv_pitch_semitones = preferences["ttv_pitch_semitones"]
            item.ttv_speech_rate = preferences["ttv_speech_rate"]
            item.ttv_language = preferences["ttv_language"]
            item.language = item.ttv_language
            item.teto_pitch_semitones = item.ttv_pitch_semitones
        _ttv_performance_payload(item)
        frozen_arrangement(item)
        if item.engine in TTS_EFFECT_ENGINES:
            (
                item.advanced_nightcore_level,
                item.advanced_slowed_level,
                item.advanced_reverb_level,
            ) = normalizar_efeitos_tts(
                item.advanced_nightcore_level,
                item.advanced_slowed_level,
                item.advanced_reverb_level,
            )
        else:
            item.advanced_nightcore_level = 0
            item.advanced_slowed_level = 0
            item.advanced_reverb_level = 0
        item._tts_settings_frozen = True

    def _cache_key(self, item: QueueItem) -> str:
        self._snapshot_tts_item(item)
        cached_key = getattr(item, "_cache_key_value", None)
        if cached_key is not None:
            return cached_key

        text = self._get_item_normalized_cache_text(item)
        engine = (item.engine or "gtts").strip().lower()
        if engine == "edge":
            voice = item.voice
            payload = f"edge|{voice}|{self._normalize_edge_rate(item.rate)}|{self._normalize_edge_pitch(item.pitch)}|{text}"
        elif engine == "piper":
            payload = f"piper|worker|{item.piper_model}|{item.piper_speed}|{item.piper_pitch}|{text}"
        elif engine == "teto":
            preferences = _ttv_item_preferences(item)
            voice_state = worker_voice_details(self._tts_agent_route_state(), preferences["ttv_voice_id"])
            fingerprint = voice_state["language_fingerprints"].get(preferences["ttv_language"], voice_state["fingerprint"])
            if item.ttv_score is not None:
                fingerprint = "singing-v5|" + (voice_state.get("singing_fingerprints") or {}).get(preferences["ttv_language"], fingerprint)
            payload = f"ttv-v2|worker|{fingerprint}|{preferences['ttv_voice_id']}|{preferences['ttv_pitch_semitones']}|{preferences['ttv_speech_rate']!r}|{preferences['ttv_language']}|{text}"
            if item.ttv_performance_hash:
                payload += f"|performance-v2-second-holds:{item.ttv_performance_hash}"
            if getattr(item, 'ttv_arrangement', None) is not None:
                payload += f"|arrangement-v1:{arrangement_cache_identity(item)}"
                profile = arrangement_profile_identity(item, self._tts_agent_route_state())
                payload += f"|arrangement-profile:{profile or 'unknown:' + item.request_id}"
        elif engine == "android_native":
            language = (item.language or "pt-BR").strip().lower().replace('_', '-')
            voice = str(item.voice or "auto").strip() or "auto"
            payload = f"android_native|worker|{language}|{voice}|{item.rate or '1.0'}|{item.pitch or '1.0'}|{text}"
        else:
            language = (item.language or GTTS_DEFAULT_LANGUAGE).strip().lower().replace('_', '-')
            if language == 'pt-br':
                language = 'pt'
            payload = f"gtts|{language}|{getattr(item, 'tld', 'com')}|{text}"
        digest = hashlib.sha256(("tts-v2|" + payload).encode("utf-8")).hexdigest()
        cached_key = f"piper_{digest}" if engine == "piper" else f"android_{digest}" if engine == "android_native" else f"teto_{digest}" if engine == "teto" else digest
        item._cache_key_value = cached_key
        return cached_key

    def _cache_path(self, key: str, *, suffix: str = ".mp3") -> str:
        clean_suffix = str(suffix or ".mp3").strip().lower()
        if not clean_suffix.startswith("."):
            clean_suffix = f".{clean_suffix}"
        if clean_suffix not in _TTS_CACHE_SUFFIXES:
            clean_suffix = ".mp3"
        return os.path.join(_CACHE_DIR, f"{key}{clean_suffix}")

    def _cache_suffix_from_path(self, path: str) -> str:
        suffix = os.path.splitext(str(path or ""))[1].lower()
        return suffix if suffix in _TTS_CACHE_SUFFIXES else ".mp3"

    def _cache_suffix_candidates_for_item(self, item: QueueItem | None) -> list[str]:
        engine = str(getattr(item, "engine", "") or "gtts").strip().lower() if item is not None else ""
        candidates: list[str] = []
        if engine in {"piper", "android_native"}:
            candidates.extend([".wav", ".ogg", ".mp3"])
        elif engine:
            candidates.extend([".mp3", ".ogg", ".wav"])
        candidates.extend(_TTS_CACHE_SUFFIXES)
        result: list[str] = []
        for suffix in candidates:
            suffix = self._cache_suffix_from_path(f"x{suffix}")
            if suffix not in result:
                result.append(suffix)
        return result

    def _try_get_cached_path(self, state: GuildTTSState, item: QueueItem) -> Optional[str]:
        key = self._cache_key(item)
        path = self._cache_path_for_key(key, item=item)
        if not path:
            from .first_audio import segmented_cache_key, segments_for
            if segments_for(item):
                key = segmented_cache_key(key)
                path = self._cache_path_for_key(key, item=item)
        if not path:
            return None
        cache_order = self._get_global_cache_order()
        last_used = float(cache_order.get(key, 0.0) or 0.0)
        if TTS_AUDIO_CACHE_TTL_SECONDS > 0 and last_used and (time.time() - last_used) > TTS_AUDIO_CACHE_TTL_SECONDS:
            self._remove_cache_file(key, path)
            return None

        try:
            self._lease_audio_path(item, path)
        except OSError:
            self._forget_cache_entry(key, path=path)
            return None
        self._touch_cache_entry(state, key, path=path)
        self._record_cache_hit(item.engine)
        item._tts_audio_origin = "cache"
        item._tts_actual_engine = item.engine
        if TTS_DEBUG_LOGS:
            self._log_debug(f"[tts_voice] cache hit | guild={item.guild_id} key={key[:10]} path={os.path.basename(path)}")
        return path


    async def _generate_gtts_file(
        self,
        text: str,
        language: str,
        *,
        tld: str = "com",
        foreground: bool = True,
    ) -> str:
        language = (language or GTTS_DEFAULT_LANGUAGE).strip().lower().replace('_', '-')
        if language == 'pt-br':
            language = 'pt'
        tld = str(tld or "com").strip() or "com"
        from . import providers_rust
        if providers_rust.enabled():
            semaphore = self._get_gtts_semaphore()
            await semaphore.acquire(foreground=foreground)
            path = ''
            try:
                path = self._make_runtime_temp_file(suffix='.mp3')
                await providers_rust.save(dict(engine='gtts', text=text, language=language,
                    tld=tld, timeout_seconds=TTS_GTTS_TIMEOUT_SECONDS,
                    max_audio_bytes=TTS_WORKER_AGENT_MAX_AUDIO_MB * 1024 * 1024), path)
                return path
            except BaseException:
                if path:
                    with contextlib.suppress(OSError):
                        os.remove(path)
                raise
            finally:
                semaphore.release()
        if TTS_DEBUG_LOGS:
            self._log_debug(f"[tts_voice] gTTS synth | language={language!r} tld={tld!r} text={text[:80]!r}")

        path = ""
        stop_requested = threading.Event()
        semaphore = self._get_gtts_semaphore()
        semaphore_acquired = False
        release_deferred = False
        future: asyncio.Future | None = None
        try:
            def _write_gtts_file(target_path: str) -> None:
                # O timeout nativo limita a conexão que continua dentro da
                # thread mesmo se a coroutine externa for cancelada.
                tts = gTTS(
                    text=text,
                    lang=language,
                    tld=tld,
                    timeout=(TTS_GTTS_CONNECT_TIMEOUT_SECONDS, TTS_GTTS_READ_TIMEOUT_SECONDS),
                )
                stream = getattr(tts, "stream", None)
                tts._tts_stop_requested = stop_requested
                tts._tts_deadline = time.monotonic() + TTS_GTTS_TIMEOUT_SECONDS
                if stop_requested.is_set():
                    raise TimeoutError("gTTS interrompido")
                with open(target_path, "wb") as output:
                    if callable(stream):
                        for chunk in self._iter_gtts_audio_chunks(tts):
                            if stop_requested.is_set():
                                raise TimeoutError("gTTS interrompido")
                            if chunk:
                                output.write(bytes(chunk))
                    else:
                        # Compatibilidade defensiva com versões antigas.
                        tts.write_to_fp(output)

            await semaphore.acquire(foreground=foreground)
            semaphore_acquired = True
            path = self._make_runtime_temp_file(suffix=".mp3")
            loop = asyncio.get_running_loop()
            future = loop.run_in_executor(self._get_gtts_executor(), _write_gtts_file, path)
            try:
                await asyncio.wait_for(asyncio.shield(future), timeout=TTS_GTTS_TIMEOUT_SECONDS)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                stop_requested.set()
                if not future.done():
                    release_deferred = True
                    def _release_after_physical_stop(done_future: asyncio.Future) -> None:
                        semaphore.release()
                        with contextlib.suppress(BaseException):
                            done_future.exception()
                        with contextlib.suppress(OSError):
                            os.remove(path)
                    future.add_done_callback(_release_after_physical_stop)
                raise
            return path
        except asyncio.TimeoutError as exc:
            logger.warning(
                "[tts_voice] gTTS excedeu o limite | language=%s timeout=%.1fs",
                language,
                TTS_GTTS_TIMEOUT_SECONDS,
            )
            with contextlib.suppress(Exception):
                os.remove(path)
            raise RuntimeError(f"gTTS timeout após {TTS_GTTS_TIMEOUT_SECONDS:.1f}s") from exc
        except BaseException:
            stop_requested.set()
            with contextlib.suppress(Exception):
                os.remove(path)
            raise
        finally:
            if semaphore_acquired and not release_deferred:
                semaphore.release()

    async def _generate_gtts_file_with_priority(
        self,
        text: str,
        language: str,
        *,
        foreground: bool,
    ) -> str:
        """Call the gTTS generator without breaking older mixin overrides.

        The priority keyword is an internal optimization added after the
        original helper became a convenient extension point in tests and
        deployments. A legacy override rejects the keyword before executing,
        so retrying that one precise signature error is side-effect free.
        """
        generator = self._generate_gtts_file
        signature_target = getattr(generator, "side_effect", None)
        if not callable(signature_target):
            signature_target = generator
        cached = getattr(self, "_tts_gtts_signature_cache", None)
        identity = getattr(signature_target, "__func__", signature_target)
        if cached is not None and cached[0] is identity:
            supports_foreground = cached[1]
        else:
            try:
                parameters = inspect.signature(signature_target).parameters.values()
                supports_foreground = any(parameter.name == "foreground" or parameter.kind is inspect.Parameter.VAR_KEYWORD
                                          for parameter in parameters)
            except (TypeError, ValueError):
                supports_foreground = True
            self._tts_gtts_signature_cache = (identity, supports_foreground)

        if not supports_foreground:
            return await generator(text, language)
        try:
            return await generator(
                text,
                language,
                foreground=foreground,
            )
        except TypeError as exc:
            message = str(exc)
            if "foreground" not in message or "unexpected keyword" not in message:
                raise
            return await generator(text, language)

    async def _accept_gtts_stream_chunk(self, handle: EdgeStreamHandle, data: bytes) -> bool:
        if handle.shared_job is not None:
            return await self._append_shared_audio(handle.shared_job, data)
        if not data or handle.stop_requested.is_set() or handle.consumer_abandoned:
            return False
        await self._edge_stream_enqueue(handle, data)
        if handle.stop_requested.is_set() or handle.consumer_abandoned:
            return False
        handle.audio_bytes += len(data)
        if not handle.first_audio_ready.is_set():
            handle.first_audio_ms = max(0.0, (time.monotonic() - handle.started_at) * 1000.0)
            handle.first_audio_ready.set()
        return True

    def _gtts_stream_blocking(
        self,
        handle: EdgeStreamHandle,
        loop: asyncio.AbstractEventLoop,
        language: str,
        tld: str,
    ) -> None:
        tts = gTTS(
            text=handle.item.text,
            lang=language,
            tld=tld,
            timeout=(TTS_GTTS_CONNECT_TIMEOUT_SECONDS, TTS_GTTS_READ_TIMEOUT_SECONDS),
        )
        tts._tts_stop_requested = handle.stop_requested
        tts._tts_deadline = min(time.monotonic() + TTS_GTTS_TIMEOUT_SECONDS, getattr(handle.shared_job, "deadline", float("inf")))
        if handle.stop_requested.is_set():
            return
        if not callable(getattr(tts, "stream", None)):
            raise RuntimeError("versão instalada do gTTS não oferece stream()")

        output = None
        try:
            for raw_chunk in self._iter_gtts_audio_chunks(tts):
                if handle.stop_requested.is_set():
                    return
                chunk = bytes(raw_chunk or b"")
                if not chunk:
                    continue
                bridge = asyncio.run_coroutine_threadsafe(
                    self._accept_gtts_stream_chunk(handle, chunk),
                    loop,
                )
                while True:
                    try:
                        accepted = bool(bridge.result(timeout=0.1))
                        break
                    except concurrent.futures.TimeoutError:
                        if handle.stop_requested.is_set():
                            bridge.cancel()
                            return
                if not accepted:
                    return
                if output is None and handle.part_path:
                    try:
                        output = open(
                            handle.part_path,
                            "xb",
                            buffering=TTS_EDGE_STREAM_CACHE_BUFFER_BYTES,
                        )
                    except OSError as exc:
                        handle.cache_error = exc
                        failed_path = handle.part_path
                        handle.part_path = ""
                        with contextlib.suppress(FileNotFoundError, OSError):
                            os.remove(failed_path)
                if output is not None:
                    try:
                        output.write(chunk)
                    except OSError as exc:
                        handle.cache_error = exc
                        output.close()
                        output = None
                        failed_path = handle.part_path
                        handle.part_path = ""
                        with contextlib.suppress(FileNotFoundError, OSError):
                            os.remove(failed_path)
        finally:
            if output is not None:
                output.close()


    async def _prepare_gtts_stream(self, state: GuildTTSState, item: QueueItem, *, store_in_cache: bool, tld: str | None = None) -> EdgeStreamHandle:
        # Keep the user's regional domain unless the caller explicitly overrides it.
        if tld is not None and item.tld != tld:
            item = replace(item, tld=tld, _cache_key_value=None, _dedup_signature=None)
        return await self._prepare_shared_stream(state, item, store_in_cache=store_in_cache)

    async def _generate_edge_file(self, text: str, voice: str, rate: str, pitch: str, *, foreground: bool = True, source_item: QueueItem | None = None) -> str:
        voice = validate_voice(voice, getattr(self, 'edge_voice_names', set()))
        rate = self._normalize_edge_rate(rate)
        pitch = self._normalize_edge_pitch(pitch)
        path = ''
        semaphore = self._get_synth_semaphore()
        await semaphore.acquire(foreground=foreground)
        started = time.monotonic()
        try:
            path = self._make_runtime_temp_file(suffix='.mp3')
            from . import providers_rust
            if providers_rust.enabled():
                request = dict(engine='edge', text=text, voice=voice, rate=rate, pitch=pitch,
                    timeout_seconds=TTS_EDGE_TIMEOUT_SECONDS,
                    connect_timeout_seconds=TTS_EDGE_CONNECT_TIMEOUT_SECONDS,
                    receive_timeout_seconds=TTS_EDGE_RECEIVE_TIMEOUT_SECONDS,
                    max_audio_bytes=TTS_WORKER_AGENT_MAX_AUDIO_MB * 1024 * 1024)
                if self._edge_sources_enabled():
                    if source_item is None:
                        source_item = QueueItem(guild_id=0, channel_id=0, author_id=0,
                            text=text, engine='edge', voice=voice, language='pt', rate=rate, pitch=pitch)
                    if not self._edge_select_source(source_item):
                        raise RuntimeError('nenhuma origem Edge local disponível')
                    lease = source_item._edge_source_lease
                    self._edge_source_pool().start(lease)
                    if not getattr(lease, 'endpoint_key', ''):
                        lease.endpoint_key = edge_endpoint_telemetry.choose(lease.source_ip)
                        edge_endpoint_telemetry.start(lease.endpoint_key, lease.source_ip)
                    source_item._edge_sources_attempted = set(getattr(source_item, '_edge_sources_attempted', ()) or ()) | {lease.source_ip}
                    source_item._edge_source_started = True
                    source_item._edge_vps_attempted = True
                    request.update(source_ip=lease.source_ip, endpoint=lease.endpoint_key)
                    await providers_rust.save(request, path)
                    self._edge_source_succeeded(source_item, (time.monotonic() - started) * 1000)
                else:
                    endpoint_key = edge_endpoint_telemetry.choose()
                    edge_endpoint_telemetry.start(endpoint_key, '')
                    request['endpoint'] = endpoint_key
                    try:
                        await providers_rust.save(request, path)
                    except asyncio.CancelledError:
                        edge_endpoint_telemetry.cancel(endpoint_key, '')
                        raise
                    except Exception as exc:
                        edge_endpoint_telemetry.failure(endpoint_key, '', exc)
                        raise
                    else:
                        edge_endpoint_telemetry.success(endpoint_key, '', (time.monotonic() - started) * 1000)
                return path
            if self._edge_sources_enabled():
                if source_item is None:
                    source_item = QueueItem(guild_id=0, channel_id=0, author_id=0,
                        text=text, engine="edge", voice=voice, language="pt", rate=rate, pitch=pitch)
                async with self._edge_source_communicate(source_item,
                        text=text, voice=voice, rate=rate, pitch=pitch) as communicate:
                    await asyncio.wait_for(communicate.save(path), timeout=TTS_EDGE_TIMEOUT_SECONDS)
                if os.path.getsize(path) <= 0:
                    raise RuntimeError("arquivo Edge vazio")
                self._edge_source_succeeded(source_item, (time.monotonic() - started) * 1000)
            else:
                endpoint_key = edge_endpoint_telemetry.choose()
                edge_endpoint_telemetry.start(endpoint_key, "")
                try:
                    with edge_endpoint_scope(endpoint_key):
                        communicate = edge_tts.Communicate(text=text, voice=voice, rate=rate, pitch=pitch,
                            connect_timeout=TTS_EDGE_CONNECT_TIMEOUT_SECONDS,
                            receive_timeout=TTS_EDGE_RECEIVE_TIMEOUT_SECONDS)
                        await asyncio.wait_for(communicate.save(path), timeout=TTS_EDGE_TIMEOUT_SECONDS)
                    if os.path.getsize(path) <= 0:
                        raise RuntimeError("arquivo Edge vazio")
                    edge_endpoint_telemetry.success(endpoint_key, "", (time.monotonic() - started) * 1000)
                except asyncio.CancelledError:
                    edge_endpoint_telemetry.cancel(endpoint_key, "")
                    raise
                except Exception as exc:
                    edge_endpoint_telemetry.failure(endpoint_key, "", exc)
                    raise
            return path
        except BaseException as exc:
            if self._edge_sources_enabled() and source_item is not None:
                if isinstance(exc, asyncio.CancelledError):
                    self._edge_source_release(source_item)
                elif isinstance(exc, Exception):
                    self._edge_source_failed(source_item, exc, (time.monotonic() - started) * 1000)
            if path:
                with contextlib.suppress(OSError):
                    os.remove(path)
            raise
        finally:
            if self._edge_sources_enabled() and source_item is not None:
                self._edge_source_release(source_item)
            semaphore.release()


    async def _prepare_edge_stream(self, state: GuildTTSState, item: QueueItem, *, store_in_cache: bool) -> EdgeStreamHandle:
        return await self._prepare_shared_stream(state, item, store_in_cache=store_in_cache)


    def _phone_worker_tts_benchmark_base_url(self) -> str:
        if not PHONE_WORKER_ENABLED or not PHONE_WORKER_HOST or not PHONE_WORKER_TOKEN:
            return ""
        scheme = PHONE_WORKER_SCHEME if PHONE_WORKER_SCHEME in {"http", "https"} else "http"
        return f"{scheme}://{PHONE_WORKER_HOST}:{PHONE_WORKER_PORT}"

    def _phone_worker_tts_base_url(self) -> str:
        return self._phone_worker_tts_benchmark_base_url()

    def _phone_worker_bulk_base_url(self) -> str:
        base = self._phone_worker_tts_base_url()
        if not base or PHONE_WORKER_TRANSPORT != "ssh":
            return base
        if not 1 <= PHONE_WORKER_BULK_PORT <= 65535:
            raise ValueError("PHONE_WORKER_BULK_PORT inválida")
        scheme = PHONE_WORKER_SCHEME if PHONE_WORKER_SCHEME in {"http", "https"} else "http"
        host = f"[{PHONE_WORKER_HOST}]" if ':' in PHONE_WORKER_HOST else PHONE_WORKER_HOST
        return f"{scheme}://{host}:{PHONE_WORKER_BULK_PORT}"

    def _normalize_worker_audio_format(self, value: Any) -> str:
        fmt = str(value or "mp3").strip().lower().replace(".", "")
        if fmt in {"wav", "wave"}:
            return "wav"
        if fmt in {"ogg", "opus", "ogg_opus", "oggopus"}:
            return "ogg"
        return "mp3"

    async def _request_phone_worker_json(self, *, task: str, payload: dict[str, Any], timeout_seconds: float, max_audio_mb: int, raise_on_worker_error: bool = True) -> dict[str, Any]:
        bulk = task in {"tts_cache_lookup", "tts_cache_store", "tts_cache_delete", "tts_cache_stats"}
        base = self._phone_worker_bulk_base_url() if bulk else self._phone_worker_tts_base_url()
        if not base:
            raise RuntimeError("PHONE_WORKER_ENABLED/HOST/TOKEN não configurado")
        headers = {
            "Authorization": f"Bearer {PHONE_WORKER_TOKEN}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        request_payload = dict(payload)
        request_payload["task"] = task
        max_audio_bytes = max(1, int(max_audio_mb)) * 1024 * 1024
        request_payload.setdefault("max_audio_bytes", max_audio_bytes)
        started = time.monotonic()
        timeout = aiohttp.ClientTimeout(total=max(1.0, float(timeout_seconds)))
        session = await self._get_phone_worker_bulk_http_session() if bulk else await self._get_phone_worker_http_session()
        async with session.post(f"{base}/task", headers=headers, json=request_payload, timeout=timeout) as response:
            response_text = await response.text()
            response_ms = (time.monotonic() - started) * 1000.0
            if response.status < 200 or response.status >= 300:
                try:
                    rejected = json.loads(response_text)
                except (ValueError, TypeError):
                    rejected = None
                if isinstance(rejected, dict) and rejected.get("ok") is False and isinstance(rejected.get("error"), str):
                    raise PhoneWorkerResponseError(rejected["error"], status=response.status)
                raise RuntimeError(f"HTTP {response.status}: {response_text[:260]}")
            parse_started = time.monotonic()
            data = json.loads(response_text or "{}")
            parse_ms = (time.monotonic() - parse_started) * 1000.0
        data["total_ms"] = round((time.monotonic() - started) * 1000.0, 2)
        data["_vps_worker_request_ms"] = round(response_ms, 2)
        data["_vps_worker_json_parse_ms"] = round(parse_ms, 2)
        data["_vps_worker_response_bytes"] = len(response_text.encode("utf-8", errors="ignore"))
        data["audio_format"] = self._normalize_worker_audio_format(data.get("audio_format"))
        if raise_on_worker_error and data.get("ok") is False:
            raise PhoneWorkerResponseError(str(data.get("error") or "worker retornou ok=false"), status=response.status)
        return data

    def _decode_worker_audio_payload(self, data: dict[str, Any], *, max_audio_mb: int) -> dict[str, Any]:
        max_audio_bytes = max(1, int(max_audio_mb)) * 1024 * 1024
        out_b64 = str(data.get("data_b64") or "")
        if not out_b64:
            raise RuntimeError("worker não retornou data_b64")
        decode_started = time.monotonic()
        raw = base64.b64decode(out_b64.encode("ascii"), validate=True)
        decode_ms = (time.monotonic() - decode_started) * 1000.0
        if not raw:
            raise RuntimeError("worker retornou áudio vazio")
        if len(raw) > max_audio_bytes:
            raise RuntimeError(f"worker retornou áudio grande demais: {len(raw)} bytes")
        expected_hash = str(data.get("sha256") or "")
        actual_hash = hashlib.sha256(raw).hexdigest()
        if expected_hash and expected_hash != actual_hash:
            raise RuntimeError("sha256 do áudio retornado não confere")
        data["raw_audio"] = raw
        data["sha256"] = actual_hash
        data["audio_format"] = self._normalize_worker_audio_format(data.get("audio_format"))
        data["_vps_audio_decode_ms"] = round(decode_ms, 2)
        return data

    def _worker_header_value(self, headers: Any, name: str, default: str = "") -> str:
        return str(headers.get(name) or headers.get(name.lower()) or default or "").strip()

    async def _request_phone_worker_raw_audio(
        self,
        *,
        payload: dict[str, Any],
        timeout_seconds: float,
        max_audio_mb: int,
        stream_to_file: bool = False,
    ) -> dict[str, Any]:
        base = self._phone_worker_tts_base_url()
        if not base:
            raise RuntimeError("PHONE_WORKER_ENABLED/HOST/TOKEN não configurado")
        max_audio_bytes = max(1, int(max_audio_mb)) * 1024 * 1024
        request_payload = dict(payload)
        request_payload.setdefault("max_audio_bytes", max_audio_bytes)
        headers = {
            "Authorization": f"Bearer {PHONE_WORKER_TOKEN}",
            "Content-Type": "application/json",
            "Accept": "audio/ogg,audio/mpeg,audio/wav,application/octet-stream,application/json;q=0.4,*/*;q=0.1",
        }
        timeout = aiohttp.ClientTimeout(total=max(1.0, float(timeout_seconds)))
        started = time.monotonic()
        session = await self._get_phone_worker_http_session()
        async with session.post(f"{base}/tts-agent/synthesize.raw", headers=headers, json=request_payload, timeout=timeout) as response:
            content_type = str(response.headers.get("Content-Type") or "").lower()
            if response.status in {404, 405}:
                text = await response.text()
                raise RuntimeError(f"raw_endpoint_unavailable: HTTP {response.status}: {text[:120]}")
            if "application/json" in content_type:
                text = await response.text()
                try:
                    parsed = json.loads(text or "{}")
                except Exception:
                    raise RuntimeError("worker retornou JSON inválido") from None
                if not isinstance(parsed, dict):
                    raise RuntimeError("worker retornou JSON sem objeto")
                if response.status < 200 or response.status >= 300 or parsed.get("ok") is False:
                    if isinstance(parsed, dict) and parsed.get("ok") is False and isinstance(parsed.get("error"), str):
                        raise PhoneWorkerResponseError(parsed["error"], status=response.status)
                    raise RuntimeError(str(parsed.get("error") or f"HTTP {response.status}: {text[:180]}"))
                parsed["_vps_worker_request_ms"] = round((time.monotonic() - started) * 1000.0, 2)
                return await asyncio.to_thread(
                    self._decode_worker_audio_payload,
                    parsed,
                    max_audio_mb=max_audio_mb,
                )
            if response.status < 200 or response.status >= 300:
                raw_error = await response.content.read(180)
                raise RuntimeError(f"HTTP {response.status}: {raw_error!r}")

            audio_format = self._normalize_worker_audio_format(
                self._worker_header_value(response.headers, "X-Core-Worker-Audio-Format", "mp3")
            )
            expected_hash = self._worker_header_value(response.headers, "X-Core-Worker-Sha256")
            actual_hash = ""
            raw: bytes | None = None
            audio_path = ""
            audio_size = 0

            if stream_to_file:
                suffix = ".wav" if audio_format == "wav" else ".ogg" if audio_format == "ogg" else ".mp3"
                audio_path = self._make_runtime_temp_file(suffix=suffix)
                hasher = hashlib.sha256()
                try:
                    with open(audio_path, "wb") as handle:
                        async for chunk in response.content.iter_chunked(64 * 1024):
                            if not chunk:
                                continue
                            audio_size += len(chunk)
                            if audio_size > max_audio_bytes:
                                raise RuntimeError(f"worker raw retornou áudio grande demais: {audio_size} bytes")
                            handle.write(chunk)
                            hasher.update(chunk)
                    if audio_size <= 0:
                        raise RuntimeError("worker raw não retornou áudio")
                    actual_hash = hasher.hexdigest()
                except BaseException:
                    with contextlib.suppress(FileNotFoundError, OSError):
                        os.remove(audio_path)
                    raise
            else:
                chunks = bytearray()
                hasher = hashlib.sha256()
                async for chunk in response.content.iter_chunked(64 * 1024):
                    if not chunk:
                        continue
                    audio_size += len(chunk)
                    if audio_size > max_audio_bytes:
                        raise RuntimeError(f"worker raw retornou áudio grande demais: {audio_size} bytes")
                    chunks.extend(chunk)
                    hasher.update(chunk)
                raw = bytes(chunks)
                if not audio_size:
                    raise RuntimeError("worker raw não retornou áudio")
                actual_hash = hasher.hexdigest()

            request_ms = (time.monotonic() - started) * 1000.0
            if expected_hash and expected_hash != actual_hash:
                if audio_path:
                    with contextlib.suppress(FileNotFoundError, OSError):
                        os.remove(audio_path)
                raise RuntimeError("sha256 do áudio raw retornado não confere")

            timing_ms: dict[str, Any] = {}
            for header_name, key in (
                ("X-Core-Worker-Worker-Total-Ms", "worker_total"),
                ("X-Core-Worker-Worker-Synth-Ms", "worker_synth"),
                ("X-Core-Worker-Cache-Read-Ms", "cache_read"),
                ("X-Core-Worker-Android-Synth-Ms", "android_synth"),
                ("X-Core-Worker-Android-Roundtrip-Ms", "android_roundtrip"),
                ("X-Core-Worker-Preflight-Ms", "preflight"),
                ("X-Core-Worker-Dependency-Snapshot-Ms", "dependency_snapshot"),
                ("X-Core-Worker-Engine-Order-Ms", "engine_order"),
                ("X-Core-Worker-Cache-Key-Ms", "cache_key"),
                ("X-Core-Worker-Cache-Lookup-Ms", "cache_lookup"),
                ("X-Core-Worker-Teto-Render-Ms", "teto_render"),
                ("X-Core-Worker-Teto-Admission-Ms", "teto_admission"),
                ("X-Core-Worker-Cache-Store-Ms", "cache_store"),
            ):
                value = self._parse_header_float(self._worker_header_value(response.headers, header_name))
                if value is not None and 0 <= value < float("inf"):
                    timing_ms[key] = round(value, 2)
            data = {
                "ok": True,
                "audio_format": audio_format,
                "engine": self._worker_header_value(response.headers, "X-Core-Worker-Engine"),
                "selected_engine": self._worker_header_value(response.headers, "X-Core-Worker-Selected-Engine") or self._worker_header_value(response.headers, "X-Core-Worker-Engine"),
                "cache_hit": self._parse_header_bool(self._worker_header_value(response.headers, "X-Core-Worker-Cache-Hit")),
                "sha256": actual_hash,
                "worker_id": self._worker_header_value(response.headers, "X-Core-Worker-Id"),
                "worker_version": self._worker_header_value(response.headers, "X-Core-Worker-Version"),
                "worker_total_ms": timing_ms.get("worker_total", 0.0),
                "worker_synth_ms": timing_ms.get("worker_synth", 0.0),
                "timing_ms": timing_ms,
                "_vps_worker_request_ms": round(request_ms, 2),
                "_vps_worker_json_parse_ms": 0.0,
                "_vps_audio_decode_ms": 0.0,
                "_vps_worker_response_bytes": audio_size,
                "audio_bytes_len": audio_size,
            }
            for header_name, key in (
                ("X-Core-Worker-TTV-Resample-Ms", "resample_ms"),
                ("X-Core-Worker-TTV-Compose-Ms", "compose_ms"),
                ("X-Core-Worker-TTV-Postprocess-Ms", "postprocess_ms"),
                ("X-Core-Worker-TTV-Cache-Maintenance-Ms", "cache_maintenance_ms"),
                ("X-Core-Worker-TTV-Render-Workers", "render_workers"),
                ("X-Core-Worker-TTV-Source-Groups", "source_groups"),
                ("X-Core-Worker-TTV-Fragment-Cache-Hits", "fragment_cache_hits"),
                ("X-Core-Worker-TTV-Fragment-Cache-Misses", "fragment_cache_misses"),
                ("X-Core-Worker-TTV-Resampler-Calls", "resampler_calls"),
                ("X-Core-Worker-TTV-Cache-Scans", "cache_scans"),
                ("X-Core-Worker-TTV-Cache-Evictions", "cache_evictions"),
                ("X-Core-Worker-TTV-Cache-Size-Bytes", "cache_size_bytes"),
                ("X-Core-Worker-TTV-PCM-Cache-Hits", "pcm_cache_hits"),
                ("X-Core-Worker-TTV-PCM-Cache-Misses", "pcm_cache_misses"),
                ("X-Core-Worker-TTV-PCM-Cache-Bytes", "pcm_cache_bytes"),
                ("X-Core-Worker-TTV-Normalization-Gain", "normalization_gain"),
            ):
                value = self._parse_header_float(self._worker_header_value(response.headers, header_name))
                if value is not None and 0 <= value < float("inf"):
                    if key == 'normalization_gain':
                        if 0.6 <= value <= 1.2:
                            data[key] = value
                    elif key.endswith("_ms"):
                        data[key] = round(value, 2)
                    elif value.is_integer():
                        data[key] = int(value)
            data["ttv_performance_hash"] = self._worker_header_value(response.headers, "X-Core-Worker-TTV-Performance-Hash")
            data['teto_timeline_mode'] = self._worker_header_value(response.headers, 'X-Core-Worker-Teto-Timeline')
            data['renderer_version'] = self._worker_header_value(response.headers, 'X-Core-Worker-Teto-Renderer')
            voice_id = self._worker_header_value(response.headers, "X-Core-Worker-TTV-Voice-Id")
            if voice_id:
                data["ttv_voice_id"] = voice_id
                data["ttv_pitch_semitones"] = self._worker_header_value(response.headers, "X-Core-Worker-TTV-Pitch-Semitones")
                data["ttv_speech_rate"] = self._worker_header_value(response.headers, "X-Core-Worker-TTV-Speech-Rate")
                language = self._worker_header_value(response.headers, "X-Core-Worker-TTV-Language")
                if language:
                    data["ttv_language"] = language
            if audio_path:
                data["audio_path"] = audio_path
            elif raw is not None:
                data["raw_audio"] = raw
                data["audio_bytes"] = raw
            return data

    async def _request_phone_worker_tts_audio(
        self,
        *,
        task: str,
        payload: dict[str, Any],
        timeout_seconds: float,
        max_audio_mb: int,
        stream_to_file: bool = False,
    ) -> dict[str, Any]:
        if TTS_WORKER_AGENT_RAW_AUDIO_ENABLED and task == "tts_agent_synthesize":
            try:
                return await self._request_phone_worker_raw_audio(
                    payload=payload,
                    timeout_seconds=timeout_seconds,
                    max_audio_mb=max_audio_mb,
                    stream_to_file=stream_to_file,
                )
            except Exception as exc:
                if "raw_endpoint_unavailable" not in str(exc):
                    raise
                if TTS_DEBUG_LOGS:
                    self._log_debug(f"[tts_agent] raw audio indisponível; tentando JSON/base64: {exc}")
        data = await self._request_phone_worker_json(
            task=task,
            payload=payload,
            timeout_seconds=timeout_seconds,
            max_audio_mb=max_audio_mb,
            raise_on_worker_error=True,
        )
        return await asyncio.to_thread(
            self._decode_worker_audio_payload,
            data,
            max_audio_mb=max_audio_mb,
        )


    def _worker_voice_agent_session_reports(self) -> dict[int, dict[str, Any]]:
        reports = getattr(self, "_worker_voice_agent_session_report_cache", None)
        if not isinstance(reports, dict):
            reports = {}
            setattr(self, "_worker_voice_agent_session_report_cache", reports)
        return reports

    def _record_worker_voice_session_metric(self, key: str) -> None:
        metrics = self._get_metrics_store()
        metric_key = f"worker_voice_session_{key}"
        metrics[metric_key] = int(metrics.get(metric_key, 0) or 0) + 1

    def _worker_voice_agent_reports_enabled(self) -> bool:
        return bool(
            WORKER_VOICE_AGENT_ENABLED
            and WORKER_VOICE_AGENT_SHARED_SESSION_ENABLED
            and WORKER_VOICE_AGENT_SESSION_REPORT_ENABLED
            and self._tts_agent_base_configured()
        )

    def _clean_worker_voice_endpoint(self, value: Any) -> str:
        text = str(value or "").strip()
        if not text:
            return ""
        text = re.sub(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", "", text)
        text = text.split("?", 1)[0].strip("/")
        return text[:180]

    def _get_tts_playback_lock(self, guild_id: int) -> asyncio.Lock:
        state = self._get_state(int(guild_id))
        lock = getattr(state, "playback_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            state.playback_lock = lock
        return lock

    def _worker_voice_current_owner(self, vc: Any | None) -> str:
        if vc is not None and self._voice_client_is_connected(vc):
            return "vps"
        return "none"

    def _worker_voice_probe_allowed_for_payload(self, payload: dict[str, Any]) -> tuple[bool, str]:
        if not WORKER_VOICE_AGENT_CONNECTION_DRY_RUN_ENABLED:
            return False, "connection_dry_run_disabled"
        if not WORKER_VOICE_AGENT_CONNECTION_AUTO_PROBE_ENABLED:
            return False, "automatic_probe_disabled"
        if str(payload.get("voice_owner") or payload.get("transport_owner") or "vps").lower() != "worker":
            return False, "waiting_for_voice_ownership"
        if not bool(payload.get("allow_connection_probe") or payload.get("allow_probe")):
            return False, "probe_not_authorized_by_vps"
        return True, "allowed"

    def _voice_client_public_session_payload(self, guild: discord.Guild, item: QueueItem, vc: Any | None, *, source: str) -> dict[str, Any]:
        channel = self._voice_client_channel(vc) if vc is not None else None
        me = getattr(guild, "me", None)
        me_voice = getattr(me, "voice", None)
        session_id = getattr(vc, "session_id", None) or getattr(me_voice, "session_id", None)
        endpoint = getattr(vc, "endpoint", None) or getattr(vc, "_endpoint", None)
        token = getattr(vc, "token", None) or getattr(vc, "_token", None)
        now_ms = int(time.time() * 1000)
        state = self.guild_states.get(int(guild.id))
        text_channel_id = int(getattr(state, "last_text_channel_id", 0) or 0) if state is not None else 0
        return {
            "guild_id": int(guild.id),
            "channel_id": int(getattr(channel, "id", None) or item.channel_id or 0),
            "text_channel_id": text_channel_id,
            "requester_id": int(item.author_id or 0),
            "bot_user_id": int(getattr(me, "id", 0) or 0),
            "source": str(source or "tts").strip().lower()[:40] or "tts",
            "state": "vps_voice_session_observed",
            "registered_by": "vps_control_plane",
            "expires_in_seconds": int(WORKER_VOICE_AGENT_SESSION_TTL_SECONDS),
            "observed_at_ms": now_ms,
            "direct_tts_enabled": False,
            "voice_owner": self._worker_voice_current_owner(vc),
            "transport_owner": self._worker_voice_current_owner(vc),
            "connection_policy": "vps_owned_wait_for_transfer",
            "discord_voice": {
                "connected": bool(vc is not None and self._voice_client_is_connected(vc)),
                "channel_id": int(getattr(channel, "id", None) or item.channel_id or 0),
                "session_id_present": bool(session_id),
                "endpoint_present": bool(endpoint),
                "endpoint_host": self._clean_worker_voice_endpoint(endpoint),
                "voice_token_present": bool(token),
                "self_deaf": bool(getattr(me_voice, "self_deaf", False)) if me_voice is not None else None,
                "self_mute": bool(getattr(me_voice, "self_mute", False)) if me_voice is not None else None,
            },
            "note": "registro seguro; não contém DISCORD_TOKEN nem voice token bruto",
        }

    def _voice_client_handoff_payload(self, guild: discord.Guild, item: QueueItem, vc: Any | None, *, source: str) -> dict[str, Any] | None:
        if not WORKER_VOICE_AGENT_HANDOFF_ENABLED or vc is None:
            return None
        channel = self._voice_client_channel(vc)
        me = getattr(guild, "me", None)
        me_voice = getattr(me, "voice", None)
        session_id = str(getattr(vc, "session_id", None) or getattr(me_voice, "session_id", None) or "").strip()
        endpoint = str(getattr(vc, "endpoint", None) or getattr(vc, "_endpoint", None) or "").strip()
        token = str(getattr(vc, "token", None) or getattr(vc, "_token", None) or "").strip()
        # Sem esses três campos o worker ainda não conseguiria abrir a conexão de voz
        # no futuro. No dry-run o worker só guarda isso em memória, com TTL curto.
        if not (session_id and endpoint and token):
            return None
        now_ms = int(time.time() * 1000)
        return {
            "guild_id": int(guild.id),
            "channel_id": int(getattr(channel, "id", None) or item.channel_id or 0),
            "text_channel_id": int(getattr(self.guild_states.get(int(guild.id)), "last_text_channel_id", 0) or 0) if self.guild_states.get(int(guild.id)) is not None else 0,
            "requester_id": int(item.author_id or 0),
            "bot_user_id": int(getattr(me, "id", 0) or 0),
            "source": str(source or "tts").strip().lower()[:40] or "tts",
            "state": "voice_handoff_observed_dry_run",
            "registered_by": "vps_control_plane",
            "dry_run": True,
            "voice_owner": self._worker_voice_current_owner(vc),
            "transport_owner": self._worker_voice_current_owner(vc),
            "allow_connection_probe": False,
            "connection_policy": "handoff_only_wait_for_voice_ownership",
            "expires_in_seconds": int(WORKER_VOICE_AGENT_HANDOFF_TTL_SECONDS),
            "observed_at_ms": now_ms,
            "discord_voice_handoff": {
                "session_id": session_id,
                "endpoint": self._clean_worker_voice_endpoint(endpoint),
                "voice_token": token,
                "channel_id": int(getattr(channel, "id", None) or item.channel_id or 0),
                "guild_id": int(guild.id),
            },
            "note": "handoff temporário; sem DISCORD_TOKEN; worker guarda somente em memória",
        }

    def _voice_client_transfer_prepare_payload(self, guild: discord.Guild, item: QueueItem, vc: Any | None, *, source: str) -> dict[str, Any] | None:
        if not (WORKER_VOICE_AGENT_TRANSFER_CONTROL_ENABLED and WORKER_VOICE_AGENT_TRANSFER_PREPARE_ENABLED):
            return None
        if vc is None:
            return None
        channel = self._voice_client_channel(vc)
        if channel is None:
            return None
        now_ms = int(time.time() * 1000)
        return {
            "guild_id": int(guild.id),
            "channel_id": int(getattr(channel, "id", None) or item.channel_id or 0),
            "text_channel_id": int(getattr(self.guild_states.get(int(guild.id)), "last_text_channel_id", 0) or 0) if self.guild_states.get(int(guild.id)) is not None else 0,
            "requester_id": int(item.author_id or 0),
            "bot_user_id": int(getattr(getattr(guild, "me", None), "id", 0) or 0),
            "source": str(source or "tts").strip().lower()[:40] or "tts",
            "state": "transfer_staged_waiting_vps_release",
            "current_owner": self._worker_voice_current_owner(vc),
            "voice_owner": self._worker_voice_current_owner(vc),
            "requested_owner": "worker",
            "allow_connection_probe": False,
            "connection_policy": "prepare_only_no_connection_until_vps_releases",
            "expires_in_seconds": int(WORKER_VOICE_AGENT_TRANSFER_LEASE_TTL_SECONDS),
            "observed_at_ms": now_ms,
            "reason": "TTS worker route active; preparando transferência controlada sem abrir voice ws",
            "note": "preparação segura; não transfere posse, não abre conexão e não toca áudio",
        }

    def _compact_worker_voice_agent_snapshot(self, voice_agent: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(voice_agent, dict) or not voice_agent:
            return {}
        compact = {
            "ok": bool(voice_agent.get("ok")),
            "available": bool(voice_agent.get("available")),
            "state": str(voice_agent.get("state") or "")[:80],
            "direct_tts_enabled": bool(voice_agent.get("direct_tts_enabled")),
            "direct_tts_ready": bool(voice_agent.get("direct_tts_ready")),
            "shared_session_enabled": bool(voice_agent.get("shared_session_enabled")),
            "shared_session_ready": bool(voice_agent.get("shared_session_ready")),
            "music_ready": bool(voice_agent.get("music_ready")),
            "tts_ready": bool(voice_agent.get("tts_ready")),
            "voice_transport": str(voice_agent.get("voice_transport") or "")[:80],
            "ducking_ready": bool(voice_agent.get("ducking_ready")),
            "session_count": int(voice_agent.get("session_count") or 0),
            "handoff_count": int(voice_agent.get("handoff_count") or 0),
            "handoff_ready": bool(voice_agent.get("handoff_ready")),
            "connection_count": int(voice_agent.get("connection_count") or 0),
            "connection_ready_count": int(voice_agent.get("connection_ready_count") or 0),
            "connection_probing_count": int(voice_agent.get("connection_probing_count") or 0),
            "connection_failed_count": int(voice_agent.get("connection_failed_count") or 0),
            "connection_ready": bool(voice_agent.get("connection_ready")),
            "connection_auto_probe_enabled": bool(voice_agent.get("connection_auto_probe_enabled")),
            "active_guilds": [str(item)[:32] for item in list(voice_agent.get("active_guilds") or [])[:8]],
            "handoff_guilds": [str(item)[:32] for item in list(voice_agent.get("handoff_guilds") or [])[:8]],
            "last_session": dict(voice_agent.get("last_session") or {}) if isinstance(voice_agent.get("last_session"), dict) else {},
            "last_handoff": dict(voice_agent.get("last_handoff") or {}) if isinstance(voice_agent.get("last_handoff"), dict) else {},
            "last_connection": dict(voice_agent.get("last_connection") or {}) if isinstance(voice_agent.get("last_connection"), dict) else {},
            "transfer_count": int(voice_agent.get("transfer_count") or 0),
            "transfer_ready": bool(voice_agent.get("transfer_ready")),
            "transfer_state": str(voice_agent.get("transfer_state") or "")[:80],
            "current_voice_owner": str(voice_agent.get("current_voice_owner") or voice_agent.get("voice_owner") or "")[:40],
            "requested_voice_owner": str(voice_agent.get("requested_voice_owner") or "")[:40],
            "last_transfer": dict(voice_agent.get("last_transfer") or {}) if isinstance(voice_agent.get("last_transfer"), dict) else {},
            "missing": [str(item)[:80] for item in list(voice_agent.get("missing") or [])[:6]],
        }
        sessions = voice_agent.get("sessions")
        if isinstance(sessions, list):
            compact["sessions"] = [dict(item) for item in sessions[:5] if isinstance(item, dict)]
        handoffs = voice_agent.get("handoffs")
        if isinstance(handoffs, list):
            compact["handoffs"] = [dict(item) for item in handoffs[:5] if isinstance(item, dict)]
        connections = voice_agent.get("connections")
        if isinstance(connections, list):
            compact["connections"] = [dict(item) for item in connections[:5] if isinstance(item, dict)]
        transfers = voice_agent.get("transfers")
        if isinstance(transfers, list):
            compact["transfers"] = [dict(item) for item in transfers[:5] if isinstance(item, dict)]
        return compact

    def _update_worker_voice_agent_snapshot(self, voice_agent: dict[str, Any] | None) -> None:
        compact = self._compact_worker_voice_agent_snapshot(voice_agent or {})
        if not compact:
            return
        metrics = self._get_metrics_store()
        metrics["worker_voice_agent"] = compact
        self._tts_agent_route_state()["voice_agent"] = compact

    async def _request_worker_voice_agent_json(self, *, task: str, payload: dict[str, Any], timeout_seconds: float | None = None) -> dict[str, Any]:
        data = await self._request_phone_worker_json(
            task=task,
            payload=payload,
            timeout_seconds=timeout_seconds or WORKER_VOICE_AGENT_SESSION_REPORT_TIMEOUT_SECONDS,
            max_audio_mb=1,
            raise_on_worker_error=False,
        )
        voice_agent = data.get("voice_agent")
        if not isinstance(voice_agent, dict) and payload.get("require_existing_voice") is not True:
            voice_agent = data
        if isinstance(voice_agent, dict):
            self._update_worker_voice_agent_snapshot(voice_agent)
        return data

    def _should_report_worker_voice_session(self, guild_id: int, channel_id: int, source: str) -> bool:
        if not self._worker_voice_agent_reports_enabled() or not self._tts_agent_route_available():
            self._record_worker_voice_session_metric("skipped")
            return False
        reports = self._worker_voice_agent_session_reports()
        now = time.monotonic()
        previous = reports.get(int(guild_id)) or {}
        key = f"{int(channel_id)}:{str(source or 'tts')}"
        if previous.get("key") == key and (now - float(previous.get("at", 0.0) or 0.0)) < WORKER_VOICE_AGENT_SESSION_REPORT_MIN_INTERVAL_SECONDS:
            self._record_worker_voice_session_metric("skipped")
            return False
        reports[int(guild_id)] = {"key": key, "at": now, "pending": True}
        return True

    def _schedule_worker_voice_agent_register_session(self, guild: discord.Guild, item: QueueItem, vc: Any | None, *, source: str = "tts") -> None:
        channel_id = int((getattr(self._voice_client_channel(vc), "id", None) if vc is not None else None) or item.channel_id or 0)
        if not self._should_report_worker_voice_session(int(guild.id), channel_id, source):
            return
        payload = self._voice_client_public_session_payload(guild, item, vc, source=source)
        task = asyncio.create_task(self._worker_voice_agent_register_session(payload))
        task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
        handoff_payload = self._voice_client_handoff_payload(guild, item, vc, source=source)
        if handoff_payload:
            htask = asyncio.create_task(self._worker_voice_agent_register_handoff(handoff_payload))
            htask.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
            transfer_payload = self._voice_client_transfer_prepare_payload(guild, item, vc, source=source)
            if transfer_payload:
                ttask = asyncio.create_task(self._worker_voice_agent_prepare_transfer(transfer_payload))
                ttask.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
            elif WORKER_VOICE_AGENT_TRANSFER_CONTROL_ENABLED:
                self._record_worker_voice_session_metric("transfer_prepare_skipped")
        elif WORKER_VOICE_AGENT_HANDOFF_ENABLED:
            self._record_worker_voice_session_metric("handoff_skipped")

    async def _worker_voice_agent_register_session(self, payload: dict[str, Any]) -> None:
        guild_id = int(payload.get("guild_id") or 0)
        try:
            data = await self._request_worker_voice_agent_json(task="voice_agent_register_session", payload=payload)
            if bool(data.get("ok", True)):
                self._record_worker_voice_session_metric("reports_ok")
                logger.debug(
                    "[worker_voice_agent] sessão de voz registrada | guild=%s channel=%s state=%s",
                    guild_id,
                    payload.get("channel_id"),
                    data.get("state"),
                )
            else:
                self._record_worker_voice_session_metric("reports_failed")
                self._worker_voice_agent_session_reports().pop(guild_id, None)
        except Exception as exc:
            self._record_worker_voice_session_metric("reports_failed")
            self._worker_voice_agent_session_reports().pop(guild_id, None)
            logger.debug("[worker_voice_agent] registro de sessão falhou | guild=%s erro=%s", guild_id, exc)

    async def _worker_voice_agent_register_handoff(self, payload: dict[str, Any]) -> None:
        guild_id = int(payload.get("guild_id") or 0)
        try:
            data = await self._request_worker_voice_agent_json(
                task="voice_agent_register_handoff",
                payload=payload,
                timeout_seconds=WORKER_VOICE_AGENT_HANDOFF_TIMEOUT_SECONDS,
            )
            if bool(data.get("ok", True)):
                self._record_worker_voice_session_metric("handoff_ok")
                logger.debug(
                    "[worker_voice_agent] handoff dry-run registrado | guild=%s channel=%s state=%s ready=%s",
                    guild_id,
                    payload.get("channel_id"),
                    data.get("state"),
                    data.get("handoff_ready"),
                )
                allowed, reason = self._worker_voice_probe_allowed_for_payload(payload)
                if allowed:
                    ctask = asyncio.create_task(self._worker_voice_agent_probe_connection({
                        "guild_id": guild_id,
                        "channel_id": int(payload.get("channel_id") or 0),
                        "source": str(payload.get("source") or "tts")[:40],
                        "timeout_seconds": WORKER_VOICE_AGENT_CONNECTION_TIMEOUT_SECONDS,
                        "allow_probe": True,
                        "force": False,
                    }))
                    ctask.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
                else:
                    self._record_worker_voice_session_metric("connection_probe_skipped")
                    logger.debug(
                        "[worker_voice_agent] conexão voice não iniciada automaticamente | guild=%s reason=%s",
                        guild_id,
                        reason,
                    )
            else:
                self._record_worker_voice_session_metric("handoff_failed")
        except Exception as exc:
            self._record_worker_voice_session_metric("handoff_failed")
            logger.debug("[worker_voice_agent] handoff dry-run falhou | guild=%s erro=%s", guild_id, exc)

    async def _worker_voice_agent_prepare_transfer(self, payload: dict[str, Any]) -> None:
        guild_id = int(payload.get("guild_id") or 0)
        if not WORKER_VOICE_AGENT_TRANSFER_CONTROL_ENABLED:
            self._record_worker_voice_session_metric("transfer_prepare_skipped")
            return
        try:
            data = await self._request_worker_voice_agent_json(
                task="voice_agent_prepare_transfer",
                payload=payload,
                timeout_seconds=WORKER_VOICE_AGENT_TRANSFER_TIMEOUT_SECONDS,
            )
            if bool(data.get("ok", True)):
                self._record_worker_voice_session_metric("transfer_prepare_ok")
                logger.debug(
                    "[worker_voice_agent] transferência preparada | guild=%s owner=%s requested=%s state=%s",
                    guild_id,
                    payload.get("current_owner") or payload.get("voice_owner"),
                    payload.get("requested_owner"),
                    data.get("state"),
                )
            else:
                self._record_worker_voice_session_metric("transfer_prepare_failed")
        except Exception as exc:
            self._record_worker_voice_session_metric("transfer_prepare_failed")
            logger.debug("[worker_voice_agent] preparar transferência falhou | guild=%s erro=%s", guild_id, exc)

    async def _worker_voice_agent_probe_connection(self, payload: dict[str, Any]) -> None:
        guild_id = int(payload.get("guild_id") or 0)
        try:
            data = await self._request_worker_voice_agent_json(
                task="voice_agent_probe_connection",
                payload=payload,
                timeout_seconds=WORKER_VOICE_AGENT_CONNECTION_REPORT_TIMEOUT_SECONDS,
            )
            if bool(data.get("ok", True)):
                self._record_worker_voice_session_metric("connection_probe_ok")
                logger.debug(
                    "[worker_voice_agent] conexão voice dry-run iniciada | guild=%s state=%s ready=%s",
                    guild_id,
                    data.get("state"),
                    data.get("connection_ready"),
                )
            else:
                self._record_worker_voice_session_metric("connection_probe_failed")
        except Exception as exc:
            self._record_worker_voice_session_metric("connection_probe_failed")
            logger.debug("[worker_voice_agent] conexão voice dry-run falhou ao iniciar | guild=%s erro=%s", guild_id, exc)

    def _schedule_worker_voice_agent_clear_session(self, guild_id: int, *, reason: str = "unknown") -> None:
        if not self._worker_voice_agent_reports_enabled():
            return
        self._worker_voice_agent_session_reports().pop(int(guild_id or 0), None)
        payload = {"guild_id": int(guild_id or 0), "reason": str(reason or "unknown")[:120], "source": "vps_control_plane"}
        task = asyncio.create_task(self._worker_voice_agent_clear_session(payload))
        task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
        if WORKER_VOICE_AGENT_HANDOFF_ENABLED:
            htask = asyncio.create_task(self._worker_voice_agent_clear_handoff(payload))
            htask.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)

    async def _worker_voice_agent_clear_session(self, payload: dict[str, Any]) -> None:
        try:
            data = await self._request_worker_voice_agent_json(task="voice_agent_clear_session", payload=payload)
            if bool(data.get("ok", True)):
                self._record_worker_voice_session_metric("clears_ok")
            else:
                self._record_worker_voice_session_metric("clears_failed")
        except Exception as exc:
            self._record_worker_voice_session_metric("clears_failed")
            logger.debug("[worker_voice_agent] limpar sessão falhou | guild=%s erro=%s", payload.get("guild_id"), exc)

    async def _worker_voice_agent_clear_handoff(self, payload: dict[str, Any]) -> None:
        try:
            data = await self._request_worker_voice_agent_json(
                task="voice_agent_clear_handoff",
                payload=payload,
                timeout_seconds=WORKER_VOICE_AGENT_HANDOFF_TIMEOUT_SECONDS,
            )
            if bool(data.get("ok", True)):
                self._record_worker_voice_session_metric("handoff_clears_ok")
            else:
                self._record_worker_voice_session_metric("handoff_clears_failed")
        except Exception as exc:
            self._record_worker_voice_session_metric("handoff_clears_failed")
            logger.debug("[worker_voice_agent] limpar handoff falhou | guild=%s erro=%s", payload.get("guild_id"), exc)

    def _worker_voice_direct_tts_disabled_untils(self) -> dict[int, float]:
        # Não use o mesmo nome do método para guardar o dict. A versão anterior
        # fazia setattr(self, "_worker_voice_direct_tts_disabled_untils", data),
        # o que sombreava o método na instância e causava
        # TypeError: 'dict' object is not callable no próximo TTS.
        data = getattr(self, "_worker_voice_direct_tts_disabled_untils_data", None)
        if not isinstance(data, dict):
            legacy = getattr(self, "__dict__", {}).get("_worker_voice_direct_tts_disabled_untils")
            data = legacy if isinstance(legacy, dict) else {}
            with contextlib.suppress(Exception):
                getattr(self, "__dict__", {}).pop("_worker_voice_direct_tts_disabled_untils", None)
            setattr(self, "_worker_voice_direct_tts_disabled_untils_data", data)
        return data

    def _worker_voice_direct_tts_available_for(self, guild: discord.Guild, item: QueueItem) -> tuple[bool, str]:
        if not (WORKER_VOICE_AGENT_ENABLED and WORKER_VOICE_AGENT_DIRECT_TTS_ENABLED and WORKER_VOICE_AGENT_DIRECT_TTS_AUTO_ENABLED):
            return False, "direct_tts_disabled"
        if getattr(item, 'ttv_arrangement', None) is not None and self._estimate_playback_timeout(item) > 90.0:
            # Immutable 1.11.41 clamps its prebuilt-audio voice proxy to 90s.
            # Keep the full composition on the local playback path instead of
            # transferring voice ownership and truncating a long song.
            return False, "direct_tts_arrangement_exceeds_gateway_window"
        if not str(item.text or "").strip():
            return False, "empty_text"
        if len(str(item.text or "")) > WORKER_VOICE_AGENT_DIRECT_TTS_MAX_CHARS:
            return False, "text_too_long_for_direct_tts"
        engine = str(getattr(item, "engine", "") or "gtts").strip().lower().replace("-", "_")
        # O Music Agent só sintetiza Edge/gTTS diretamente. Teto pode usar
        # áudio pré-sintetizado; Piper deve permanecer no caminho WAV -> VPS.
        # Recusar aqui ANTES de conceder ownership ou desconectar a VPS.
        if engine not in {"edge", "gtts", "teto"}:
            return False, "engine_requires_local_synthesis"
        if engine in {"edge", "gtts"} and tts_first_audio_enabled_for(guild.id, "route"):
            if engine == "gtts" and os.getenv("WORKER_VOICE_AGENT_DIRECT_GTTS_ENABLED") is not None and not WORKER_VOICE_AGENT_DIRECT_GTTS_ENABLED:
                return False, "gtts_direct_explicitly_disabled"
            if musica_ativa(getattr(self, "bot", None), int(guild.id)):
                return False, "music_active_uses_music_agent_tts_route"
            if self._native_existing_phone_voice_session(guild, item):
                return True, "native_existing_worker_voice"
            return False, "vps_without_confirmed_worker_voice"
        if engine == "gtts" and not WORKER_VOICE_AGENT_DIRECT_GTTS_ENABLED:
            # O handoff de voz custa mais que manter a conexão local quente.
            # O worker de síntese adaptativo continua disponível sem transferir
            # a propriedade da call.
            return False, "gtts_direct_handoff_disabled"
        edge_stream_allowed, _ = self._edge_streaming_allowed_for(item)
        if edge_stream_allowed:
            # Handoff + MP3 completo no worker tem maior latência de início.
            # Música continua usando a rota própria antes deste método.
            return False, "edge_vps_stream_fastpath"
        if not self._tts_agent_route_available():
            return False, "worker_route_unavailable"
        voice_agent = self._tts_agent_route_state().get("voice_agent")
        bloqueio_musical = bloqueio_tts_direto_por_musica(self.bot, int(guild.id), voice_agent)
        if bloqueio_musical:
            return False, bloqueio_musical
        disabled_until = float(self._worker_voice_direct_tts_disabled_untils().get(int(guild.id), 0.0) or 0.0)
        if disabled_until > time.monotonic():
            return False, "direct_tts_failure_cooldown"
        if isinstance(voice_agent, dict) and voice_agent and voice_agent.get("available") is False:
            return False, "voice_agent_unavailable"
        return True, "allowed"

    def _native_existing_phone_voice_compatible(self, guild: discord.Guild, item: QueueItem) -> bool:
        if not tts_first_audio_enabled_for(guild.id, "route"):
            return False
        engine = str(getattr(item, "engine", "") or "").strip().lower()
        if engine not in {"edge", "gtts"} or not 1 <= len(str(item.text or "").strip()) <= WORKER_VOICE_AGENT_DIRECT_TTS_MAX_CHARS:
            return False
        if not 1 <= len(str(getattr(item, "request_id", "") or "")) <= 80:
            return False
        if any(getattr(item, name, None) for name in (
            "advanced_nightcore_level", "advanced_slowed_level", "advanced_reverb_level",
            "ttv_performance_hash", "chatbot_is_mirror", "chatbot_no_auto_connect",
            "endpoint", "source_ip", "proxy", "cache_only",
        )) or any(getattr(item, name, None) is not None for name in ("ttv_score", "ttv_segments", "ttv_arrangement")):
            return False
        if engine == "edge" and (
            not str(getattr(item, "voice", "") or "").strip()
            or not re.fullmatch(r"[+-]?[0-9]+%", str(getattr(item, "rate", "") or "+0%").strip())
            or not re.fullmatch(r"[+-]?[0-9]+Hz", str(getattr(item, "pitch", "") or "+0Hz").strip(), re.I)
        ):
            return False
        if engine == "gtts" and str(getattr(item, "language", "") or "").strip().lower().replace("_", "-") in {"ptbr", "br", "en-us", "us"}:
            return False
        return True

    def _native_existing_phone_voice_session(self, guild: discord.Guild, item: QueueItem) -> str | None:
        guild_id = int(guild.id)
        channel_id = int(item.channel_id or 0)
        if not (WORKER_VOICE_AGENT_ENABLED and WORKER_VOICE_AGENT_DIRECT_TTS_ENABLED and WORKER_VOICE_AGENT_DIRECT_TTS_AUTO_ENABLED
                and self._native_existing_phone_voice_compatible(guild, item) and self._tts_agent_route_available()):
            return None
        vc = self._get_voice_client_for_guild(guild)
        if vc is not None and self._voice_client_is_connected(vc):
            return None
        now = time.monotonic()
        if self._worker_voice_direct_tts_disabled_untils().get(guild_id, 0.0) > now:
            return None
        observed, worker_id, sessions = getattr(self, "_tts_native_existing_voice", (0.0, "", {}))
        # This is the freshness of the routing hint. The agent validates its
        # current session again before any playback.
        fresh_for = 12.0 if PHONE_WORKER_TRANSPORT == "ssh" else min(30.0, TTS_WORKER_AGENT_HEALTH_INTERVAL_SECONDS + 7.0)
        if worker_id != self._tts_agent_route_state().get("worker_id") or not 0 <= now - observed <= fresh_for:
            return None
        return sessions.get((guild_id, channel_id))

    async def _play_native_existing_worker_voice(
        self, guild: discord.Guild, item: QueueItem, expected_session: str, *, prebuilt: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        payload = self._worker_voice_direct_tts_payload(guild, item)
        try:
            payload["auto_leave_enabled"] = bool(await self._maybe_await(
                self._get_guild_toggle_value(guild.id, public_key="auto_leave", raw_key="auto_leave_enabled", default=True)
            ))
        except Exception:
            payload["auto_leave_enabled"] = True
        if prebuilt is None:
            with contextlib.suppress(Exception):
                await self._maybe_attach_prebuilt_direct_tts_audio(payload, item, generate_if_missing=False)
        elif prebuilt.get("audio_b64"):
            for name in ("audio_b64", "audio_format", "prebuilt_audio", "prebuilt_audio_source"):
                if name in prebuilt:
                    payload[name] = prebuilt[name]
        if self._native_existing_phone_voice_session(guild, item) != expected_session:
            return None
        payload.update(
            confirm_transfer=False,
            require_existing_voice=True,
            expected_voice_session=expected_session,
            startup_segments=tts_first_audio_enabled_for(guild.id, "segments"),
            startup_async_cache=tts_first_audio_enabled_for(guild.id, "async_cache"),
        )
        started = time.monotonic()
        item._tts_remote_existing_voice = True
        item._tts_remote_active = True
        try:
            result = await self._request_worker_voice_agent_json(
                task="voice_agent_play_tts_existing", payload=payload,
                timeout_seconds=max(3.0, float(payload["timeout_seconds"]) + 4.0),
            )
            receipt = resposta_tts_remoto_confirmada(result, item.request_id)
        except asyncio.CancelledError:
            await self._cancel_remote_tts_request(item)
            raise
        except Exception:
            receipt = None
        if receipt is None:
            # A POST sem recibo pode ter tocado. O cancelamento é best effort
            # e não torna seguro repetir a fala.
            await self._cancel_remote_tts_request(item)
            raise TTSPlaybackError("remote_playback_unconfirmed")
        item._tts_remote_active = False
        item._tts_remote_existing_voice = False
        if not receipt["ok"]:
            self._record_worker_voice_session_metric("direct_tts_failed")
            if receipt["first_frame_observed"]:
                raise TTSPlaybackError("stream_incomplete")
            return None
        registrar_reproducao_tts(getattr(self, "bot", None), item, receipt,
                                 worker_sintetiza=not payload.get("audio_b64"))
        self._record_worker_voice_session_metric("direct_tts_ok")
        return {"ok": True, "worker_voice_direct_tts": True, "worker_result": receipt,
                "playback_started_at": started, "playback_ms": receipt.get("playback_ms") or 0.0}

    def _worker_voice_direct_tts_payload(self, guild: discord.Guild, item: QueueItem) -> dict[str, Any]:
        state = self.guild_states.get(int(guild.id))
        me = getattr(guild, "me", None)
        return {
            "guild_id": int(guild.id),
            "channel_id": int(item.channel_id or 0),
            "voice_channel_id": int(item.channel_id or 0),
            "text_channel_id": int(getattr(state, "last_text_channel_id", 0) or 0) if state is not None else 0,
            "requester_id": int(item.author_id or 0),
            "bot_user_id": int(getattr(me, "id", 0) or 0),
            "source": "tts_worker_voice_direct",
            "tts_request_id": item.request_id,
            **_ttv_performance_payload(item),
            "tld": item.tld,
            "text": str(item.text or ""),
            "engine": str(item.engine or "gtts"),
            "voice": str(item.voice or ""),
            "language": str(item.language or "pt-br"),
            "rate": str(item.rate or "+0%"),
            "pitch": str(item.pitch or "+0Hz"),
            **payload_efeitos_tts(
                item.advanced_nightcore_level,
                item.advanced_slowed_level,
                item.advanced_reverb_level,
            ),
            "cache_key": self._cache_key(item),
            "cache_mode": "prefer",
            "timeout_seconds": self._estimate_playback_timeout(item) if (getattr(item, "ttv_score", None) is not None or getattr(item, 'ttv_arrangement', None) is not None) else max(3.0, min(WORKER_VOICE_AGENT_DIRECT_TTS_TIMEOUT_SECONDS, self._estimate_playback_timeout(item))),
            "confirm_transfer": True,
            "direct_tts": True,
            "release_after": False,
        }

    async def _cancel_remote_tts_request(self, item):
        await cancelar_tts_remoto(self, item)

    async def _maybe_attach_prebuilt_direct_tts_audio(
        self,
        payload: dict[str, Any],
        item: QueueItem,
        *,
        generate_if_missing: bool = False,
    ) -> str | None:
        """Attach compressed TTS audio so the phone only has to mix/play it.

        The Music Agent intentionally treats gTTS/edge-tts as optional music
        dependencies. When music already owns the Discord voice connection,
        prebuild compressed audio through the normal TTS pipeline if the cache
        is cold instead of making the Music Agent require those providers.
        """
        performance = _ttv_performance_payload(item)
        arrangement = frozen_arrangement(item)
        state = self._get_state(item.guild_id)
        path = self._try_get_cached_path(state, item)
        cleanup = False
        if path is None and generate_if_missing:
            try:
                path, cleanup = await self._resolve_or_generate_singleflight_audio(
                    state,
                    item,
                    read_cache=True,
                    store_in_cache=True,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "[tts_voice] pré-síntese para overlay musical falhou | guild=%s engine=%s erro=%s",
                    item.guild_id,
                    item.engine,
                    exc,
                )
                if arrangement is not None:
                    raise
                return None
        if path is None:
            if performance or arrangement is not None:
                raise RuntimeError("TTV: não foi possível preparar o canto ou os efeitos para reprodução.")
            return None
        try:
            max_bytes = WORKER_VOICE_AGENT_DIRECT_TTS_PREBUILD_MAX_MB * 1024 * 1024

            def read_cached():
                with open(path, 'rb') as handle:
                    size = os.fstat(handle.fileno()).st_size
                    return handle.read() if 0 < size <= max_bytes else b''

            raw = await asyncio.to_thread(read_cached)
            if raw:
                payload['audio_b64'] = base64.b64encode(raw).decode('ascii')
                payload['audio_format'] = self._path_audio_format(path)
                payload['cache_key'] = self._cache_key(getattr(item, '_tts_actual_item', None) or item)
                payload['prebuilt_audio'] = True
                payload['prebuilt_audio_source'] = 'vps-prebuilt'
                payload.update(performance)
                if arrangement is not None:
                    # The 1.11.41 voice gateway receives the completed mix.
                    # Its monophonic synth must not replace it with the lead.
                    for key in ('ttv_score', 'ttv_segments', 'ttv_performance_hash'):
                        payload.pop(key, None)
                    payload['cd_arrangement_sha256'] = item.ttv_arrangement_hash
                    payload['cd_arrangement_audio_sha256'] = hashlib.sha256(raw).hexdigest()
                return None
            if arrangement is not None:
                raise RuntimeError("TTV: a composição pronta está vazia ou excede o limite de reprodução.")
        except OSError:
            if arrangement is not None:
                raise RuntimeError("TTV: não consegui ler a composição pronta para reprodução.")
            pass
        finally:
            if cleanup and path:
                with contextlib.suppress(OSError):
                    os.remove(path)
        return None

    async def _worker_voice_agent_begin_transfer(self, payload: dict[str, Any]) -> dict[str, Any]:
        payload = dict(payload)
        payload.setdefault("confirm_transfer", True)
        payload.setdefault("confirm", True)
        payload.setdefault("source", "tts_worker_voice_direct")
        try:
            data = await self._request_worker_voice_agent_json(
                task="voice_agent_begin_transfer",
                payload=payload,
                timeout_seconds=WORKER_VOICE_AGENT_TRANSFER_TIMEOUT_SECONDS,
            )
        except Exception:
            self._record_worker_voice_session_metric("transfer_begin_failed")
            raise
        self._record_worker_voice_session_metric("transfer_begin_ok" if data.get("ok", True) else "transfer_begin_failed")
        return data

    async def _worker_voice_agent_release_transfer(self, payload: dict[str, Any], *, reason: str = "direct_tts_failed") -> None:
        try:
            data = await self._request_worker_voice_agent_json(
                task="voice_agent_release_transfer",
                payload={"guild_id": int(payload.get("guild_id") or 0), "reason": reason, "source": "tts_worker_voice_direct"},
                timeout_seconds=WORKER_VOICE_AGENT_TRANSFER_TIMEOUT_SECONDS,
            )
            self._record_worker_voice_session_metric("transfer_release_ok" if data.get("ok", True) else "transfer_release_failed")
        except Exception as exc:
            self._record_worker_voice_session_metric("transfer_release_failed")
            logger.debug("[worker_voice_agent] liberar transferência falhou | guild=%s erro=%s", payload.get("guild_id"), exc)

    async def _disconnect_vps_voice_before_worker_direct_tts(self, guild: discord.Guild, item: QueueItem) -> None:
        vc = self._get_voice_client_for_guild(guild)
        if vc is None or not self._voice_client_is_connected(vc):
            return
        if getattr(self, "_voice_client_owned_by_music", lambda _vc: False)(vc):
            raise RuntimeError("voice client pertence à música; não transferindo TTS direto")
        if self._is_music_active_for_guild(int(guild.id)):
            raise RuntimeError("música ativa; TTS direto deve seguir rota do Music Agent")
        try:
            if self._voice_client_is_playing_or_paused(vc):
                vc.stop()
        except Exception:
            pass
        await vc.disconnect(force=True)
        state = self.guild_states.get(int(guild.id))
        if state is not None:
            state.last_channel_id = None
        logger.info(
            "[worker_voice_agent] VPS liberou voice client para TTS direto no worker | guild=%s channel=%s",
            guild.id,
            item.channel_id,
        )

    async def _try_worker_voice_direct_tts(self, guild: discord.Guild, item: QueueItem) -> dict[str, Any] | None:
        if getattr(item, "existing_voice_only", False):
            return None
        # Proteção independente da sondagem de disponibilidade: mesmo se
        # uma implementação externa disser que Piper está pronto, nunca
        # passar sua síntese ao Music Agent ou liberar a conexão Discord.
        if str(getattr(item, "engine", "") or "").strip().lower().replace("-", "_") == "piper":
            self._record_worker_voice_session_metric("direct_tts_skipped")
            self._get_metrics_store()["worker_voice_direct_last_skip_reason"] = "piper_uses_vps_playback"
            return None
        cd_allowed = getattr(self, '_cd_streaming_allowed_for', None)
        if callable(cd_allowed) and cd_allowed(item)[0]:
            self._record_worker_voice_session_metric("direct_tts_skipped")
            self._get_metrics_store()["worker_voice_direct_last_skip_reason"] = "cd_streaming_active"
            return None
        try:
            allowed, reason = self._worker_voice_direct_tts_available_for(guild, item)
        except Exception as exc:
            self._record_worker_voice_session_metric("direct_tts_skipped")
            self._get_metrics_store()["worker_voice_direct_last_skip_reason"] = "availability_check_failed"
            logger.warning(
                "[worker_voice_agent] disponibilidade do TTS direto falhou; seguindo fallback normal | guild=%s erro=%s",
                guild.id,
                exc,
            )
            return None
        if not allowed:
            self._record_worker_voice_session_metric("direct_tts_skipped")
            self._get_metrics_store()["worker_voice_direct_last_skip_reason"] = str(reason or "not_ready")[:120]
            logger.debug("[worker_voice_agent] TTS direto worker pulado | guild=%s reason=%s", guild.id, reason)
            return None
        if reason == "native_existing_worker_voice":
            expected_session = self._native_existing_phone_voice_session(guild, item)
            if expected_session:
                return await self._play_native_existing_worker_voice(guild, item, expected_session)
            return None
        payload = self._worker_voice_direct_tts_payload(guild, item)
        try:
            payload["auto_leave_enabled"] = bool(await self._maybe_await(
                self._get_guild_toggle_value(
                    guild.id,
                    public_key="auto_leave",
                    raw_key="auto_leave_enabled",
                    default=True,
                )
            ))
        except Exception:
            payload["auto_leave_enabled"] = True
        started = time.monotonic()
        partial_result = None
        try:
            prebuilt_path: str | None = None
            is_teto = str(item.engine or "").strip().lower() == "teto"
            with contextlib.suppress(Exception):
                # A pré-síntese do phone na rota direta tem um orçamento curto.
                # Teto usa a rota de síntese normal antes de transferir a voz;
                # o phone recebe o áudio pronto e só precisa reproduzi-lo.
                prebuilt_path = await self._maybe_attach_prebuilt_direct_tts_audio(
                    payload, item, generate_if_missing=is_teto,
                )
            if is_teto and (
                not payload.get("audio_b64")
                or str(getattr(item, "_tts_actual_engine", "") or "teto").lower() != "teto"
            ):
                self._record_worker_voice_session_metric("direct_tts_skipped")
                self._get_metrics_store()["worker_voice_direct_last_skip_reason"] = "teto_prebuilt_audio_unavailable"
                return None
            # Garante que o painel/worker tenham a sessão/handoff mais recente quando a VPS ainda está na call.
            vc = self._get_voice_client_for_guild(guild)
            if vc is not None and self._voice_client_is_connected(vc):
                self._schedule_worker_voice_agent_register_session(guild, item, vc, source="tts_worker_voice_direct_prepare")
                await asyncio.sleep(0.05)
                with contextlib.suppress(Exception):
                    handoff_payload = self._voice_client_handoff_payload(guild, item, vc, source="tts_worker_voice_direct_prepare")
                    if handoff_payload:
                        await self._worker_voice_agent_register_handoff(handoff_payload)
                transfer_result = await self._worker_voice_agent_begin_transfer({**payload, "current_owner": "vps", "requested_owner": "worker"})
                transfer = transfer_result.get("transfer") if isinstance(transfer_result, dict) else {}
                owner = str((transfer or {}).get("voice_owner") or (transfer or {}).get("current_owner") or "").lower()
                if owner != "worker":
                    raise RuntimeError(f"transferência não concedeu posse ao worker: owner={owner or 'desconhecido'}")
                await self._disconnect_vps_voice_before_worker_direct_tts(guild, item)
            else:
                # Sem conexão local ativa, o Music Agent pode assumir a voz direto pelo seu gateway interno.
                with contextlib.suppress(Exception):
                    await self._request_worker_voice_agent_json(
                        task="voice_agent_prepare_transfer",
                        payload={**payload, "current_owner": "none", "requested_owner": "worker", "reason": "sem voice client VPS ativo; worker pode assumir TTS direto"},
                        timeout_seconds=WORKER_VOICE_AGENT_TRANSFER_TIMEOUT_SECONDS,
                    )
            item._tts_remote_active = True
            result = await self._request_worker_voice_agent_json(
                task="voice_agent_play_tts",
                payload=payload,
                timeout_seconds=max(3.0, float(payload.get("timeout_seconds") or WORKER_VOICE_AGENT_DIRECT_TTS_TIMEOUT_SECONDS) + 4.0),
            )
            if not bool(result.get("ok", True)):
                observed = result.get("worker_result", result)
                if (isinstance(observed, dict) and observed.get("ok") is False
                        and observed.get("partial_playback") is True and observed.get("first_frame_observed") is True):
                    partial_result = result
                    raise TTSPlaybackError("stream_incomplete")
                raise RuntimeError(str(result.get("error") or "worker retornou ok=false no TTS direto"))
            registrar_reproducao_tts(getattr(self, "bot", None), item, result,
                                     worker_sintetiza=not payload.get("audio_b64"))
            if prebuilt_path:
                with contextlib.suppress(Exception):
                    os.remove(prebuilt_path)
            item._tts_remote_active = False
            elapsed_ms = max(0.0, (time.monotonic() - started) * 1000.0)
            self._record_worker_voice_session_metric("direct_tts_ok")
            logger.info(
                "[worker_voice_agent] TTS direto worker→Discord ok | guild=%s channel=%s engine=%s elapsed=%.1fms",
                guild.id,
                item.channel_id,
                result.get("engine") or item.engine,
                elapsed_ms,
            )
            playback_ms = float(result.get("playback_ms") or result.get("worker_result", {}).get("playback_ms") or elapsed_ms)
            return {
                "ok": True,
                "worker_voice_direct_tts": True,
                "source_setup_ms": 0.0,
                "play_call_ms": 0.0,
                "playback_ms": playback_ms,
                "playback_started_at": started,
                "first_frame_observed": False,
                "worker_first_frame_observed": bool(result.get('first_frame_observed') or (result.get('worker_result') or {}).get('first_frame_observed')),
                "worker_first_frame_ms": result.get('first_frame_ms', (result.get('worker_result') or {}).get('first_frame_ms')),
                "worker_result": result,
            }
        except Exception as exc:
            with contextlib.suppress(Exception):
                if 'prebuilt_path' in locals() and prebuilt_path:
                    os.remove(prebuilt_path)
            self._record_worker_voice_session_metric("direct_tts_failed")
            self._worker_voice_direct_tts_disabled_untils()[int(guild.id)] = time.monotonic() + WORKER_VOICE_AGENT_DIRECT_TTS_FAILURE_COOLDOWN_SECONDS
            await self._worker_voice_agent_release_transfer(payload, reason=f"direct_tts_failed:{type(exc).__name__}")
            if partial_result is not None:
                item._tts_remote_active = False
                logger.warning("[worker_voice_agent] TTS direto interrompido após primeiro frame | guild=%s channel=%s",
                               guild.id, item.channel_id)
                # A confirmação de reprodução parcial encerra o item na fila.
                # Retornar None faria a VPS repetir a fala desde o começo.
                return {"ok": False, "worker_result": partial_result}
            logger.warning(
                "[worker_voice_agent] TTS direto worker falhou; fallback VPS normal | guild=%s channel=%s erro=%s",
                guild.id,
                item.channel_id,
                exc,
            )
            return None

    def _worker_tts_cache_payload_base(self, item: QueueItem, key: str) -> dict[str, Any]:
        engine = str(item.engine or "gtts").strip().lower() or "gtts"
        payload: dict[str, Any] = {
            "cache_key": key,
            "engine": engine,
            "text_length": len(str(item.text or "")),
            "max_audio_bytes": TTS_TURBO_WORKER_CACHE_MAX_AUDIO_MB * 1024 * 1024,
        }
        if engine == "piper":
            payload["model_name"] = TTS_PIPER_MODEL_NAME
        return payload

    def _path_audio_format(self, path: str) -> str:
        suffix = os.path.splitext(str(path or ""))[1].lower().replace(".", "")
        if suffix in {"wav", "wave"}:
            return "wav"
        if suffix in {"ogg", "opus"}:
            return "ogg"
        return "mp3"

    def _audio_file_should_use_opus_source(self, path: str) -> bool:
        return bool(TTS_OPUS_PLAYBACK_ENABLED and self._path_audio_format(path) == "ogg" and getattr(discord, "FFmpegOpusAudio", None) is not None)

    def _tts_ffmpeg_before_options(self, path: str) -> str:
        options = str(TTS_FFMPEG_BEFORE_OPTIONS or "").strip()
        handle = self._edge_stream_handle_for_path(path)
        if handle is not None and handle.engine == "piper":
            rate = getattr(getattr(handle, "shared_job", None), "piper_pcm_rate", 0)
            if rate and not re.search(r"(?:^|\s)-(?:f|skip_initial_bytes)(?:\s|$)", options):
                # Keep the WAV header in replay/cache. Only the live decoder skips it.
                options += f" -f s16le -ar {rate} -ac 1 -skip_initial_bytes 44"
                if "-probesize" not in options:
                    options += " -probesize 32"
                if "-analyzeduration" not in options:
                    options += " -analyzeduration 1"
                return options.strip()
        if (
            TTS_EDGE_FFMPEG_MP3_INPUT_HINT_ENABLED
            and handle is not None
            and handle.engine in {"edge", "gtts"}
            and re.search(r"(?:^|\s)-f\s+mp3(?:\s|$)", options) is None
        ):
            options = f"{options} -f mp3".strip()
        if handle is not None:
            if '-probesize' not in options:
                options += f' -probesize {TTS_STREAM_FFMPEG_PROBESIZE_BYTES}'
            if '-analyzeduration' not in options:
                options += ' -analyzeduration 0'
        return options

    def _tts_effect_filter(self, item: QueueItem | None) -> str:
        if item is None:
            return ""
        return filtros_tts(
            # Se a síntese precisou cair para outra engine, a elegibilidade do
            # DSP acompanha a engine que realmente gerou o áudio. Isso impede
            # um fallback ATTS/Piper de receber os efeitos pessoais de TTS.
            engine=getattr(item, "_tts_actual_engine", "") or getattr(item, "engine", ""),
            nightcore_level=getattr(item, "advanced_nightcore_level", 0),
            slowed_level=getattr(item, "advanced_slowed_level", 0),
            reverb_level=getattr(item, "advanced_reverb_level", 0),
        )

    def _tts_effect_timing(self, item: QueueItem | None) -> tuple[float, float]:
        if item is None or str(getattr(item, '_tts_actual_engine', '') or item.engine).lower() not in TTS_EFFECT_ENGINES:
            return 1.0, 0.0
        night, slow, reverb = normalizar_efeitos_tts(
            item.advanced_nightcore_level, item.advanced_slowed_level, item.advanced_reverb_level)
        return (TTS_NIGHTCORE_MULTIPLIERS[night] if night else TTS_SLOWED_MULTIPLIERS[slow],
                .25 if reverb else 0.0)

    def _tts_ffmpeg_options_for_item(self, item: QueueItem | None) -> tuple[str, str]:
        return compose_audio_filters(TTS_FFMPEG_OPTIONS, self._tts_effect_filter(item))

    def _make_discord_tts_source_for_item(self, path: str, item: QueueItem | None) -> tuple[Any, str]:
        cd_handle = getattr(self, '_cd_stream_for_path', lambda _: None)(path)
        if cd_handle is not None:
            effect_filter = self._tts_effect_filter(item)
            if effect_filter:
                from .pcm_effects import filtered_pcm_source
                return filtered_pcm_source(cd_handle.buffer, _DiscordAudioSourceBase, effect_filter), 'cd_pcm_effects'
            return cd_handle.buffer.as_audio_source(_DiscordAudioSourceBase), 'cd_pcm_ram'
        factory = self._make_discord_tts_source
        try:
            return factory(path, item=item)
        except TypeError as exc:
            # Mantém compatibilidade com probes/subclasses legados que ainda
            # implementam _make_discord_tts_source(path) sem o kwarg novo.
            if "unexpected keyword argument 'item'" not in str(exc):
                raise
            return factory(path)

    def _make_discord_tts_source(self, path: str, *, item: QueueItem | None = None) -> tuple[Any, str]:
        ffmpeg_options, effect_filter = self._tts_ffmpeg_options_for_item(item)
        before_options = self._tts_ffmpeg_before_options(path)
        from .source_rust import uses_native_source, NativePCMSource
        stream_handle = self._edge_stream_handle_for_path(path)
        if uses_native_source(stream_handle):
            opus = getattr(discord, "opus", None)
            is_loaded = getattr(opus, "is_loaded", None)
            if callable(is_loaded) and not is_loaded():
                # Match discord.py's lazy discovery before accepting PCM.
                encoder = opus.Encoder()
                del encoder
            source = NativePCMSource(stream_handle.shared_job.buffer,
                                     before_options=before_options, options=ffmpeg_options)
            stream_handle._native_source = source
            return source, "rust_ffmpeg_pcm"
        if bool(getattr(config, 'TTS_PREPARED_OPUS_CACHE_ENABLED', True)) and os.path.dirname(os.path.abspath(path)) == os.path.abspath(_CACHE_DIR):
            cache = getattr(self, '_tts_prepared_opus', None)
            if cache is None:
                cache = self._tts_prepared_opus = PreparedOpusCache(max_bytes=int(getattr(config, 'TTS_PREPARED_OPUS_CACHE_MAX_BYTES', 8 * 1024 * 1024)))
            with contextlib.suppress(OSError):
                key = cache.key(path, ffmpeg_options, before_options=before_options)
                source = cache.get(key)
                if source is not None:
                    return source, 'prepared_opus'
                if cache.repeated(key) and callable(getattr(discord, 'FFmpegOpusAudio', None)):
                    def idle():
                        if getattr(self, '_tts_shutting_down', False):
                            return False
                        return not any(
                            getattr(state, 'active_item', None) is not None or not state.queue.empty()
                            for state in getattr(self, 'guild_states', {}).values()
                        )
                    self._schedule_tts_background(cache.prepare(key, path, ffmpeg_options, idle=idle, before_options=before_options))
        if self._audio_file_should_use_opus_source(path):
            opus_cls = getattr(discord, "FFmpegOpusAudio", None)
            if opus_cls is not None:
                if TTS_OPUS_PLAYBACK_COPY_CODEC and not effect_filter:
                    try:
                        return opus_cls(
                            path,
                            before_options=before_options,
                            options=ffmpeg_options,
                            codec="copy",
                        ), "ffmpeg_opus_copy"
                    except TypeError:
                        # Older discord.py builds may not accept codec=. Fall through.
                        pass
                    except Exception as exc:
                        logger.debug("[tts_voice] FFmpegOpusAudio codec=copy indisponível; tentando opus normal | path=%s erro=%s", path, exc)
                try:
                    return opus_cls(
                        path,
                        before_options=before_options,
                        options=ffmpeg_options,
                    ), "ffmpeg_opus"
                except Exception as exc:
                    logger.debug("[tts_voice] FFmpegOpusAudio falhou; usando PCM fallback | path=%s erro=%s", path, exc)
        opus = getattr(discord, "opus", None)
        is_loaded = getattr(opus, "is_loaded", None)
        if callable(is_loaded) and not is_loaded():
            try:
                # Preserve a descoberta automática feita pelo discord.py.
                # Faça isso antes de ler/pré-consumir um FIFO progressivo.
                encoder = opus.Encoder()
                del encoder
            except Exception as exc:
                if type(exc).__name__ != "OpusNotLoaded":
                    raise
                opus_cls = getattr(discord, "FFmpegOpusAudio", None)
                if not callable(opus_cls):
                    raise TTSPlaybackError("audio_source_failed") from exc
                # Sem codec explícito, FFmpegOpusAudio transcodifica em libopus.
                # Passar "opus"/"libopus" ativa COPY no discord.py; isso só
                # serve para entrada já Opus e deixaria MP3/WAV sem áudio.
                return opus_cls(
                    path, before_options=before_options,
                    options=ffmpeg_options,
                ), "ffmpeg_opus_fallback"
        return discord.FFmpegPCMAudio(
            path,
            before_options=before_options,
            options=ffmpeg_options,
        ), "ffmpeg_pcm"

    async def _try_get_worker_turbo_cache_path(self, item: QueueItem) -> str | None:
        # The generic cache endpoint does not confirm score/effect identity.
        # Performance requests use the synthesis endpoint's verified cache.
        if _ttv_performance_payload(item):
            self._record_worker_cache_lookup("skip")
            return None
        if not TTS_TURBO_WORKER_CACHE_ENABLED or getattr(item, "_tts_music_worker_unavailable", False):
            return None
        if not PHONE_WORKER_ENABLED or not PHONE_WORKER_HOST or not PHONE_WORKER_TOKEN:
            return None
        # Quando o TTS Agent está ativo e saudável, o cache remoto é consultado
        # dentro do próprio pedido de síntese. Evita uma ida HTTP extra
        # cache_lookup -> miss -> synthesize antes de toda primeira fala.
        if TTS_WORKER_AGENT_ENABLED and self._tts_agent_route_available():
            self._record_worker_cache_lookup("skip")
            if TTS_DEBUG_LOGS:
                self._log_debug(
                    f"[tts_worker_cache] lookup separado pulado; TTS Agent fará cache inline | guild={item.guild_id} engine={item.engine}"
                )
            return None
        if TTS_WORKER_AGENT_ENABLED and not self._tts_agent_route_available():
            self._record_worker_cache_lookup("skip")
            return None
        key = self._cache_key(item)
        recent_negative = self._worker_cache_recent_negative_status(key)
        if recent_negative:
            self._record_worker_cache_lookup("skip")
            if TTS_DEBUG_LOGS:
                self._log_debug(
                    f"[tts_worker_cache] consulta pulada por índice negativo | guild={item.guild_id} engine={item.engine} key={key[:10]} status={recent_negative}"
                )
            return None
        payload = self._worker_tts_cache_payload_base(item, key)
        try:
            data = await self._request_phone_worker_json(
                task="tts_cache_lookup",
                payload=payload,
                timeout_seconds=TTS_TURBO_WORKER_CACHE_LOOKUP_TIMEOUT_SECONDS,
                max_audio_mb=TTS_TURBO_WORKER_CACHE_MAX_AUDIO_MB,
                raise_on_worker_error=False,
            )
            if not bool(data.get("cache_hit")):
                self._mark_worker_cache_index(key, "miss", meta={"engine": item.engine})
                self._record_worker_cache_lookup("miss")
                if TTS_DEBUG_LOGS:
                    self._log_debug(
                        f"[tts_worker_cache] miss | guild={item.guild_id} engine={item.engine} key={key[:10]} total={data.get('total_ms')}ms erro={data.get('error')}"
                    )
                return None
            data = await asyncio.to_thread(
                self._decode_worker_audio_payload,
                data,
                max_audio_mb=TTS_TURBO_WORKER_CACHE_MAX_AUDIO_MB,
            )
            suffix = ".wav" if data.get("audio_format") == "wav" else (".ogg" if data.get("audio_format") == "ogg" else ".mp3")
            path = self._make_runtime_temp_file(suffix=suffix)
            try:
                with open(path, "wb") as handle:
                    handle.write(data["raw_audio"])
                if os.path.getsize(path) <= 0:
                    raise RuntimeError("worker cache retornou áudio vazio")
                self._record_cache_hit(item.engine)
                self._record_worker_cache_lookup("hit", total_ms=float(data.get("total_ms", 0.0) or 0.0))
                self._mark_worker_cache_index(key, "hit", meta={
                    "engine": item.engine,
                    "audio_format": data.get("audio_format"),
                    "size": len(data.get("raw_audio") or b""),
                })
                if TTS_DEBUG_LOGS:
                    self._log_debug(
                        f"[tts_worker_cache] hit | guild={item.guild_id} engine={item.engine} key={key[:10]} total={data.get('total_ms')}ms read={data.get('cache_read_ms')}ms"
                    )
                return path
            except Exception:
                with contextlib.suppress(Exception):
                    os.remove(path)
                raise
        except Exception as exc:
            self._mark_worker_cache_index(key, "error", ttl=TTS_TURBO_WORKER_CACHE_ERROR_COOLDOWN_SECONDS, meta={"engine": item.engine, "error": str(exc)[:160]})
            self._record_worker_cache_lookup("error")
            if TTS_DEBUG_LOGS:
                self._log_debug(f"[tts_worker_cache] miss/indisponível | guild={item.guild_id} engine={item.engine} erro={exc}")
            return None

    async def _store_worker_turbo_cache(self, item: QueueItem, path: str) -> None:
        if not TTS_TURBO_WORKER_CACHE_ENABLED or not PHONE_WORKER_ENABLED or not PHONE_WORKER_HOST or not PHONE_WORKER_TOKEN:
            return
        max_bytes = TTS_TURBO_WORKER_CACHE_MAX_AUDIO_MB * 1024 * 1024
        try:
            raw_file = open(path, 'rb')
        except OSError:
            return
        try:
            size = os.fstat(raw_file.fileno()).st_size
            if not 0 < size <= max_bytes:
                return
            import fcntl
            fcntl.flock(raw_file, fcntl.LOCK_SH | fcntl.LOCK_NB)
            key = self._cache_key(item)
            base = self._phone_worker_bulk_base_url()
            if not base:
                return
            timeout = aiohttp.ClientTimeout(total=TTS_TURBO_WORKER_CACHE_STORE_TIMEOUT_SECONDS)
            session = await self._get_phone_worker_bulk_http_session()
            headers = {'Authorization': f'Bearer {PHONE_WORKER_TOKEN}'}
            if int(self._tts_agent_route_state().get('cache_binary_protocol') or 0) >= 2:
                def digest_file():
                    digest = hashlib.sha256()
                    while chunk := raw_file.read(65536):
                        digest.update(chunk)
                    raw_file.seek(0)
                    return digest.hexdigest()
                digest = await asyncio.to_thread(digest_file)
                headers.update({'Content-Type': 'application/octet-stream', 'Content-Length': str(size),
                    'X-Core-Cache-Key': key, 'X-Core-Audio-Format': self._path_audio_format(path), 'X-Core-Sha256': digest})
                async with session.post(f'{base}/tts-agent/cache.raw', headers=headers, data=raw_file, timeout=timeout) as response:
                    if not 200 <= response.status < 300:
                        raise RuntimeError(f'cache binary HTTP {response.status}')
                    await response.read()
            else:
                raw = await asyncio.to_thread(raw_file.read)
                payload = self._worker_tts_cache_payload_base(item, key)
                payload.update({'task': 'tts_cache_store', 'audio_format': self._path_audio_format(path),
                    'sha256': hashlib.sha256(raw).hexdigest(), 'data_b64': base64.b64encode(raw).decode('ascii')})
                async with session.post(f'{base}/task', headers=headers, json=payload, timeout=timeout) as response:
                    if not 200 <= response.status < 300:
                        raise RuntimeError(f'cache store HTTP {response.status}')
                    await response.read()
            self._mark_worker_cache_index(key, 'hit', meta={'engine': item.engine, 'size': size, 'source': 'store'})
            self._record_worker_cache_store(True)
        except Exception as error:
            self._record_worker_cache_store(False)
            if TTS_DEBUG_LOGS:
                self._log_debug(f'[tts_worker_cache] store falhou: {error}')
        finally:
            raw_file.close()

    async def _store_worker_turbo_cache_limited(self, item: QueueItem, path: str) -> None:
        async with self._get_worker_cache_store_semaphore():
            await self._store_worker_turbo_cache(item, path)

    def _schedule_worker_turbo_cache_store(self, item: QueueItem, path: str) -> None:
        if not TTS_TURBO_WORKER_CACHE_STORE_BACKGROUND:
            return
        if not TTS_TURBO_WORKER_CACHE_ENABLED:
            return
        if not PHONE_WORKER_ENABLED or not PHONE_WORKER_HOST or not PHONE_WORKER_TOKEN:
            return
        tasks = self._get_worker_cache_store_tasks()
        if len(tasks) >= TTS_TURBO_WORKER_CACHE_STORE_MAX_PENDING:
            if TTS_DEBUG_LOGS:
                self._log_debug(
                    f"[tts_worker_cache] store descartado por backlog | guild={item.guild_id} engine={item.engine} pending={len(tasks)}"
                )
            return
        task = asyncio.create_task(self._store_worker_turbo_cache_limited(item, path))
        tasks.add(task)

        def _done(done_task: asyncio.Task) -> None:
            tasks.discard(done_task)
            if not done_task.cancelled():
                with contextlib.suppress(Exception):
                    done_task.exception()

        task.add_done_callback(_done)

    async def _generate_piper_worker_file(self, item: QueueItem) -> str:
        text = str(item.text or "").strip()
        if not text:
            raise RuntimeError("texto vazio para Piper")
        if len(text) > TTS_PIPER_MAX_TEXT_LENGTH:
            raise RuntimeError(f"texto grande demais para Piper experimental ({len(text)}/{TTS_PIPER_MAX_TEXT_LENGTH})")
        payload = {
            "text": text,
            "model_name": TTS_PIPER_MODEL_NAME,
            "speed": str(getattr(item, "piper_speed", "1.0")),
            "pitch_semitones": str(getattr(item, "piper_pitch", "0")),
            "timeout_seconds": max(1.0, TTS_PIPER_WORKER_TIMEOUT_SECONDS - 0.5),
        }
        data = await self._request_phone_worker_tts_audio(
            task="tts_synthesize_piper",
            payload=payload,
            timeout_seconds=TTS_PIPER_WORKER_TIMEOUT_SECONDS,
            max_audio_mb=TTS_PIPER_MAX_AUDIO_MB,
        )
        suffix = ".wav" if data.get("audio_format") == "wav" else ".mp3"
        path = self._make_runtime_temp_file(suffix=suffix)
        try:
            with open(path, "wb") as handle:
                handle.write(data["raw_audio"])
            if os.path.getsize(path) <= 0:
                raise RuntimeError("Piper retornou áudio vazio")
            item._tts_worker_cache_hit = bool(data.get("cache_hit"))
            logs = data.get("logs") if isinstance(data.get("logs"), list) else []
            if logs:
                if TTS_DEBUG_LOGS:
                    self._log_debug("[tts_piper] " + " | ".join(self._short_tts_benchmark_text(x, limit=120) for x in logs[:3]))
            return path
        except Exception:
            with contextlib.suppress(Exception):
                os.remove(path)
            raise

    async def _generate_piper_fallback_file(self, item: QueueItem) -> str:
        engine = str(getattr(item, 'piper_fallback_engine', 'gtts') or 'gtts').lower()
        engine = 'edge' if engine == 'edge' else 'gtts'
        fallback = replace(item, engine=engine,
            voice=str(getattr(item, 'piper_fallback_voice', '') or item.voice or 'pt-BR-FranciscaNeural'),
            rate=str(getattr(item, 'piper_fallback_rate', '') or item.rate or '+0%'),
            pitch=str(getattr(item, 'piper_fallback_pitch', '') or item.pitch or '+0Hz'),
            language=str(getattr(item, 'piper_fallback_language', '') or item.language or GTTS_DEFAULT_LANGUAGE),
            _cache_key_value=None, _dedup_signature=None)
        self._snapshot_tts_item(fallback)
        item._tts_actual_engine, item._tts_actual_item = engine, fallback
        if engine == 'edge':
            try:
                return await self._run_timed_generation(
                    'edge',
                    lambda: self._generate_edge_file(
                        fallback.text,
                        fallback.voice,
                        fallback.rate,
                        fallback.pitch,
                        foreground=not bool(getattr(item, '_tts_prefetch', False)),
                    ),
                    guild_id=item.guild_id,
                    item=fallback,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "[tts_fallback] Edge fallback falhou | guild=%s erro=%s",
                    item.guild_id,
                    _tts_safe_exception_detail(exc),
                )
                piper = await self._try_edge_piper_file(item)
                if piper is not None:
                    return piper[0]
                fallback = replace(
                    fallback,
                    engine='gtts',
                    voice='',
                    rate='+0%',
                    pitch='+0Hz',
                    _cache_key_value=None,
                    _dedup_signature=None,
                )
                self._snapshot_tts_item(fallback)
                item._tts_actual_engine, item._tts_actual_item = 'gtts', fallback
                return await self._run_timed_generation(
                    'gtts',
                    lambda: self._generate_gtts_file(
                        fallback.text,
                        fallback.language,
                        tld=fallback.tld,
                        foreground=not bool(getattr(item, '_tts_prefetch', False)),
                    ),
                    guild_id=item.guild_id,
                    item=fallback,
                )
        return await self._run_timed_generation(
            'gtts',
            lambda: self._generate_gtts_file(
                fallback.text,
                fallback.language,
                tld=fallback.tld,
                foreground=not bool(getattr(item, '_tts_prefetch', False)),
            ),
            guild_id=item.guild_id,
            item=fallback,
        )

    def _short_tts_benchmark_text(self, value: Any, *, limit: int = 180) -> str:
        text = str(value or "").replace("`", "'").replace("\r", " ").replace("\n", " ").strip()
        text = " ".join(text.split())
        if len(text) > limit:
            return text[: max(0, limit - 1)] + "…"
        return text

    def _format_tts_benchmark_ms(self, value: Any) -> str:
        try:
            numeric = float(value)
        except Exception:
            return "—"
        return f"{numeric:.0f} ms" if numeric >= 10 else f"{numeric:.1f} ms"

    def _format_tts_benchmark_delta(self, local_ms: Any, worker_ms: Any) -> str:
        try:
            local = float(local_ms)
            worker = float(worker_ms)
        except Exception:
            return "sem cálculo"
        delta = local - worker
        pct = (delta / local * 100.0) if local > 0 else 0.0
        if delta > 0:
            return f"worker ganhou por {delta:.0f} ms ({pct:.1f}%)"
        if delta < 0:
            return f"VPS ganhou por {abs(delta):.0f} ms ({abs(pct):.1f}%)"
        return "empate técnico"

    def _should_run_tts_turbo_benchmark(self, message: discord.Message, active_prefix: str) -> bool:
        if not TTS_TURBO_BENCHMARK_ENABLED:
            return False
        guild = getattr(message, "guild", None)
        if guild is None or int(getattr(guild, "id", 0) or 0) != TTS_TURBO_BENCHMARK_GUILD_ID:
            return False
        content = str(getattr(message, "content", "") or "")
        prefix = str(active_prefix or "")
        if not prefix or not content.startswith(prefix):
            return False
        spoken = content[len(prefix):].strip().lower()
        return spoken == TTS_TURBO_BENCHMARK_TRIGGER_TEXT

    def _build_tts_benchmark_item(self, base_item: QueueItem, engine: str, resolved: dict[str, Any] | None, *, text: str) -> QueueItem:
        resolved = dict(resolved or {})
        engine = str(engine or "gtts").strip().lower()
        if engine == "edge":
            voice = str(resolved.get("voice") or base_item.voice or "pt-BR-FranciscaNeural")
            language = str(resolved.get("language") or base_item.language or GTTS_DEFAULT_LANGUAGE)
            rate = str(resolved.get("rate") or base_item.rate or "+0%")
            pitch = str(resolved.get("pitch") or base_item.pitch or "+0Hz")
        elif engine == "piper":
            voice = ""
            language = str(resolved.get("language") or base_item.language or GTTS_DEFAULT_LANGUAGE)
            rate = "+0%"
            pitch = "+0Hz"
        elif engine == "android_native":
            voice = str(resolved.get("android_voice") or "")
            language = str(resolved.get("android_language") or base_item.language or "pt-BR")
            rate = str(resolved.get("android_rate") or base_item.rate or "1.0")
            pitch = str(resolved.get("android_pitch") or base_item.pitch or "1.0")
        else:
            engine = "gtts"
            voice = ""
            language = str(resolved.get("language") or base_item.language or GTTS_DEFAULT_LANGUAGE)
            rate = "+0%"
            pitch = "+0Hz"
        return QueueItem(
            guild_id=base_item.guild_id,
            channel_id=base_item.channel_id,
            author_id=base_item.author_id,
            text=text,
            engine=engine,
            voice=voice,
            language=language,
            rate=rate,
            pitch=pitch,
            piper_model=TTS_PIPER_MODEL_NAME,
        )

    async def _tts_benchmark_local_engine(self, item: QueueItem) -> dict[str, Any]:
        engine = str(item.engine or "gtts").strip().lower()
        started = time.monotonic()
        path = ""
        try:
            if engine == "piper":
                raise RuntimeError("Piper experimental roda apenas no phone-worker turbo")
            if engine == "android_native":
                raise RuntimeError("Android TTS nativo roda apenas no APK/phone-worker")
            if engine == "edge":
                path = await self._generate_edge_file(item.text, item.voice, item.rate, item.pitch)
            else:
                engine = "gtts"
                path = await self._generate_gtts_file(item.text, item.language)
            elapsed_ms = (time.monotonic() - started) * 1000.0
            size = os.path.getsize(path) if path and os.path.exists(path) else 0
            if size <= 0:
                raise RuntimeError("engine gerou áudio vazio (0 B)")
            sha256 = ""
            if path and os.path.exists(path):
                def _hash_file(target: str) -> str:
                    digest = hashlib.sha256()
                    with open(target, "rb") as handle:
                        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                            digest.update(chunk)
                    return digest.hexdigest()
                sha256 = await asyncio.to_thread(_hash_file, path)
            return {
                "ok": True,
                "engine": engine,
                "elapsed_ms": round(elapsed_ms, 2),
                "size": int(size),
                "sha256": sha256,
                "logs": [f"VPS gerou {size} bytes em {elapsed_ms:.1f} ms"],
            }
        except Exception as exc:
            elapsed_ms = (time.monotonic() - started) * 1000.0
            return {
                "ok": False,
                "engine": engine,
                "elapsed_ms": round(elapsed_ms, 2),
                "error": self._short_tts_benchmark_text(f"{type(exc).__name__}: {exc}", limit=220),
                "logs": [f"VPS falhou após {elapsed_ms:.1f} ms"],
            }
        finally:
            if path:
                with contextlib.suppress(Exception):
                    os.remove(path)

    async def _tts_benchmark_worker_engine_once(self, item: QueueItem, *, cache_mode: str | None = None) -> dict[str, Any]:
        engine = str(item.engine or "gtts").strip().lower()
        base = self._phone_worker_tts_benchmark_base_url()
        if not base:
            return {
                "ok": False,
                "engine": engine,
                "error": "PHONE_WORKER_ENABLED/HOST/TOKEN não configurado",
                "logs": ["worker indisponível na config da VPS"],
            }
        payload = {
            "task": "tts_synthesize_benchmark",
            "engine": engine,
            "text": item.text,
            "voice": item.voice,
            "language": item.language,
            "rate": item.rate,
            "pitch": item.pitch,
            "model_name": TTS_PIPER_MODEL_NAME,
            "timeout_seconds": int(max(2.0, TTS_TURBO_BENCHMARK_TIMEOUT_SECONDS - 1.0)),
            "max_audio_bytes": TTS_TURBO_BENCHMARK_MAX_AUDIO_MB * 1024 * 1024,
        }
        if cache_mode:
            payload["cache_mode"] = cache_mode
        headers = {
            "Authorization": f"Bearer {PHONE_WORKER_TOKEN}",
            "Content-Type": "application/json",
        }
        started = time.monotonic()
        try:
            timeout = aiohttp.ClientTimeout(total=TTS_TURBO_BENCHMARK_TIMEOUT_SECONDS)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(f"{base}/task", headers=headers, json=payload) as response:
                    response_text = await response.text()
                    if response.status < 200 or response.status >= 300:
                        raise RuntimeError(f"HTTP {response.status}: {response_text[:260]}")
                    data = json.loads(response_text or "{}")
            if isinstance(data, dict) and data.get("ok") is False:
                total_ms = (time.monotonic() - started) * 1000.0
                logs = data.get("logs") if isinstance(data.get("logs"), list) else []
                clean_logs = [self._short_tts_benchmark_text(line, limit=160) for line in logs[:5]]
                clean_logs.append(f"VPS recebeu resposta sem áudio; total real {total_ms:.1f} ms")
                return {
                    "ok": False,
                    "engine": engine,
                    "total_ms": round(total_ms, 2),
                    "worker_total_ms": data.get("worker_total_ms"),
                    "worker_synth_ms": data.get("worker_synth_ms"),
                    "size": int(data.get("size") or 0),
                    "error": self._short_tts_benchmark_text(str(data.get("error") or "worker retornou ok=false"), limit=260),
                    "worker_profile": data.get("worker_profile"),
                    "worker_version": data.get("worker_version"),
                    "audio_format": data.get("audio_format"),
                    "cache_hit": bool(data.get("cache_hit")),
                    "cache_exists_before": bool(data.get("cache_exists_before")),
                    "cache_mode": data.get("cache_mode"),
                    "cache_key": data.get("cache_key"),
                    "cache_file": data.get("cache_file"),
                    "cache_read_ms": data.get("cache_read_ms"),
                    "cache_stored": bool(data.get("cache_stored")),
                    "logs": clean_logs,
                }
            out_b64 = str(data.get("data_b64") or "")
            if not out_b64:
                raise RuntimeError("worker não retornou data_b64")
            raw = base64.b64decode(out_b64.encode("ascii"), validate=True)
            if not raw:
                raise RuntimeError("worker retornou áudio vazio")
            max_audio_bytes = TTS_TURBO_BENCHMARK_MAX_AUDIO_MB * 1024 * 1024
            if len(raw) > max_audio_bytes:
                raise RuntimeError(f"worker retornou áudio grande demais: {len(raw)} bytes")
            expected_hash = str(data.get("sha256") or "")
            actual_hash = hashlib.sha256(raw).hexdigest()
            if expected_hash and expected_hash != actual_hash:
                raise RuntimeError("sha256 do áudio retornado não confere")

            def _write_and_stat(content: bytes) -> int:
                suffix = ".wav" if data.get("audio_format") == "wav" else ".mp3"
                path = self._make_runtime_temp_file(suffix=suffix)
                try:
                    with open(path, "wb") as handle:
                        handle.write(content)
                    return os.path.getsize(path)
                finally:
                    with contextlib.suppress(Exception):
                        os.remove(path)

            saved_size = await asyncio.to_thread(_write_and_stat, raw)
            if saved_size <= 0:
                raise RuntimeError("worker retornou áudio vazio após salvar temp")
            total_ms = (time.monotonic() - started) * 1000.0
            logs = data.get("logs") if isinstance(data.get("logs"), list) else []
            clean_logs = [self._short_tts_benchmark_text(line, limit=160) for line in logs[:4]]
            clean_logs.append(f"VPS validou/salvou temp {saved_size} bytes; total real {total_ms:.1f} ms")
            return {
                "ok": True,
                "engine": engine,
                "total_ms": round(total_ms, 2),
                "worker_synth_ms": data.get("worker_synth_ms"),
                "size": int(saved_size),
                "sha256": actual_hash,
                "worker_profile": data.get("worker_profile"),
                "worker_version": data.get("worker_version"),
                "audio_format": data.get("audio_format"),
                "cache_hit": bool(data.get("cache_hit")),
                "cache_exists_before": bool(data.get("cache_exists_before")),
                "cache_mode": data.get("cache_mode"),
                "cache_key": data.get("cache_key"),
                "cache_file": data.get("cache_file"),
                "cache_read_ms": data.get("cache_read_ms"),
                "cache_stored": bool(data.get("cache_stored")),
                "logs": clean_logs,
            }
        except Exception as exc:
            total_ms = (time.monotonic() - started) * 1000.0
            return {
                "ok": False,
                "engine": engine,
                "total_ms": round(total_ms, 2),
                "error": self._short_tts_benchmark_text(f"{type(exc).__name__}: {exc}", limit=260),
                "logs": [f"worker falhou após {total_ms:.1f} ms"],
            }

    async def _tts_benchmark_worker_engine(self, item: QueueItem) -> dict[str, Any]:
        engine = str(item.engine or "gtts").strip().lower()
        if engine != "piper":
            return await self._tts_benchmark_worker_engine_once(item)

        miss = await self._tts_benchmark_worker_engine_once(item, cache_mode="refresh")
        hit = await self._tts_benchmark_worker_engine_once(item, cache_mode="cache_only")
        if not miss.get("ok"):
            return miss
        hit_is_real = bool(hit.get("ok")) and bool(hit.get("cache_hit"))
        if not hit_is_real:
            combined = dict(miss)
            combined["piper_cache_miss"] = miss
            combined["piper_cache_hit"] = hit
            combined["piper_cache_hit_real"] = False
            reason = hit.get("error") or "segunda chamada não retornou cache_hit=true"
            combined["logs"] = list(miss.get("logs") or [])[:4] + ["cache hit inválido: " + str(reason)] + list(hit.get("logs") or [])[:3]
            return combined
        combined = dict(hit)
        combined["piper_cache_miss"] = miss
        combined["piper_cache_hit"] = hit
        combined["piper_cache_hit_real"] = True
        combined["worker_synth_ms"] = miss.get("worker_synth_ms")
        combined["total_ms"] = hit.get("total_ms")
        logs = []
        logs.extend(list(miss.get("logs") or [])[:3])
        logs.extend(list(hit.get("logs") or [])[:4])
        combined["logs"] = logs[:7]
        return combined

    def _format_tts_benchmark_engine_block(self, engine: str, local: dict[str, Any], worker: dict[str, Any]) -> list[str]:
        local_ok = bool(local.get("ok"))
        worker_ok = bool(worker.get("ok"))
        local_ms = local.get("elapsed_ms")
        worker_total_ms = worker.get("total_ms")
        worker_synth_ms = worker.get("worker_synth_ms")
        if engine == "piper":
            miss = worker.get("piper_cache_miss") if isinstance(worker.get("piper_cache_miss"), dict) else None
            hit = worker.get("piper_cache_hit") if isinstance(worker.get("piper_cache_hit"), dict) else None
            hit_real = bool(worker.get("piper_cache_hit_real")) or (bool(hit and hit.get("ok")) and bool(hit and hit.get("cache_hit")))
            if hit_real:
                title = "Piper funcional · cache hit real"
            elif worker_ok and hit is not None:
                title = "Piper funcional, mas cache hit falhou"
            elif worker_ok:
                title = "Piper funcional, mas cache hit não foi medido"
            else:
                title = "Piper falhou no worker"
            lines = [f"**piper** — {title}"]
            lines.append("VPS: indisponível · Piper experimental roda apenas no phone-worker turbo")
            if worker_ok:
                miss_total = miss.get("total_ms") if miss else worker.get("total_ms")
                miss_synth = miss.get("worker_synth_ms") if miss else worker.get("worker_synth_ms")
                miss_size = int((miss or worker).get("size") or 0)
                lines.append(
                    f"Worker geração/miss: ok · total {self._format_tts_benchmark_ms(miss_total)}"
                    + (f" · synth {self._format_tts_benchmark_ms(miss_synth)}" if miss_synth is not None else "")
                    + f" · {miss_size} B"
                )
                if hit is not None:
                    hit_total = hit.get("total_ms")
                    hit_read = hit.get("cache_read_ms")
                    hit_size = int(hit.get("size") or 0)
                    if hit_real:
                        lines.append(
                            f"Worker cache hit: ok · total {self._format_tts_benchmark_ms(hit_total)}"
                            + (f" · read {self._format_tts_benchmark_ms(hit_read)}" if hit_read is not None else "")
                            + f" · {hit_size} B"
                            + (f" · key `{hit.get('cache_key')}`" if hit.get("cache_key") else "")
                        )
                    else:
                        lines.append(
                            f"Worker cache hit: falhou/ inválido · total {self._format_tts_benchmark_ms(hit_total)}"
                            + f" · {hit.get('error') or 'cache_hit não confirmado'}"
                            + (f" · key `{hit.get('cache_key')}`" if hit.get("cache_key") else "")
                        )
            else:
                lines.append(f"Worker: falhou · total {self._format_tts_benchmark_ms(worker_total_ms)} · {worker.get('error') or 'erro sem detalhe'}")
            logs: list[str] = []
            for source, data in (("Worker", worker),):
                raw_logs = data.get("logs") if isinstance(data.get("logs"), list) else []
                for entry in raw_logs[:6]:
                    logs.append(f"{source}: {self._short_tts_benchmark_text(entry, limit=120)}")
            if logs:
                lines.append("Logs curtas: " + " | ".join(logs[:6]))
            return lines

        if local_ok and worker_ok:
            winner = self._format_tts_benchmark_delta(local_ms, worker_total_ms)
        elif local_ok:
            winner = "só VPS funcionou"
        elif worker_ok:
            winner = "só worker funcionou"
        else:
            winner = "ambos falharam"
        display_engine = "ATTS" if engine == "android_native" else engine
        lines = [f"**{display_engine}** — {winner}"]
        lines.append(
            f"VPS: {'ok' if local_ok else 'falhou'} · {self._format_tts_benchmark_ms(local_ms)}"
            + (f" · {int(local.get('size') or 0)} B" if local_ok else f" · {local.get('error') or 'erro sem detalhe'}")
        )
        lines.append(
            f"Worker: {'ok' if worker_ok else 'falhou'} · total {self._format_tts_benchmark_ms(worker_total_ms)}"
            + (f" · synth {self._format_tts_benchmark_ms(worker_synth_ms)} · {int(worker.get('size') or 0)} B" if worker_ok else f" · {worker.get('error') or 'erro sem detalhe'}")
        )
        logs: list[str] = []
        for source, data in (("VPS", local), ("Worker", worker)):
            raw_logs = data.get("logs") if isinstance(data.get("logs"), list) else []
            for entry in raw_logs[:2]:
                logs.append(f"{source}: {self._short_tts_benchmark_text(entry, limit=120)}")
        if logs:
            lines.append("Logs curtas: " + " | ".join(logs[:4]))
        return lines

    async def _send_tts_turbo_benchmark_report(self, channel: Any, base_item: QueueItem, resolved: dict[str, Any] | None) -> None:
        benchmark_text = TTS_TURBO_BENCHMARK_TRIGGER_TEXT
        engines = ("android_native", "edge", "gtts")
        started = time.monotonic()
        results: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        worker_meta: dict[str, Any] = {}
        for engine in engines:
            item = self._build_tts_benchmark_item(base_item, engine, resolved, text=benchmark_text)
            local_task = asyncio.create_task(self._tts_benchmark_local_engine(item))
            worker_task = asyncio.create_task(self._tts_benchmark_worker_engine(item))
            local, worker = await asyncio.gather(local_task, worker_task)
            if worker.get("worker_profile") or worker.get("worker_version"):
                worker_meta = worker
            results.append((engine, local, worker))

        total_ms = (time.monotonic() - started) * 1000.0
        good_comparisons = 0
        worker_wins = 0
        local_wins = 0
        best_saving_ms = 0.0
        for _, local, worker in results:
            if local.get("ok") and worker.get("ok"):
                good_comparisons += 1
                try:
                    delta = float(local.get("elapsed_ms") or 0.0) - float(worker.get("total_ms") or 0.0)
                except Exception:
                    delta = 0.0
                if delta > 0:
                    worker_wins += 1
                    best_saving_ms = max(best_saving_ms, delta)
                elif delta < 0:
                    local_wins += 1
        piper_hit_ms = None
        piper_miss_ms = None
        piper_hit_real = False
        piper_cache_error = ""

        if good_comparisons <= 0:
            verdict = "não deu para comparar com segurança: nenhuma engine teve os dois lados ok."
        elif worker_wins >= 2:
            verdict = f"worker turbo parece promissor ({worker_wins}/{good_comparisons} vitórias; melhor ganho {best_saving_ms:.0f} ms)."
        elif worker_wins == 1:
            verdict = "worker turbo ganhou só em uma engine; ainda não dá para usar em TTS real."
        else:
            verdict = "VPS foi igual ou melhor em Edge/gTTS; ATTS deve ser usado quando o worker/APK estiver pronto."
        if piper_miss_ms is not None:
            if piper_hit_real and piper_hit_ms is not None:
                verdict += f" Piper: miss {self._format_tts_benchmark_ms(piper_miss_ms)}; cache hit real {self._format_tts_benchmark_ms(piper_hit_ms)} — recomendado quando cacheado."
            else:
                detail = f" ({self._short_tts_benchmark_text(piper_cache_error, limit=90)})" if piper_cache_error else ""
                verdict += f" Piper: miss {self._format_tts_benchmark_ms(piper_miss_ms)}; cache hit ainda não validado{detail}."

        header = [
            "🧪 **Benchmark TTS Worker Turbo**",
            f"Servidor autorizado: `{TTS_TURBO_BENCHMARK_GUILD_ID}` · texto: `{benchmark_text}` · total: {self._format_tts_benchmark_ms(total_ms)}",
        ]
        if worker_meta:
            header.append(
                f"Worker: perfil `{worker_meta.get('worker_profile') or '?'}` · versão `{worker_meta.get('worker_version') or '?'}`"
            )
        blocks: list[str] = []
        for engine, local, worker in results:
            blocks.append("\n".join(self._format_tts_benchmark_engine_block(engine, local, worker)))
        footer = f"**Resumo:** {verdict}"
        content = "\n".join(header + ["", *blocks, "", footer])
        if len(content) > 1900:
            content = content[:1880] + "\n… relatório cortado para caber na mensagem."
        try:
            await channel.send(content, allowed_mentions=discord.AllowedMentions.none())
        except Exception:
            logger.exception("[tts_benchmark] falha ao enviar relatório no canal")

    def _schedule_tts_turbo_benchmark_if_needed(self, message: discord.Message, active_prefix: str, item: QueueItem, resolved: dict[str, Any] | None) -> bool:
        if not self._should_run_tts_turbo_benchmark(message, active_prefix):
            return False
        channel = getattr(message, "channel", None)
        if channel is None:
            return False
        task = asyncio.create_task(self._send_tts_turbo_benchmark_report(channel, item, resolved))
        task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
        return True

    async def _resolve_or_generate_singleflight_audio(self, state: GuildTTSState, item: QueueItem, *, read_cache: bool, store_in_cache: bool) -> tuple[str, bool]:
        key = self._cache_key(item)
        if read_cache:
            cached = self._try_get_cached_path(state, item)
            if cached:
                self._lease_audio_path(item, cached)
                item._tts_audio_origin = 'cache'
                return cached, False
        prefer_worker, _ = self._tts_agent_should_try_worker(item) if self._tts_agent_route_available() else (False, '')
        use_shared = item.engine in {'edge', 'gtts'} and (not prefer_worker or self._worker_stream_available_for(item))
        if use_shared:
            async def recovered_file(generate):
                path = await generate(item)
                if path is None:
                    return None
                if store_in_cache:
                    path = await self._store_in_cache(state, item, path)
                self._lease_audio_path(item, path)
                return path, not os.path.abspath(path).startswith(os.path.abspath(_CACHE_DIR) + os.sep)

            self._record_cache_miss(item.engine)
            if item.engine == 'edge' and (self._edge_rate_limit_bypass(item) or self._edge_circuit_is_open()):
                self._record_edge_circuit_bypass()
                recovered = await recovered_file(self._try_edge_phone_file)
                if recovered is not None:
                    return recovered
                return await self._resolve_edge_fallback(state, item, allow_stream=False)
            try:
                return await self._shared_job_file(state, item, store_in_cache=store_in_cache)
            except asyncio.CancelledError:
                raise
            except Exception:
                if item.engine != 'edge':
                    raise
                if self._edge_sources_enabled() or self._edge_shared_worker_failed_before_vps(item):
                    recovered = await recovered_file(self._try_edge_vps_file)
                    if recovered is not None:
                        return recovered
                recovered = await recovered_file(self._try_edge_phone_file)
                if recovered is not None:
                    return recovered
                return await self._resolve_edge_fallback(state, item, allow_stream=False)
        inflight = self._get_inflight_cache_tasks()
        refs = getattr(self, '_tts_inflight_consumers', None)
        if refs is None:
            refs = self._tts_inflight_consumers = {}
        task = inflight.get(key)
        if task is None or task.cancelled():
            async def runner():
                worker_cached = await self._try_get_worker_turbo_cache_path(item) if read_cache else None
                generated = worker_cached or await self._generate_audio_file(item)
                actual = getattr(item, '_tts_actual_item', None)
                if actual is None:
                    actual = replace(item, engine=getattr(item, '_tts_actual_engine', '') or getattr(item, '_tts_agent_selected_engine', '') or item.engine,
                                     _cache_key_value=None, _dedup_signature=None)
                asyncio.current_task().tts_actual_item = actual
                asyncio.current_task().tts_origin = 'worker_cache' if worker_cached else 'generated'
                if store_in_cache:
                    generated = await self._store_in_cache(state, actual, generated)
                    if not bool(getattr(item, '_tts_agent_inline_cache', False)):
                        self._schedule_worker_turbo_cache_store(actual, generated)
                return generated, not os.path.abspath(generated).startswith(os.path.abspath(_CACHE_DIR) + os.sep)
            task = asyncio.create_task(runner())
            inflight[key] = task
            def observe(done):
                if not done.cancelled():
                    with contextlib.suppress(Exception):
                        done.exception()
                if not refs.get(done) and inflight.get(key) is done:
                    inflight.pop(key, None)
            task.add_done_callback(observe)
        refs[task] = refs.get(task, 0) + 1
        item._tts_generation_task = task
        try:
            path, cleanup = await asyncio.shield(task)
            actual = getattr(task, 'tts_actual_item', item)
            item._tts_actual_engine = actual.engine
            if actual.engine == 'piper' and item.engine == 'edge':
                item._tts_actual_item = actual
            item._tts_audio_origin = getattr(task, 'tts_origin', 'generated')
            self._lease_audio_path(item, path)
            return path, cleanup
        finally:
            refs[task] = max(0, refs.get(task, 1) - 1)
            if not refs[task]:
                refs.pop(task, None)
                if not task.done():
                    task.cancel()
                if inflight.get(key) is task:
                    inflight.pop(key, None)

    async def _run_timed_generation(
        self,
        engine: str,
        factory,
        *,
        guild_id: int | None = None,
        persistent_engine: Any = None,
        item: QueueItem | None = None,
        route: str = "vps",
    ) -> str:
        started_at = time.monotonic()
        actual_route = "worker" if route == "worker" or engine.startswith("tts_agent:") else "vps"
        try:
            result = await factory()
        except asyncio.CancelledError:
            if engine == "edge":
                if self._edge_sources_enabled() and item is not None:
                    self._edge_source_release(item)
                elif getattr(item, "_edge_vps_probe", False):
                    self._edge_rate_limit_policy().failed_other()
            raise
        except Exception as exc:
            duration_ms = (time.monotonic() - started_at) * 1000.0
            self._record_engine_failure(engine, exc, duration_ms=duration_ms, item=item, route=actual_route)
            self._record_route_engine_result(engine, actual_route, duration_ms, error=exc)
            raise
        duration_ms = (time.monotonic() - started_at) * 1000.0
        self._record_engine_success(engine, duration_ms, route=actual_route)
        selected = str(getattr(item, "_tts_agent_selected_engine", "") or "") if actual_route == "worker" else ""
        reported_engine = selected or engine
        cached = actual_route == "worker" and bool(getattr(item, "_tts_agent_synthesis_cache_hit", False) or getattr(item, "_tts_worker_cache_hit", False))
        self._record_route_engine_result(reported_engine, actual_route, duration_ms, cached=cached)
        if not cached:
            registrar_uso_tts(getattr(self, "bot", None), item, sintetizado=True)
            reason = "worker_fallback" if actual_route == "vps" and getattr(item, "_tts_file_worker_failed", False) else getattr(item, "_tts_route_reason", "synth_ok")
            self._observe_tts_effective_route(route=actual_route, reason=reason)

        engine_to_persist = engine
        if callable(persistent_engine):
            with contextlib.suppress(Exception):
                engine_to_persist = str(persistent_engine() or engine)
        elif persistent_engine not in (None, ""):
            engine_to_persist = str(persistent_engine)
        self._schedule_persistent_synt_success(guild_id, engine_to_persist)
        return result

    def _tts_agent_payload_for_item(self, item: QueueItem) -> dict[str, Any]:
        engine = str(item.engine or "gtts").strip().lower().replace("-", "_") or "gtts"
        if engine in {"gcloud", "google", "google_cloud", "googlecloud", "google_tts"}:
            engine = "gtts"
        is_teto = engine == "teto"
        performance = _ttv_performance_payload(item)
        preview = is_teto and getattr(item, "_ttv_preview", False) is True
        preferences = _ttv_item_preferences(item) if is_teto else {}
        max_text_length = 2048 if getattr(item, "ttv_score", None) is not None else TTS_TETO_MAX_TEXT_LENGTH if is_teto else TTS_WORKER_AGENT_MAX_TEXT_LENGTH
        timeout_seconds = 120.0 if performance or preview else TTS_TETO_WORKER_TIMEOUT_SECONDS if is_teto else TTS_WORKER_AGENT_SYNTH_TIMEOUT_SECONDS
        max_audio_mb = max(8, TTS_TETO_MAX_AUDIO_MB) if getattr(item, "ttv_score", None) is not None else TTS_TETO_MAX_AUDIO_MB if is_teto else TTS_WORKER_AGENT_MAX_AUDIO_MB
        fallback_engine = str(getattr(item, "piper_fallback_engine", "") or "gtts").strip().lower().replace("-", "_") or "gtts"
        if fallback_engine in {"gcloud", "google", "google_cloud", "googlecloud", "google_tts"}:
            fallback_engine = "gtts"
        bypass_cache = is_teto and (getattr(item, "_cd_progressive_request", False)
                                    or getattr(item, "_cd_bypass_worker_cache", False))
        return {
            "text": str(item.text or "")[:max_text_length],
            "engine": engine,
            "voice": str(preferences.get("ttv_voice_id") or item.voice or ""),
            "language": str(preferences.get("ttv_language") or item.language or ""),
            "tld": str(getattr(item, "tld", "com")),
            "rate": str(item.rate or "+0%"),
            "pitch": str(item.pitch or "+0Hz"),
            "teto_pitch_semitones": preferences.get("ttv_pitch_semitones", ""),
            **preferences,
            **performance,
            **({"ttv_preview": True} if preview else {}),
            **({"priority": "background"} if is_teto and getattr(item, "_cd_background", False) else {}),
            # Uma requisição explícita da Teto não pode ser desviada pela engine
            # global preferida do worker; o fallback continua separado abaixo.
            "preferred_engine": "edge" if engine == "edge" else "teto" if is_teto else TTS_WORKER_AGENT_PREFERRED_ENGINE,
            "fallback_engine": "edge" if engine == "edge" else fallback_engine,
            "fallback_voice": str(getattr(item, "piper_fallback_voice", "") or item.voice or ""),
            "fallback_language": str(getattr(item, "piper_fallback_language", "") or item.language or GTTS_DEFAULT_LANGUAGE),
            "fallback_rate": str(getattr(item, "piper_fallback_rate", "") or item.rate or "+0%"),
            "fallback_pitch": str(getattr(item, "piper_fallback_pitch", "") or item.pitch or "+0Hz"),
            "model_name": TTS_PIPER_MODEL_NAME,
            "cache_key": self._cache_key(item),
            "cache_mode": "bypass" if bypass_cache else "prefer",
            "timeout_seconds": timeout_seconds,
            "max_audio_bytes": max_audio_mb * 1024 * 1024,
            "guild_id": int(item.guild_id or 0),
            "channel_id": int(item.channel_id or 0),
            "author_id": int(item.author_id or 0),
        }

    def _is_tts_agent_transient_busy_error(self, exc: Exception | str) -> bool:
        text = str(exc or "").lower()
        return any(token in text for token in (
            "tts agent ocupado",
            "recurso pesado ocupado",
            "fila local cheia",
            "busy",
            "queue full",
            "http 429",
            "http 503",
            "temporariamente indispon",
            "temporarily unavailable",
        ))

    async def _generate_tts_agent_worker_bytes(self, item: QueueItem) -> tuple[bytes, dict[str, Any]]:
        """Use the same verified worker route without a temporary stem file."""
        return await self._generate_tts_agent_worker_file(item, _return_audio=True)

    async def _generate_tts_agent_worker_file(self, item: QueueItem, *, _return_audio: bool = False):
        if frozen_arrangement(item) is not None:
            if _return_audio:
                raise ValueError("O áudio direto exige uma parte musical, não um arranjo completo.")
            return await self._generate_arrangement_worker_file(item)
        setattr(item, "_tts_agent_selected_engine", "")
        setattr(item, "_tts_agent_synthesis_cache_hit", False)
        if not self._tts_agent_route_available():
            raise RuntimeError("TTS Agent indisponível pela rota cacheada")
        text = str(item.text or "").strip()
        performance = _ttv_performance_payload(item)
        if not text and getattr(item, "ttv_score", None) is None:
            raise RuntimeError("texto vazio para TTS Agent")
        engine = str(item.engine or "gtts").strip().lower().replace("-", "_") or "gtts"
        preview = engine == "teto" and getattr(item, "_ttv_preview", False) is True
        route_reader = getattr(self, "_tts_agent_route_state", None)
        route = route_reader() if callable(route_reader) else {}
        required_protocol = 2 if isinstance(getattr(item, "ttv_score", None), dict) and "preset" in item.ttv_score else 1
        if performance and int(route.get("ttv_performance_protocol") or 0) < required_protocol:
            raise TTVSingingError("Atualize o worker para usar canto MIDI e efeitos no texto do TTV.", code="ttv_worker_outdated")
        if engine == "teto" and route.get("ttv_personal_settings") is False:
            raise RuntimeError("Atualize o worker para usar os ajustes pessoais de TTV.")
        if engine == "teto":
            preferences = _ttv_item_preferences(item)
            voice_state = worker_voice_details(route, preferences["ttv_voice_id"])
            voice_protocol = voice_state.get("performance_protocol")
            if performance and voice_protocol is not None and voice_protocol < required_protocol:
                raise TTVSingingError("Atualize o worker para usar canto com essa voz.", code="ttv_worker_outdated")
            if item.ttv_score is not None and voice_state.get("singing_available") is False:
                raise TTVSingingError(f"O canto da {voice_state['name']} precisa do banco de voz para canto instalado no worker.", code="ttv_singing_bank_missing")
            if ((voice_state["advertised"] and not voice_state["ready"])
                    or (preferences["ttv_voice_id"] != "kasane-teto"
                        and (not voice_state["advertised"] or not voice_state["available"]))):
                raise RuntimeError(f"{voice_state['name']} está indisponível agora. Seus ajustes continuam salvos.")
            if preferences["ttv_language"] not in voice_state["languages"]:
                raise RuntimeError(f"Inglês está indisponível para {voice_state['name']}. Confira a voicebank dessa voz no worker.")
        max_text_length = 2048 if getattr(item, "ttv_score", None) is not None else TTS_TETO_MAX_TEXT_LENGTH if engine == "teto" else TTS_WORKER_AGENT_MAX_TEXT_LENGTH
        if len(text) > max_text_length:
            raise RuntimeError(f"texto grande demais para TTS Agent: {len(text)} > {max_text_length}")

        metrics = self._get_metrics_store()
        metrics["tts_agent_synth_attempts"] = int(metrics.get("tts_agent_synth_attempts", 0) or 0) + 1
        started = time.monotonic()
        last_error: Exception | None = None
        max_attempts = 1 if preview or getattr(item, "_edge_phone_recovery", False) or getattr(item, "_cd_background", False) else max(1, int(TTS_WORKER_AGENT_BUSY_RETRY_ATTEMPTS or 0) + 1)
        for attempt in range(max_attempts):
            path = ""
            try:
                request_started = time.monotonic()
                data = await self._request_phone_worker_tts_audio(
                    task="tts_agent_synthesize",
                    payload=self._tts_agent_payload_for_item(item),
                    timeout_seconds=124.0 if performance or preview else TTS_TETO_WORKER_TIMEOUT_SECONDS + 4.0 if engine == "teto" else TTS_WORKER_AGENT_SYNTH_TIMEOUT_SECONDS,
                    max_audio_mb=max(8, TTS_TETO_MAX_AUDIO_MB) if getattr(item, "ttv_score", None) is not None else TTS_TETO_MAX_AUDIO_MB if engine == "teto" else TTS_WORKER_AGENT_MAX_AUDIO_MB,
                    stream_to_file=not _return_audio,
                )
                request_ms = (time.monotonic() - request_started) * 1000.0
                data["requested_engine"] = str(item.engine or "").strip().lower()
                fmt = self._normalize_worker_audio_format(data.get("audio_format"))
                data["audio_format"] = fmt
                path = str(data.get("audio_path") or "")
                if performance and data.get("ttv_performance_hash") != performance["ttv_performance_hash"]:
                    raise RuntimeError("O worker retornou áudio com notas ou efeitos de TTV diferentes dos solicitados.")
                if engine == "teto":
                    selected = str(data.get("selected_engine") or data.get("engine") or "teto").lower()
                    if selected != "teto":
                        raise RuntimeError("O worker não sintetizou a vocaloid selecionada.")
                    if performance or route.get("ttv_personal_settings") or data.get("ttv_voice_id"):
                        preferences = _ttv_item_preferences(item)
                        control_keys = ("ttv_voice_id", "ttv_pitch_semitones", "ttv_speech_rate")
                        if (any(data.get(key) in (None, "") for key in control_keys)
                                or str(data.get("ttv_voice_id") or "") != preferences["ttv_voice_id"]
                                or normalize_pitch(data.get("ttv_pitch_semitones")) != preferences["ttv_pitch_semitones"]
                                or abs(normalize_speech_rate(data.get("ttv_speech_rate")) - preferences["ttv_speech_rate"]) > 1e-8
                                or ((bool(route.get("ttv_languages")) or preferences["ttv_voice_id"] != "kasane-teto") and data.get("ttv_language") in (None, ""))
                                or normalize_language(data.get("ttv_language")) != preferences["ttv_language"]):
                            raise RuntimeError("O worker retornou áudio com ajustes de TTV diferentes dos solicitados.")
                write_ms = 0.0
                raw = data.get("raw_audio") or data.get("audio_bytes")
                if _return_audio:
                    if path:
                        # Older adapters may still return a file. Drain it once
                        # and remove it even if the caller cancels during I/O.
                        try:
                            raw = await asyncio.to_thread(Path(path).read_bytes)
                        finally:
                            with contextlib.suppress(FileNotFoundError, OSError):
                                os.remove(path)
                            path = ""
                    if not isinstance(raw, (bytes, bytearray)) or not raw:
                        raise RuntimeError("TTS Agent não retornou áudio")
                    raw = bytes(raw)
                    data["audio_bytes_len"] = len(raw)
                elif path:
                    if not os.path.isfile(path) or os.path.getsize(path) <= 0:
                        raise RuntimeError("TTS Agent retornou arquivo de áudio inválido")
                    data["audio_bytes_len"] = int(data.get("audio_bytes_len") or os.path.getsize(path))
                else:
                    if not isinstance(raw, (bytes, bytearray)) or not raw:
                        raise RuntimeError("TTS Agent não retornou áudio")
                    data["audio_bytes_len"] = len(raw)
                    suffix = ".wav" if fmt == "wav" else ".ogg" if fmt == "ogg" else ".mp3"
                    path = self._make_runtime_temp_file(suffix=suffix)

                    def _write_audio(target: str, content: bytes) -> None:
                        with open(target, "wb") as handle:
                            handle.write(content)

                    write_started = time.monotonic()
                    await asyncio.to_thread(_write_audio, path, bytes(raw))
                    write_ms = (time.monotonic() - write_started) * 1000.0
                total_ms = (time.monotonic() - started) * 1000.0
                selected_engine = str(data.get("selected_engine") or data.get("engine") or "").strip().lower()
                if engine == "edge" and selected_engine != "edge":
                    raise RuntimeError("Phone Worker não retornou áudio Edge")
                # A decoded stem cache owns the PCM. Metadata must never keep
                # another encoded audio copy alive for the entire queue item.
                metadata = {key: value for key, value in data.items()
                            if key not in {"raw_audio", "audio_bytes", "data_b64"}}
                item._tts_agent_render_metadata = metadata
                self._record_tts_agent_synth_success(total_ms=total_ms, data=data)
                setattr(item, "_tts_agent_selected_engine", selected_engine or str(item.engine or "gtts"))
                if selected_engine and selected_engine != item.engine:
                    fallback = replace(item, engine=selected_engine, _cache_key_value=None, _dedup_signature=None,
                        voice=str(getattr(item, 'piper_fallback_voice', '') or item.voice),
                        language=str(getattr(item, 'piper_fallback_language', '') or item.language),
                        rate=str(getattr(item, 'piper_fallback_rate', '') or item.rate),
                        pitch=str(getattr(item, 'piper_fallback_pitch', '') or item.pitch))
                    item._tts_actual_engine, item._tts_actual_item = selected_engine, fallback
                worker_timing = data.get("timing_ms") if isinstance(data.get("timing_ms"), dict) else {}
                timing_bits = [
                    f"worker_http={float(data.get('_vps_worker_request_ms') or request_ms):.1f}ms",
                    f"decode={float(data.get('_vps_audio_decode_ms') or 0.0):.1f}ms",
                    f"write={write_ms:.1f}ms",
                ]
                if worker_timing:
                    for key in ("cache_read", "android_roundtrip", "android_synth", "cache_store", "worker_total"):
                        value = worker_timing.get(key)
                        if value not in (None, ""):
                            with contextlib.suppress(Exception):
                                timing_bits.append(f"{key}={float(value):.1f}ms")
                metrics["tts_agent_last_timing_ms"] = {
                    "worker_http": round(float(data.get("_vps_worker_request_ms") or request_ms), 2),
                    "json_parse": round(float(data.get("_vps_worker_json_parse_ms") or 0.0), 2),
                    "decode": round(float(data.get("_vps_audio_decode_ms") or 0.0), 2),
                    "write": round(write_ms, 2),
                    "total": round(total_ms, 2),
                    **{str(k): v for k, v in worker_timing.items()},
                }
                logger.info(
                    "[tts_agent] synth ok | guild=%s route=worker requested=%s selected=%s format=%s bytes=%s cache_hit=%s total=%.1fms stages=%s",
                    item.guild_id,
                    item.engine,
                    selected_engine or "unknown",
                    fmt,
                    int(data.get("audio_bytes_len") or 0),
                    bool(data.get("cache_hit")),
                    total_ms,
                    " ".join(timing_bits),
                )
                setattr(item, "_tts_agent_synthesis_cache_hit", bool(data.get("cache_hit")))
                if bool(data.get("cache_hit")) or worker_timing:
                    setattr(item, "_tts_agent_inline_cache", True)
                return (raw, metadata) if _return_audio else path
            except asyncio.CancelledError:
                if path:
                    with contextlib.suppress(FileNotFoundError, OSError):
                        os.remove(path)
                raise
            except Exception as exc:
                if path:
                    with contextlib.suppress(FileNotFoundError, OSError):
                        os.remove(path)
                last_error = exc
                if attempt < max_attempts - 1 and self._is_tts_agent_transient_busy_error(exc):
                    metrics["tts_agent_busy_retries"] = int(metrics.get("tts_agent_busy_retries", 0) or 0) + 1
                    delay = TTS_WORKER_AGENT_BUSY_RETRY_DELAY_SECONDS * (attempt + 1)
                    logger.info(
                        "[tts_agent] worker ocupado; retry curto antes do fallback | guild=%s engine=%s tentativa=%s/%s delay=%.2fs erro=%s",
                        item.guild_id,
                        item.engine,
                        attempt + 1,
                        max_attempts,
                        delay,
                        exc,
                    )
                    await asyncio.sleep(delay)
                    continue
                break

        final_error = last_error or RuntimeError("falha desconhecida no TTS Agent")
        if engine == "edge" and not getattr(item, "_edge_phone_recovery", False):
            self._record_edge_phone_failure(final_error)
        if not getattr(item, "_cd_background", False) and not getattr(item, "_edge_phone_recovery", False) and not (
            engine == "edge" and re.search(r"(?<!\d)429(?!\d)", str(final_error))
        ):
            self._mark_tts_agent_synth_failure(final_error)
        raise final_error

    def _engine_average_ms(self, engine: str) -> float:
        metrics = self._get_engine_metrics(engine)
        count = int(metrics.get("synth_count", 0) or 0)
        total = float(metrics.get("synth_total_ms", 0.0) or 0.0)
        if count <= 0 or total <= 0:
            return 0.0
        return total / count

    def _route_measurements(self):
        history = getattr(self, '_tts_route_measurements', None)
        if history is None:
            history = self._tts_route_measurements = RouteMeasurements()
        return history

    def _tts_agent_should_try_worker(self, item: QueueItem) -> tuple[bool, str]:
        if str(item.engine or "").strip().lower() in {"edge", "gtts"} and tts_first_audio_enabled_for(item.guild_id, "route"):
            return False, "existing_voice_canary_vps_synthesis"
        if item.engine == "edge" and self._edge_sources_enabled():
            return False, "edge_local_sources_first"
        if getattr(item, "_tts_music_worker_unavailable", False):
            return False, "music_worker_confirmed_offline"
        if not self._tts_agent_route_available():
            return False, 'worker_offline_or_not_ready'
        state = self._tts_agent_route_state()
        engine = str(item.engine or 'gtts').lower().replace('-', '_')
        if engine == 'edge' and 'edge' not in {
            str(value).strip().lower() for value in (state.get('available_engines') or [])
        }:
            return False, 'worker_edge_unavailable'
        if engine == 'edge':
            if self._edge_rate_limit_policy().level:
                return False, 'vps_rate_limited_phone_recovery'
            if self._edge_phone_policy().level:
                return False, 'phone_edge_rate_limited'
            if time.monotonic() < getattr(self, '_tts_edge_phone_unavailable_until', 0.0):
                return False, 'phone_edge_unavailable'
        identity = state.get('worker_id', '')
        previous = getattr(item, '_tts_route_decision', None)
        if previous is not None and previous[0] == identity:
            return previous[1]
        history = self._route_measurements()
        if engine in TTS_WORKER_AGENT_ALWAYS_WORKER_ENGINES:
            decision = True, 'always_worker_engine'
        elif int(state.get('queue_limit') or 0) > 0 and int(state.get('queue_active') or 0) >= int(state['queue_limit']):
            decision = False, 'worker_busy'
        elif not TTS_WORKER_AGENT_ADAPTIVE_ROUTING_ENABLED:
            decision = True, 'adaptive_disabled'
        elif engine == 'gtts' and len(item.text) < TTS_WORKER_AGENT_GTTS_MIN_WORKER_CHARS:
            decision = False, 'gtts_short_text_vps_fastpath'
        else:
            # Compare first audio with first audio in the same text-size bucket.
            # Legacy full-file latency is kept in a different metric entirely.
            local = history.estimate(engine, item.text, 'local')
            worker = history.estimate(engine, item.text, 'worker')
            explore = not getattr(item, '_tts_prefetch', False) and history.exploration_due(engine, item.text)
            if local is not None and worker is not None:
                worker_faster = worker + TTS_WORKER_AGENT_WORKER_MIN_ADVANTAGE_MS < local
                decision = (not worker_faster if explore else worker_faster), 'recent_first_audio'
            else:
                decision = bool(explore), 'real_request_sample' if explore else 'local_until_measured'
        item._tts_route_decision = identity, decision
        return decision

    async def _generate_audio_file(self, item: QueueItem) -> str:
        if getattr(item, "ttv_score", None) is None and not _has_speakable_tts_text(getattr(item, "text", "")):
            raise ValueError("texto TTS sem caracteres faláveis")

        if item.engine == "piper":
            self._observe_tts_route_decision(route="worker", reason="piper_legacy_worker")
            item._tts_route_reason = "piper_legacy_worker"
            try:
                return await self._run_timed_generation(
                    "piper",
                    lambda: self._generate_piper_worker_file(item),
                    guild_id=item.guild_id,
                    item=item,
                    route="worker",
                )
            except Exception as e:
                item._tts_file_worker_failed = True
                logger.warning("[tts_piper] Piper local indisponível | guild=%s erro=%s", item.guild_id, _tts_safe_exception_detail(e))
                raise RuntimeError("Piper no Phone Worker está indisponível; verifique a instalação no Termux") from e


        agent_available = self._tts_agent_route_available() and not bool(getattr(item, "_tts_music_worker_unavailable", False))
        use_agent, agent_decision = self._tts_agent_should_try_worker(item) if agent_available else (False, "worker_offline_or_not_ready")
        # During a VPS 429, only the dedicated recovery path may retry the phone.
        # It respects the phone's independent cooldown and avoids double attempts.
        if item.engine == "edge" and self._edge_rate_limit_policy().level:
            use_agent, agent_decision = False, "vps_rate_limited_phone_recovery"
        self._record_tts_agent_route_sample(use_agent)
        self._observe_tts_route_decision(route="worker" if use_agent else "vps", reason=agent_decision)
        item._tts_route_reason = agent_decision
        item._tts_file_worker_failed = False
        if agent_available and not use_agent:
            self._tts_agent_route_state()["last_error"] = ""
            self._tts_agent_route_state()["reason"] = agent_decision[:160]
            if TTS_DEBUG_LOGS:
                self._log_debug(f"[tts_agent] rota VPS escolhida sem tentativa worker | guild={item.guild_id} engine={item.engine} motivo={agent_decision}")
        if use_agent:
            try:
                return await self._run_timed_generation(
                    f"tts_agent:{item.engine}",
                    lambda: self._generate_tts_agent_worker_file(item),
                    guild_id=item.guild_id,
                    persistent_engine=lambda: getattr(item, "_tts_agent_selected_engine", "") or item.engine,
                        item=item,
                )
            except Exception as e:
                if item.engine == "edge":
                    setattr(item, "_edge_worker_attempted", True)
                if item.engine == "teto":
                    if item.ttv_score is not None:
                        if isinstance(e, TTVSingingError):
                            raise
                        code = singing_failure_code(e)
                        raise TTVSingingError(f"TTV: {e}", code=code) from e
                    if _ttv_performance_payload(item):
                        raise RuntimeError(f"TTV: {e}") from e
                    raise RuntimeError("Kasane Teto indisponível no worker de síntese") from e
                item._tts_file_worker_failed = True
                logger.warning("[tts_agent] TTS no worker falhou; usando fallback local/VPS | guild=%s engine=%s erro=%s", item.guild_id, item.engine, e)

        if item.engine == "teto":
            if item.ttv_score is not None:
                raise TTVSingingError("O worker de canto está offline ou não está pronto.")
            raise RuntimeError("Kasane Teto indisponível: worker de síntese offline ou não pronto")

        if item.engine == "android_native":
            logger.warning("[tts_fallback] Android TTS nativo indisponível; usando engine normal do usuário | guild=%s motivo=%s", item.guild_id, agent_decision)
            return await self._generate_piper_fallback_file(item)

        foreground = not bool(getattr(item, "_tts_prefetch", False))
        if item.engine == "edge":
            if self._edge_sources_enabled():
                path = await self._try_edge_vps_file(item)
                if path is not None:
                    return path
            elif self._edge_rate_limit_bypass(item) or self._edge_circuit_is_open():
                self._record_edge_circuit_bypass()
            else:
                try:
                    return await self._run_timed_generation(
                        "edge",
                        lambda: self._generate_edge_file(item.text, item.voice, item.rate, item.pitch, foreground=foreground),
                        guild_id=item.guild_id,
                        item=item,
                    )
                except Exception as e:
                    logger.warning("[tts_voice] Edge falhou; tentando recuperação | guild=%s erro=%s", item.guild_id, _tts_safe_exception_detail(e))

            recovered = await self._try_edge_phone_file(item)
            if recovered is not None:
                return recovered
            piper = await self._try_edge_piper_file(item)
            if piper is not None:
                return piper[0]
            item._tts_actual_engine = "gtts"
            item._tts_actual_item = self._build_edge_gtts_fallback_item(item)

        path = await self._run_timed_generation(
            "gtts",
            lambda: self._generate_gtts_file_with_priority(
                item.text,
                item.language,
                foreground=foreground,
            ),
            guild_id=item.guild_id,
            item=item,
        )
        if item.engine == "edge":
            self._notify_edge_rate_limit(item)
        return path

    async def _try_edge_piper_file(
        self, item: QueueItem, *, state: GuildTTSState | None = None,
    ) -> tuple[str, bool] | None:
        # O Piper tem uma tarefa própria no telefone, independente da lista
        # available_engines e dos limites da Microsoft no TTS Agent.
        if (not TTS_PIPER_EXPERIMENT_ENABLED or not self._phone_worker_tts_base_url()
                or getattr(item, "_tts_music_worker_unavailable", False)
                or getattr(item, "_edge_piper_failed", False)
                or len(item.text.strip()) > TTS_PIPER_MAX_TEXT_LENGTH):
            return None
        route = self._tts_agent_route_state()
        if route.get("reason") == "worker_identity_mismatch" or (
            route.get("reason") == "health_error"
            and time.monotonic() - float(route.get("last_check_monotonic") or 0) < TTS_WORKER_AGENT_STALE_SECONDS
        ):
            return None

        fallback = replace(
            item, engine="piper", language="pt-BR", voice="", rate="1.0", pitch="1.0",
            piper_model=TTS_PIPER_MODEL_NAME, _cache_key_value=None, _dedup_signature=None,
        )
        self._snapshot_tts_item(fallback)
        fallback._tts_prefetch = bool(getattr(item, "_tts_prefetch", False))
        try:
            # Só entregue um arquivo completo ao player. Um erro antes da
            # reprodução ainda permite recorrer ao gTTS sem repetir a fala.
            if state is None:
                path, cleanup = await self._generate_audio_file(fallback), True
            else:
                path, cleanup = await self._resolve_audio_path(state, fallback, allow_edge_stream=False)
                self._lease_audio_path(item, path)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            item._edge_piper_failed = True
            logger.warning("[tts_edge_fallback] Piper indisponível, tentando gTTS | guild=%s erro=%s",
                           item.guild_id, _tts_safe_exception_detail(exc))
            return None
        finally:
            if state is not None:
                self._release_item_audio(fallback)

        item._tts_actual_engine, item._tts_actual_item = "piper", fallback
        item._tts_audio_origin = getattr(fallback, "_tts_audio_origin", "generated")
        item._tts_audio_route = "local" if item._tts_audio_origin == "cache" else "worker"
        self._notify_edge_rate_limit(item)
        return path, cleanup

    async def _resolve_edge_fallback(
        self, state: GuildTTSState, item: QueueItem, *, allow_stream: bool,
    ) -> tuple[str, bool]:
        piper = await self._try_edge_piper_file(item, state=state)
        if piper is not None:
            return piper
        return await self._resolve_edge_gtts_fallback(state, item, allow_stream=allow_stream)

    def _build_edge_gtts_fallback_item(self, item: QueueItem) -> QueueItem:
        fallback = QueueItem(
            guild_id=item.guild_id,
            channel_id=item.channel_id,
            author_id=item.author_id,
            text=item.text,
            engine="gtts",
            voice="",
            language=item.language,
            rate="+0%",
            pitch="+0Hz",
            advanced_nightcore_level=item.advanced_nightcore_level,
            advanced_slowed_level=item.advanced_slowed_level,
            advanced_reverb_level=item.advanced_reverb_level,
            enqueued_at_monotonic=item.enqueued_at_monotonic,
            received_at_monotonic=item.received_at_monotonic,
            request_id=item.request_id, message_id=item.message_id,
            text_channel_id=item.text_channel_id,
            generation=item.generation, tld=item.tld,
        )
        if bool(getattr(item, "_tts_prefetch", False)):
            setattr(fallback, "_tts_prefetch", True)
        promotion_event = getattr(item, "_tts_foreground_event", None)
        if isinstance(promotion_event, asyncio.Event):
            setattr(fallback, "_tts_foreground_event", promotion_event)
        setattr(fallback, "_edge_fallback_source", True)
        return fallback

    async def _resolve_edge_gtts_fallback(
        self,
        state: GuildTTSState,
        item: QueueItem,
        *,
        allow_stream: bool,
    ) -> tuple[str, bool]:
        fallback = self._build_edge_gtts_fallback_item(item)
        item._tts_actual_engine = "gtts"
        item._tts_actual_item = fallback
        cached = self._try_get_cached_path(state, fallback)
        if cached:
            self._lease_audio_path(item, cached)
            self._release_item_audio(fallback)
            self._notify_edge_rate_limit(item)
            return cached, False

        text_length = len(self._get_item_normalized_cache_text(fallback))
        fallback_key = self._cache_key(fallback)
        if text_length <= TTS_CACHEABLE_TEXT_MAX_LENGTH:
            store_in_cache = True
        else:
            seen_count = self._remember_long_text_repeat(fallback_key)
            store_in_cache = bool(
                text_length <= TTS_CACHEABLE_TEXT_HARD_MAX_LENGTH
                and seen_count >= TTS_LONG_TEXT_CACHE_MIN_REPEATS
            )

        stream_allowed, _ = self._gtts_streaming_allowed_for(fallback)
        if allow_stream and stream_allowed:
            try:
                self._record_cache_miss("gtts")
                handle = await self._prepare_gtts_stream(
                    state,
                    fallback,
                    store_in_cache=store_in_cache,
                )
                item._tts_audio_origin = getattr(fallback, "_tts_audio_origin", "progressive")
                item._tts_audio_route = getattr(fallback, "_tts_audio_route", "local")
                self._notify_edge_rate_limit(item)
                return handle.fifo_path, True
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "[tts_edge_fallback] gTTS progressivo indisponível; usando arquivo completo | guild=%s erro=%s",
                    item.guild_id,
                    exc,
                )

        path, cleanup = await self._shared_job_file(state, fallback, store_in_cache=store_in_cache)
        self._lease_audio_path(item, path)
        self._release_item_audio(fallback)
        item._tts_audio_route = getattr(fallback, '_tts_audio_route', 'local')
        item._tts_audio_origin = getattr(fallback, '_tts_audio_origin', 'generated')
        self._notify_edge_rate_limit(item)
        return path, cleanup

    def _worker_stream_available_for(self, item: QueueItem) -> bool:
        route = self._tts_agent_route_state()
        preferred, _ = self._tts_agent_should_try_worker(item) if self._tts_agent_route_available() else (False, "")
        return bool(preferred and int(route.get("stream_protocol", 0) or 0) >= 2)

    async def _resolve_audio_path(
        self,
        state: GuildTTSState,
        item: QueueItem,
        *,
        allow_edge_stream: bool = False,
    ) -> tuple[str, bool]:
        self._snapshot_tts_item(item)
        cd_allowed = getattr(self, '_cd_streaming_allowed_for', None)
        if callable(cd_allowed) and cd_allowed(item)[0]:
            cached = self._try_get_cached_path(state, item)
            if cached:
                return cached, False
            try:
                handle = await self._prepare_cd_pcm_stream(state, item)
                return handle.path, True
            except asyncio.CancelledError:
                raise
            except Exception as error:
                # No source has been handed to a player yet. The existing
                # verified complete-file route remains a safe fallback.
                item._cd_force_full_file = True
                logger.info('[cd_pcm] prefix failed before playback type=%s', type(error).__name__)
        if (item.engine == "piper" and allow_edge_stream
                and str(os.getenv("TTS_PIPER_STREAMING_ENABLED", "true")).strip().lower() not in {"0", "no", "false", "off"}
                and os.name == "posix" and callable(getattr(os, "mkfifo", None))):
            # The complete WAV route can recover a stream failure while the
            # worker still accepts connections.
            if self._phone_worker_tts_base_url() and not self._is_music_active_for_guild(item.guild_id):
                cached = self._try_get_cached_path(state, item)
                if cached:
                    return cached, False
                try:
                    handle = await self._prepare_shared_stream(state, item, store_in_cache=True)
                    return handle.fifo_path, True
                except (asyncio.CancelledError, aiohttp.ClientConnectorError):
                    raise
                except Exception as exc:
                    logger.warning("[tts_piper_stream] streaming indisponível; usando WAV completo | guild=%s erro=%s",
                                   item.guild_id, _tts_safe_exception_detail(exc))
        normalized_text = self._get_item_normalized_cache_text(item)
        text_length = len(normalized_text)
        if self._tts_agent_route_available():
            preferred, _ = self._tts_agent_should_try_worker(item)
            if preferred and not self._worker_stream_available_for(item):
                allow_edge_stream = False

        stream_allowed, stream_reason = self._edge_streaming_allowed_for(item)
        if allow_edge_stream and stream_allowed:
            cached = self._try_get_cached_path(state, item)
            if cached:
                return cached, False

            key = self._cache_key(item)
            existing = self._get_inflight_cache_tasks().get(key)
            if existing is not None:
                return await self._resolve_or_generate_singleflight_audio(state, item, read_cache=True, store_in_cache=True)

            blocked_by_rate_limit = self._edge_rate_limit_bypass(item)
            if blocked_by_rate_limit or self._edge_circuit_is_open():
                self._record_edge_circuit_bypass()
                recovered = await self._try_edge_phone_stream(state, item, store_in_cache=True)
                if recovered is not None:
                    return recovered
                return await self._resolve_edge_fallback(
                    state,
                    item,
                    allow_stream=allow_edge_stream,
                )

            if text_length <= TTS_CACHEABLE_TEXT_MAX_LENGTH:
                store_in_cache = True
            else:
                seen_count = self._remember_long_text_repeat(key)
                store_in_cache = bool(
                    text_length <= TTS_CACHEABLE_TEXT_HARD_MAX_LENGTH
                    and seen_count >= TTS_LONG_TEXT_CACHE_MIN_REPEATS
                )

            self._record_cache_miss(item.engine)
            try:
                handle = await self._prepare_edge_stream(
                    state,
                    item,
                    store_in_cache=store_in_cache,
                )
                return handle.fifo_path, True
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                metrics = self._get_metrics_store()
                metrics["edge_stream_fallbacks"] = int(metrics.get("edge_stream_fallbacks", 0) or 0) + 1
                logger.warning(
                    "[tts_edge_stream] falha antes do primeiro áudio; tentando recuperação | guild=%s rota=%s erro=%s",
                    item.guild_id,
                    stream_reason,
                    _tts_safe_exception_detail(exc),
                )
                if self._edge_sources_enabled() or self._edge_shared_worker_failed_before_vps(item):
                    recovered = await self._try_edge_vps_stream(state, item, store_in_cache=store_in_cache)
                    if recovered is not None:
                        return recovered
                recovered = await self._try_edge_phone_stream(state, item, store_in_cache=store_in_cache)
                if recovered is not None:
                    return recovered
                return await self._resolve_edge_fallback(
                    state,
                    item,
                    allow_stream=allow_edge_stream,
                )

        gtts_stream_allowed, gtts_stream_reason = self._gtts_streaming_allowed_for(item)
        if allow_edge_stream and gtts_stream_allowed:
            cached = self._try_get_cached_path(state, item)
            if cached:
                return cached, False

            key = self._cache_key(item)
            existing = self._get_inflight_cache_tasks().get(key)
            if existing is not None:
                return await self._resolve_or_generate_singleflight_audio(state, item, read_cache=True, store_in_cache=True)

            if text_length <= TTS_CACHEABLE_TEXT_MAX_LENGTH:
                store_in_cache = True
            else:
                seen_count = self._remember_long_text_repeat(key)
                store_in_cache = bool(
                    text_length <= TTS_CACHEABLE_TEXT_HARD_MAX_LENGTH
                    and seen_count >= TTS_LONG_TEXT_CACHE_MIN_REPEATS
                )

            self._record_cache_miss(item.engine)
            try:
                handle = await self._prepare_gtts_stream(
                    state,
                    item,
                    store_in_cache=store_in_cache,
                )
                return handle.fifo_path, True
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                metrics = self._get_metrics_store()
                metrics["gtts_stream_fallbacks"] = int(metrics.get("gtts_stream_fallbacks", 0) or 0) + 1
                logger.warning(
                    "[tts_gtts_stream] falha antes do primeiro áudio; usando arquivo completo | guild=%s rota=%s erro=%s",
                    item.guild_id,
                    gtts_stream_reason,
                    exc,
                )
                fallback_path = await self._run_timed_generation(
                    "gtts",
                    lambda: self._generate_gtts_file_with_priority(
                        item.text,
                        item.language,
                        foreground=not bool(getattr(item, "_tts_prefetch", False)),
                    ),
                    guild_id=item.guild_id,
                    item=item,
                )
                return fallback_path, True

        if text_length <= TTS_CACHEABLE_TEXT_MAX_LENGTH:
            return await self._resolve_or_generate_singleflight_audio(
                state,
                item,
                read_cache=True,
                store_in_cache=True,
            )

        cached = self._try_get_cached_path(state, item)
        if cached:
            return cached, False

        key = self._cache_key(item)
        seen_count = self._remember_long_text_repeat(key)

        should_cache_long_text = (
            text_length <= TTS_CACHEABLE_TEXT_HARD_MAX_LENGTH
            and seen_count >= TTS_LONG_TEXT_CACHE_MIN_REPEATS
        )

        self._record_cache_miss(item.engine)
        return await self._resolve_or_generate_singleflight_audio(
            state,
            item,
            read_cache=False,
            store_in_cache=should_cache_long_text,
        )

    async def _wait_until_voice_playable_for_tts(self, vc: discord.VoiceClient, *, item: QueueItem | None = None) -> None:
        if bool(getattr(item, "chatbot_no_auto_connect", False)):
            # Uma ação de conversa não pode parar outro áudio para liberar a
            # call. O adapter exige a sessão já livre e falha se isso mudou.
            self._validate_chatbot_voice_item(item, vc)
            return
        guild = getattr(vc, "guild", None)
        guild_id = int(getattr(guild, "id", 0) or getattr(item, "guild_id", 0) or 0)
        if not self._voice_client_is_connected(vc):
            raise RuntimeError("voice client não está conectado")

        if not self._voice_client_is_playing_or_paused(vc):
            return

        if guild_id and self._is_music_active_for_guild(guild_id):
            raise RuntimeError("voice client ocupado com música ativa")

        deadline = time.monotonic() + 1.8
        while time.monotonic() < deadline:
            if not self._voice_client_is_connected(vc):
                raise RuntimeError("voice client desconectou antes do playback")
            if not self._voice_client_is_playing_or_paused(vc):
                return
            await asyncio.sleep(0.09)

        logger.warning(
            "[tts_voice] playback anterior parece preso; parando antes do próximo TTS | guild=%s channel=%s",
            guild_id or None,
            getattr(item, "channel_id", None),
        )
        with contextlib.suppress(Exception):
            vc.stop()
        deadline = time.monotonic() + 0.75
        while time.monotonic() < deadline:
            if not self._voice_client_is_connected(vc):
                raise RuntimeError("voice client desconectou depois de parar playback preso")
            if not self._voice_client_is_playing_or_paused(vc):
                return
            await asyncio.sleep(0.08)
        raise RuntimeError("voice client continuou tocando após stop de segurança")

    async def _resolve_and_prime_audio(
        self,
        audio_task: asyncio.Future,
        item: QueueItem,
    ) -> tuple[str, bool, _PreparedTTSPlayback | None]:
        path, should_cleanup = await audio_task
        cd_handle = getattr(self, '_cd_stream_for_path', lambda _: None)(path)
        if cd_handle is not None:
            # Ready PCM needs no FFmpeg or speculative read. In particular,
            # first-audible timing must be observed by the playback thread.
            source, kind = self._make_discord_tts_source_for_item(path, item)
            return path, should_cleanup, _PreparedTTSPlayback(
                path=path, source=source, source_kind=kind, prime_ms=0.0)
        if not TTS_FFMPEG_PRIME_ENABLED or not path:
            return path, should_cleanup, None
        if self._is_music_active_for_guild(item.guild_id):
            return path, should_cleanup, None

        edge_stream = self._edge_stream_handle_for_path(path)
        if edge_stream is None and roteador_suporta_tts(self.bot) and not roteador_suporta_preparo_tts(self.bot):
            # Legacy routers cannot accept a prepared source. The local router
            # advertises the contract while retaining voice/ducking decisions.
            return path, should_cleanup, None
        source = None
        read_task: asyncio.Task | None = None
        started_at = time.monotonic()
        try:
            if edge_stream is not None:
                await self._activate_edge_stream(edge_stream)
            if edge_stream is not None and getattr(edge_stream, '_early_source', None) is not None:
                source = edge_stream._early_source
                source_kind = edge_stream._early_kind
                read_task = edge_stream._early_read
                edge_stream._early_source = None
                edge_stream._early_read = None
                if getattr(edge_stream, '_early_counted', False):
                    self._tts_early_decoders = max(0, getattr(self, '_tts_early_decoders', 1) - 1)
                    edge_stream._early_counted = False
            else:
                source, source_kind = self._make_discord_tts_source_for_item(path, item)
                read_task = asyncio.create_task(asyncio.to_thread(source.read))
            first_frame = await asyncio.wait_for(
                asyncio.shield(read_task),
                timeout=(TTS_PIPER_FFMPEG_PRIME_TIMEOUT_SECONDS if item.engine == "piper"
                         else TTS_FFMPEG_PRIME_TIMEOUT_SECONDS),
            )
            if not first_frame:
                raise RuntimeError("FFmpeg não produziu frame durante a preparação")
            prime_ms = max(0.0, (time.monotonic() - started_at) * 1000.0)
            self._record_latency_sample("source_prime", prime_ms)
            return (
                path,
                should_cleanup,
                _PreparedTTSPlayback(
                    path=path,
                    source=_PrimedAudioSource(source, first_frame),
                    source_kind=source_kind,
                    prime_ms=prime_ms,
                ),
            )
        except asyncio.CancelledError:
            if source is not None:
                with contextlib.suppress(Exception):
                    source.cleanup()
            if read_task is not None and not read_task.done():
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(read_task, timeout=0.5)
            if edge_stream is not None:
                await self._finalize_edge_stream(edge_stream, cancel=True)
            elif should_cleanup and path:
                await self._discard_edge_stream_path(path)
            raise
        except Exception as exc:
            if source is not None:
                with contextlib.suppress(Exception):
                    source.cleanup()
            if read_task is not None and not read_task.done():
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(read_task, timeout=0.5)
            if edge_stream is not None:
                await self._finalize_edge_stream(edge_stream, cancel=True)
                if not self._is_music_active_for_guild(item.guild_id) or bool(getattr(item, "_tts_music_worker_unavailable", False)):
                    logger.warning(
                        "[tts_voice] stream falhou no prime; recuperando arquivo completo | guild=%s request=%s engine=%s erro=%s",
                        item.guild_id, item.request_id, edge_stream.engine,
                        _tts_safe_exception_detail(exc),
                    )
                    # Nenhum frame foi entregue ao Discord: a nova tentativa
                    # com WAV completo não duplica a fala. Piper mantém o
                    # mesmo motor, gerando o arquivo no Phone Worker.
                    recovery_path = await self._tts_local_complete_file_after_stream_failure(item)
                    return recovery_path, True, None
                raise RuntimeError("preparação antecipada do stream falhou") from exc
            if TTS_DEBUG_LOGS:
                self._log_debug(
                    f"[tts_perf] preparação antecipada ignorada | guild={item.guild_id} erro={type(exc).__name__}: {exc}"
                )
            return path, should_cleanup, None

    async def _abandon_resolved_audio_task(self, task: asyncio.Task) -> None:
        if not task.done():
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
            return
        if task.cancelled():
            return
        with contextlib.suppress(Exception):
            path, should_cleanup, prepared = task.result()
            if prepared is not None:
                prepared.cleanup()
            if should_cleanup and path:
                await self._discard_edge_stream_path(path)

    async def _play_file(
        self,
        vc: discord.VoiceClient,
        path: str,
        *,
        item: QueueItem | None = None,
        prepared: _PreparedTTSPlayback | None = None,
    ) -> dict[str, float]:
        guild = getattr(vc, "guild", None)
        guild_id = int(getattr(guild, "id", 0) or getattr(item, "guild_id", 0) or 0)
        lock = self._get_tts_playback_lock(guild_id) if guild_id else asyncio.Lock()
        edge_stream = self._edge_stream_handle_for_path(path)
        cd_stream = getattr(self, '_cd_stream_for_path', lambda _: None)(path)
        cd_playback_ok = False
        stream_playback_ok = False
        playback_counted = False
        source_handed_to_player = False
        existing_voice_only = getattr(item, "existing_voice_only", False)

        async with lock:
            if item is not None and getattr(item, "chatbot_no_auto_connect", False):
                self._validate_chatbot_voice_item(item, vc)
            loop = asyncio.get_running_loop()
            finished = loop.create_future()
            first_frame = loop.create_future()

            def _after_playback(error: Optional[Exception]) -> None:
                def publish() -> None:
                    if finished.done():
                        return
                    if error:
                        finished.set_exception(error)
                    else:
                        finished.set_result(None)
                loop.call_soon_threadsafe(publish)

            def _on_first_frame(frame_at: float, first_read_ms: float) -> None:
                if edge_stream is not None:
                    self._close_edge_stream_reader_anchor(edge_stream)
                def _publish() -> None:
                    if not first_frame.done():
                        first_frame.set_result((frame_at, first_read_ms))
                loop.call_soon_threadsafe(_publish)

            def _on_stream_read(read_ms: float) -> None:
                if edge_stream is None or edge_stream.engine != "edge":
                    return
                edge_stream.max_source_read_ms = max(edge_stream.max_source_read_ms, read_ms)
                if read_ms >= TTS_EDGE_STREAM_STALL_THRESHOLD_MS:
                    edge_stream.source_read_stalls += 1

            source = None
            used_prepared_source = False
            try:
                if existing_voice_only:
                    self._validate_existing_tts_call(item, vc)
                if prepared is not None and (
                    os.path.abspath(prepared.path) != os.path.abspath(path)
                    or self._is_music_active_for_guild(guild_id)
                    or bool(getattr(self, "_voice_client_owned_by_music", lambda _vc: False)(vc))
                ):
                    prepared.cleanup()
                    prepared = None
                # A progressive overlay is admitted only by a local mixer with
                # a bounded, nonblocking PCM reader. Remote routers still need
                # complete files, and all voice ownership checks stay in place.
                local_stream_overlay = edge_stream is not None and permite_streaming_tts_mixer_local(self.bot, guild_id, vc)
                if cd_stream is None and (edge_stream is None or local_stream_overlay) and not bool(getattr(item, "chatbot_no_auto_connect", False)) and not bool(getattr(item, "_tts_music_worker_unavailable", False)) and roteador_suporta_tts(self.bot) and guild is not None:
                    if local_stream_overlay:
                        await self._activate_edge_stream(edge_stream)
                        if existing_voice_only:
                            self._validate_existing_tts_call(item, vc)
                    if item is not None:
                        item._tts_source_factory = lambda source_path, _item=item: self._make_discord_tts_source_for_item(source_path, _item)
                    router_options, _router_effect_filter = self._tts_ffmpeg_options_for_item(item)
                    router_result = await tocar_tts_via_roteador(
                        self.bot,
                        guild=guild,
                        vc=vc,
                        path=path,
                        before_options=self._tts_ffmpeg_before_options(path),
                        options=router_options,
                        timeout=self._effective_playback_timeout(item, edge_stream if local_stream_overlay else None),
                        item=item,
                        prepared=prepared,
                        **({"stream_error_getter": lambda: edge_stream.error or edge_stream.pipe_error} if local_stream_overlay else {}),
                    )
                    if not (isinstance(router_result, dict) and router_result.get("music_route_failed")):
                        result = _validate_tts_playback_result(router_result)
                        if local_stream_overlay:
                            self._verify_progressive_stream_completed(edge_stream, guild_id=guild_id)
                            stream_playback_ok = True
                            result["progressive_stream"] = True
                            result[f"{edge_stream.engine}_stream"] = True
                            result[f"{edge_stream.engine}_first_audio_ms"] = edge_stream.first_audio_ms
                        return result

                    if existing_voice_only:
                        return _validate_tts_playback_result(router_result)
                    reason = str(router_result.get("music_route_error") or router_result.get("error") or "music_route_failed")
                    fallback_vc = await preparar_fallback_local_apos_rota_musical(
                        self.bot, guild, vc, reason=reason
                    )
                    if fallback_vc is not None and not cliente_voz_pertence_musica(fallback_vc):
                        vc = fallback_vc
                        guild = getattr(vc, "guild", guild)
                        logger.warning(
                            "[tts_voice] rota musical do TTS falhou; usando playback local direto | guild=%s reason=%s",
                            getattr(guild, "id", None),
                            reason,
                        )
                    else:
                        return _validate_tts_playback_result(router_result)

                await self._wait_until_voice_playable_for_tts(vc, item=item)
                if item is not None and getattr(item, "chatbot_no_auto_connect", False):
                    self._validate_chatbot_voice_item(item, vc)

                if edge_stream is not None and prepared is None:
                    await self._activate_edge_stream(edge_stream)

                source_setup_started_at = time.monotonic()
                source_prime_ms = 0.0
                try:
                    if prepared is not None:
                        source = prepared.take_source()
                        source_kind = prepared.source_kind
                        source_prime_ms = prepared.prime_ms
                        used_prepared_source = True
                    else:
                        source, source_kind = self._make_discord_tts_source_for_item(path, item)
                except Exception as exc:
                    raise TTSPlaybackError("audio_source_failed") from exc
                if callable(getattr(source, "read", None)):
                    source = _FirstFrameAudioSource(
                        source,
                        _on_first_frame,
                        _on_stream_read if edge_stream is not None else None,
                    )
                source_setup_ms = max(0.0, (time.monotonic() - source_setup_started_at) * 1000.0)

                if item is not None and getattr(item, "chatbot_no_auto_connect", False):
                    before_effect = getattr(item, "chatbot_before_effect", None)
                    if before_effect is not None:
                        allowed = await before_effect()
                        if getattr(item, "chatbot_is_mirror", False) and allowed is False:
                            raise ValueError("O contexto do áudio mudou antes da reprodução.")
                    self._validate_chatbot_voice_item(item, vc)
                if existing_voice_only:
                    self._validate_existing_tts_call(item, vc)
                play_call_started_at = time.monotonic()
                setattr(self, "_tts_active_playbacks", int(getattr(self, "_tts_active_playbacks", 0) or 0) + 1)
                playback_counted = True
                try:
                    if item is not None and getattr(item, "chatbot_no_auto_connect", False):
                        item.chatbot_playback_started = True
                    vc.play(source, after=_after_playback)
                    source_handed_to_player = True
                    register_speech = getattr(self, "_register_chatbot_speech", None)
                    if item is not None and callable(register_speech):
                        register_speech(item, vc, source)
                except Exception as exc:
                    if self._is_tts_audio_source_error(exc):
                        raise TTSPlaybackError("audio_source_failed") from exc
                    raise
                play_call_ms = max(0.0, (time.monotonic() - play_call_started_at) * 1000.0)

                playback_started_at = time.monotonic()
                playback_timeout = self._effective_playback_timeout(item, edge_stream)
                if cd_stream is not None:
                    # Rendering continues while playing. The reader enforces
                    # its own bounded stall deadline; preserve the native job
                    # deadline as well as the musical presentation duration.
                    playback_timeout = max(playback_timeout, 1200.0 + cd_stream.buffer.total_duration_ms / 1000)
                try:
                    await asyncio.wait_for(finished, timeout=playback_timeout)
                except asyncio.TimeoutError as exc:
                    with contextlib.suppress(Exception):
                        if self._voice_client_is_playing_or_paused(vc):
                            vc.stop()
                    raise RuntimeError(f"Playback timeout após {playback_timeout:.1f}s") from exc
                await asyncio.sleep(0)
                playback_duration_ms = max(0.0, (time.monotonic() - playback_started_at) * 1000.0)
                first_frame_at = playback_started_at
                first_read_ms = 0.0
                first_frame_observed = bool(first_frame.done() and not first_frame.cancelled())
                if not first_frame_observed:
                    metrics = self._get_metrics_store()
                    metrics["first_frame_unobserved"] = int(metrics.get("first_frame_unobserved", 0) or 0) + 1
                    # FFmpeg pode fechar com EOF sem propagar um erro ao
                    # callback do Discord. Não transforme esse silêncio em
                    # sucesso nem derrube uma conexão de voz saudável.
                    raise TTSPlaybackError("no_frames")
                if first_frame_observed:
                    with contextlib.suppress(Exception):
                        first_frame_at, first_read_ms = first_frame.result()
                first_frame_ms = max(0.0, (first_frame_at - play_call_started_at) * 1000.0)
                if first_frame_observed:
                    self._record_latency_sample("first_frame", first_frame_ms)
                    self._record_latency_sample("first_source_read", first_read_ms)
                result = {
                    "source_setup_ms": source_setup_ms,
                    "play_call_ms": play_call_ms,
                    "playback_ms": playback_duration_ms,
                    "playback_started_at": playback_started_at,
                    "first_frame_at": first_frame_at,
                    "first_frame_ms": first_frame_ms,
                    "first_read_ms": first_read_ms,
                    "source_prime_ms": source_prime_ms,
                    "source_primed": used_prepared_source,
                    "first_frame_observed": first_frame_observed,
                    "playback_source": source_kind,
                    "audio_format": self._path_audio_format(path),
                }
                if bool(getattr(item, "chatbot_interrupted", False)):
                    result["chatbot_interrupted"] = True
                if edge_stream is not None:
                    stream_engine = str(edge_stream.engine or "edge")
                    result["progressive_stream"] = True
                    result[f"{stream_engine}_stream"] = True
                    result[f"{stream_engine}_first_audio_ms"] = edge_stream.first_audio_ms
                    result[f"{stream_engine}_stream_bytes"] = edge_stream.audio_bytes
                    self._verify_progressive_stream_completed(edge_stream, guild_id=guild_id)
                    stream_playback_ok = True
                if cd_stream is not None:
                    if cd_stream.buffer.error is not None:
                        raise cd_stream.buffer.error
                    if not cd_stream.buffer.done:
                        raise TTSPlaybackError('cd_pcm_incomplete')
                    cd_playback_ok = True
                    result['progressive_stream'] = True
                    result['cd_pcm_stream'] = True
                    result['audio_format'] = 'pcm_s16le'
                    audible = cd_stream.buffer.first_non_silent_at
                    if audible is not None:
                        received = float(getattr(item, 'received_at_monotonic', 0.0) or getattr(item, 'enqueued_at_monotonic', audible))
                        audible_ms = max(0.0, (audible - received) * 1000)
                        result['first_audible_at'] = audible
                        result['message_to_first_audible_ms'] = audible_ms
                        self._record_latency_sample('cd_message_to_first_audible', audible_ms)
                return result
            except Exception as exc:
                if edge_stream is not None or cd_stream is not None:
                    # Never replay an utterance after PCM frames may have gone
                    # out to Discord. A FIFO is single-use after an attempt.
                    exc._tts_first_frame_observed = bool(first_frame.done() and not first_frame.cancelled())
                raise
            except asyncio.CancelledError:
                if cd_stream is not None and source_handed_to_player:
                    with contextlib.suppress(Exception):
                        if getattr(vc, 'source', source) is source:
                            vc.stop()
                if item is not None and getattr(item, "chatbot_no_auto_connect", False) and source_handed_to_player:
                    with contextlib.suppress(Exception):
                        if self._get_voice_client_for_guild(guild) is vc and not self._is_music_active_for_guild(guild_id) and getattr(vc, "source", source) is source:
                            vc.stop()
                raise
            finally:
                forget_speech = getattr(self, "_forget_chatbot_speech", None)
                if source is not None and callable(forget_speech):
                    forget_speech(guild_id, vc, source)
                if prepared is not None:
                    prepared.cleanup()
                if source is not None and not source_handed_to_player:
                    cleanup = getattr(source, "cleanup", None)
                    if callable(cleanup):
                        with contextlib.suppress(Exception):
                            cleanup()
                if playback_counted:
                    setattr(self, "_tts_active_playbacks", max(0, int(getattr(self, "_tts_active_playbacks", 0) or 0) - 1))
                if edge_stream is not None:
                    self._observe_edge_stream_playback(
                        edge_stream,
                        playback_ok=stream_playback_ok,
                    )
                    await self._finalize_edge_stream(edge_stream, cancel=not stream_playback_ok)
                if cd_stream is not None:
                    await self._finalize_cd_pcm_stream(cd_stream, cancel=not cd_playback_ok)

    def _is_already_playing_audio_error(self, exc: Exception | str) -> bool:
        return "already playing audio" in str(exc or "").lower()

    def _is_voice_disconnected_error(self, exc: Exception | str) -> bool:
        message = str(exc or "").lower()
        return any(
            marker in message
            for marker in (
                "not connected to voice",
                "voice client desconectou",
                "voice websocket",
                "websocket closed",
                "connection closed",
                "closing transport",
            )
        )

    def _is_tts_audio_source_error(self, exc: Exception) -> bool:
        if isinstance(exc, (TTSPlaybackError, FileNotFoundError, PermissionError, IsADirectoryError)):
            return True
        if type(exc).__name__ in {"OpusNotLoaded", "OpusError"}:
            return True
        message = str(exc or "").lower()
        return any(marker in message for marker in (
            "ffmpeg", "opus not loaded", "opus library", "encoder not found",
            "decoder not found", "invalid data found when processing input",
            "no such file or directory", "playback timeout", "stream_incomplete",
        ))

    def _is_music_active_for_guild(self, guild_id: int) -> bool:
        return musica_ativa(getattr(self, "bot", None), guild_id)

    async def _reset_voice_client(self, guild: discord.Guild, *, reason: str = "unknown") -> None:
        lock_getter = getattr(self, "_get_voice_connect_lock", None)
        lock = lock_getter(guild.id) if callable(lock_getter) else None

        async def _do_reset() -> None:
            vc = self._get_voice_client_for_guild(guild)
            if vc is None:
                return
            if getattr(self, "_voice_client_owned_by_music", lambda _vc: False)(vc):
                logger.info("[tts_voice] reset de voice client ignorado | player de música ativo | guild=%s reason=%s", guild.id, reason)
                return
            try:
                if self._voice_client_is_playing_or_paused(vc):
                    vc.stop()
            except Exception:
                pass
            try:
                await vc.disconnect(force=True)
                self._schedule_worker_voice_agent_clear_session(guild.id, reason=f"reset:{reason}")
            except Exception as exc:
                logger.warning(
                    "[tts_voice] Falha ao resetar voice client | guild=%s reason=%s erro_tipo=%s erro=%r",
                    guild.id,
                    reason,
                    type(exc).__name__,
                    exc,
                )
            state = self.guild_states.get(guild.id)
            if state is not None:
                state.last_channel_id = None
                state.last_hard_reset_at = time.monotonic()

        if lock is None:
            await _do_reset()
            return

        async with lock:
            await _do_reset()

    async def _tts_local_complete_file_after_stream_failure(self, item: QueueItem) -> str:
        """Recover an inaudible FIFO failure without reusing the consumed FIFO."""
        engine = str(item.engine or "").lower()
        if engine == "piper":
            job = getattr(item, "_tts_shared_job", None)
            transport_error = getattr(getattr(job, "buffer", None), "error", None)
            if isinstance(transport_error, aiohttp.ClientConnectorError):
                raise transport_error
            # Use the usual Piper file route, including its per-server count.
            return await self._generate_audio_file(item)
        foreground = True
        if engine == "edge" and self._edge_sources_enabled():
            # The abandoned FIFO belongs to its old producer. A different IP
            # always starts a new complete file; no partial buffers are mixed.
            self._edge_source_release(item)
            path = await self._try_edge_vps_file(item)
            if path is not None:
                return path
            # Preserve the legacy decoder recovery: one complete-file retry of
            # a source whose network stream was healthy/cancelled by the reader.
            # A source with a real upstream failure remains excluded.
            job = getattr(item, "_tts_shared_job", None)
            previous_ip = getattr(getattr(job, "item", None), "_edge_source_ip", "")
            previous_error = getattr(getattr(job, "buffer", None), "error", None)
            retried = set(getattr(item, "_edge_complete_file_retried", ()) or ())
            if previous_ip and previous_ip not in retried and (previous_error is None or isinstance(previous_error, asyncio.CancelledError)):
                retried.add(previous_ip)
                item._edge_complete_file_retried = retried
                item._edge_sources_attempted = set(getattr(item, "_edge_sources_attempted", ()) or ()) - {previous_ip}
                path = await self._try_edge_vps_file(item)
                if path is not None:
                    return path
        elif engine == "edge":
            if not self._edge_rate_limit_bypass(item) and not self._edge_circuit_is_open():
                try:
                    path = await self._run_timed_generation(
                        "edge", lambda: self._generate_edge_file(
                        item.text, item.voice, item.rate, item.pitch, foreground=foreground,
                        ), guild_id=item.guild_id, item=item,
                    )
                    if os.path.getsize(path) > 0:
                        item._tts_actual_engine = "edge"
                        item._tts_actual_item = None
                        item._tts_audio_route = "local"
                        return path
                    with contextlib.suppress(OSError):
                        os.remove(path)
                    raise RuntimeError("arquivo Edge vazio")
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning(
                        "[tts_voice] retry local Edge indisponível; tentando recuperação | guild=%s erro=%s",
                        item.guild_id, _tts_safe_exception_detail(exc),
                    )
        if engine == "edge":
            recovered = await self._try_edge_phone_file(item)
            if recovered is not None:
                return recovered
            piper = await self._try_edge_piper_file(item)
            if piper is not None:
                return piper[0]
            item._tts_actual_engine = "gtts"
        path = await self._generate_gtts_file_with_priority(
            item.text, item.language, foreground=foreground,
        )
        if os.path.getsize(path) <= 0:
            with contextlib.suppress(OSError):
                os.remove(path)
            raise RuntimeError("arquivo local gTTS vazio")
        registrar_uso_tts(getattr(self, "bot", None), item, sintetizado=True)
        if engine == "edge":
            self._notify_edge_rate_limit(item)
        return path

    async def _play_file_with_recovery(
        self,
        guild: discord.Guild,
        item: QueueItem,
        vc: discord.VoiceClient,
        path: str,
        *,
        prepared: _PreparedTTSPlayback | None = None,
    ) -> dict[str, float]:
        if getattr(self, '_cd_stream_for_path', lambda _: None)(path) is not None:
            # A RAM stream is consumed once. A retry could repeat sung words.
            return await self._play_file(vc, path, item=item, prepared=prepared)
        if getattr(item, "chatbot_no_auto_connect", False):
            return await self._play_file(vc, path, item=item, prepared=prepared)
        stream_handle = self._edge_stream_handle_for_path(path)
        if stream_handle is not None:
            # FIFO is single-use. Retry only if playback failed before any PCM
            # frame reached the Discord voice sender; otherwise a replay would
            # repeat an audible fragment.
            try:
                return await self._play_file(vc, path, item=item, prepared=prepared)
            except Exception as exc:
                if (
                    bool(getattr(exc, "_tts_first_frame_observed", True))
                    or self._is_music_active_for_guild(guild.id) and not getattr(item, "_tts_music_worker_unavailable", False)
                ):
                    raise
                logger.warning(
                    "[tts_voice] stream não iniciou; retry local com arquivo completo | guild=%s request=%s engine=%s erro=%s",
                    guild.id, item.request_id, stream_handle.engine, _tts_safe_exception_detail(exc),
                )
                recovery_path = await self._tts_local_complete_file_after_stream_failure(item)
                try:
                    return await self._play_file_with_recovery(guild, item, vc, recovery_path)
                finally:
                    with contextlib.suppress(OSError):
                        os.remove(recovery_path)

        current_vc = vc
        last_error: Exception | None = None
        state = self.guild_states.get(guild.id)
        for attempt in range(2):
            try:
                current_prepared = prepared if attempt == 0 else None
                if current_prepared is None:
                    return await self._play_file(current_vc, path, item=item)
                return await self._play_file(
                    current_vc,
                    path,
                    item=item,
                    prepared=current_prepared,
                )
            except Exception as exc:
                last_error = exc
                if getattr(item, "existing_voice_only", False):
                    raise
                if (item.engine == "piper" and not self._is_voice_disconnected_error(exc)):
                    # FIFO/decoder/stream do Piper podem falhar ou expirar sem
                    # afetar a sessão Discord. Preservar a call e descartar
                    # somente esta fala; um reset causa sai/entra no canal.
                    logger.warning(
                        "[tts_piper] falha de áudio sem reset da call | guild=%s request=%s tipo=%s erro=%s",
                        guild.id, item.request_id, type(exc).__name__,
                        _tts_safe_exception_detail(exc),
                    )
                    raise
                if self._is_tts_audio_source_error(exc) and not self._is_voice_disconnected_error(exc):
                    # Arquivo, codec, EOF e falha lógica do roteador são
                    # problemas da fala; reconectar só repetiria a mesma falha.
                    raise
                music_active = self._is_music_active_for_guild(guild.id) and not bool(getattr(item, "_tts_music_worker_unavailable", False))
                if music_active:
                    logger.warning(
                        "[tts_voice] Falha no playback do TTS com música ativa; descartando só este TTS sem resetar a call | guild=%s channel=%s erro_tipo=%s erro=%r",
                        guild.id,
                        item.channel_id,
                        type(exc).__name__,
                        exc,
                    )
                    now = time.monotonic()
                    return {
                        "source_setup_ms": 0.0,
                        "play_call_ms": 0.0,
                        "playback_ms": 0.0,
                        "playback_started_at": now,
                        "tts_discarded": True,
                    }

                if self._is_already_playing_audio_error(exc) and attempt == 0:
                    logger.warning(
                        "[tts_voice] voice client já estava tocando; aguardando limpar sem resetar call | guild=%s channel=%s",
                        guild.id,
                        item.channel_id,
                    )
                    with contextlib.suppress(Exception):
                        await self._wait_until_voice_playable_for_tts(current_vc, item=item)
                    await asyncio.sleep(0.15)
                    continue

                logger.warning(
                    "[tts_voice] Falha no playback, tentando recuperar | guild=%s channel=%s tentativa=%s erro_tipo=%s erro=%r",
                    guild.id,
                    item.channel_id,
                    attempt + 1,
                    type(exc).__name__,
                    exc,
                )
                if attempt >= 1:
                    break

                if self._is_voice_disconnected_error(exc):
                    # _ensure_connected_fast -> _ensure_connected já limpa o
                    # cliente obsoleto sob a trava da guild. Um reset separado
                    # aqui iniciava uma segunda desconexão sobre a mesma sessão.
                    logger.info(
                        "[tts_voice] cliente desconectado; recuperação delegada ao controlador único | guild=%s channel=%s",
                        guild.id,
                        item.channel_id,
                    )
                else:
                    last_hard_reset_at = float(getattr(state, "last_hard_reset_at", 0.0) or 0.0) if state is not None else 0.0
                    time_since_reset = time.monotonic() - last_hard_reset_at if last_hard_reset_at > 0.0 else TTS_VOICE_HARD_RESET_COOLDOWN_SECONDS
                    should_suppress_hard_reset = time_since_reset < TTS_VOICE_HARD_RESET_COOLDOWN_SECONDS

                    if should_suppress_hard_reset:
                        logger.warning(
                            "[tts_voice] Hard reset suprimido para evitar reconexão em loop | guild=%s channel=%s cooldown_restante=%.2fs",
                            guild.id,
                            item.channel_id,
                            max(0.0, TTS_VOICE_HARD_RESET_COOLDOWN_SECONDS - time_since_reset),
                        )
                    else:
                        await self._reset_voice_client(guild, reason=f"playback_failure:{type(exc).__name__}")
                        await asyncio.sleep(0.25)

                current_vc = await self._ensure_connected_fast(guild, item)
                if current_vc is None:
                    break
        if last_error is None:
            raise RuntimeError("Falha desconhecida no playback do TTS")
        raise last_error

    async def _ensure_self_deaf_fast(self, guild: discord.Guild, target_channel=None) -> bool:
        should_self_deaf = True
        try:
            if hasattr(self, "_voice_should_self_deaf"):
                should_self_deaf = bool(await self._maybe_await(self._voice_should_self_deaf(guild.id)))
        except Exception:
            should_self_deaf = True

        last_error = None
        for _ in range(3):
            try:
                me = getattr(guild, "me", None)
                me_voice = getattr(me, "voice", None)
                target = getattr(me_voice, "channel", None) or target_channel
                current_self_deaf = bool(getattr(me_voice, "self_deaf", False)) if me_voice else None
                if me_voice and current_self_deaf == should_self_deaf:
                    return True
                if target is None:
                    return False
                await guild.change_voice_state(channel=target, self_deaf=should_self_deaf)
                await asyncio.sleep(0.35)
                me = getattr(guild, "me", None)
                me_voice = getattr(me, "voice", None)
                current_self_deaf = bool(getattr(me_voice, "self_deaf", False)) if me_voice else None
                if me_voice and current_self_deaf == should_self_deaf:
                    return True
            except Exception as e:
                last_error = e
                await asyncio.sleep(0.35)
        if last_error is not None:
            logger.warning(
                "[tts_voice] Falha ao reaplicar estado de voz | guild=%s channel=%s self_deaf=%s erro=%s",
                guild.id,
                getattr(target_channel, "id", None),
                should_self_deaf,
                last_error,
            )
        return False

    async def _disconnect_idle(self, guild: discord.Guild) -> bool:
        vc = self._get_voice_client_for_guild(guild)
        channel_id = getattr(self._voice_client_channel(vc), "id", None)
        capture = getattr(self, "_capture_voice_session", None)
        expected = capture(guild.id, channel_id) if capture else None
        if hasattr(self, "_get_guild_toggle_value"):
            try:
                auto_leave_enabled = await self._maybe_await(
                    self._get_guild_toggle_value(
                        guild.id,
                        public_key="auto_leave",
                        raw_key="auto_leave_enabled",
                        default=True,
                    )
                )
            except Exception as e:
                logger.warning("[tts_voice] Falha ao consultar auto_leave no idle timeout | guild=%s erro=%s", guild.id, e)
                auto_leave_enabled = True
            if not auto_leave_enabled:
                if TTS_DEBUG_LOGS:
                    self._log_debug(f"[tts_voice] Idle timeout ignorado | auto_leave desativado | guild={guild.id}")
                return False

        if (self._get_voice_client_for_guild(guild) is not vc
                or getattr(self._voice_client_channel(vc), "id", None) != channel_id
                or (capture and capture(guild.id, channel_id) != expected)
                or (expected and expected[1] and not self._matches_voice_binding(guild, vc, expected))):
            return False
        if vc is None or not self._voice_client_is_connected(vc) or self._voice_client_channel(vc) is None:
            return True

        if musica_ativa(self.bot, guild.id):
            if TTS_DEBUG_LOGS:
                self._log_debug(f"[tts_voice] Idle timeout ignorado | player de música ativo | guild={guild.id}")
            return False

        if deve_adiar_auto_leave_tts(self.bot, guild.id):
            await agendar_idle_musica(self.bot, guild.id)
            if TTS_DEBUG_LOGS:
                self._log_debug(f"[tts_voice] Idle timeout adiado | sessão de música aguardando timeout | guild={guild.id}")
            return False

        members = list(getattr(self._voice_client_channel(vc), "members", []))
        humans = [m for m in members if not m.bot]
        if humans:
            if TTS_DEBUG_LOGS:
                self._log_debug(f"[tts_voice] Idle timeout ignorado | ainda há humanos na call | guild={guild.id}")
            return False

        try:
            getattr(self, "_voice_post_connect_pending", {}).pop(guild.id, None)
            await vc.disconnect(force=False)
            current = self._get_voice_client_for_guild(guild)
            if current is None or (current is vc and (not capture or capture(guild.id, channel_id) == expected)):
                self._schedule_worker_voice_agent_clear_session(guild.id, reason="idle_disconnect")
            if expected is not None and hasattr(self, "_clear_remembered_voice_channel"):
                with contextlib.suppress(Exception):
                    await self._clear_remembered_voice_channel(guild.id, expected_session=expected)
            logger.info("[tts_voice] Desconectado por inatividade | guild=%s", guild.id)
            return True
        except (asyncio.CancelledError, Exception) as e:
            current = self._get_voice_client_for_guild(guild)
            if expected is not None and (current is not vc or not self._voice_client_is_connected(vc)):
                self._release_voice_binding(guild.id, expected, uncertain=True)
            if isinstance(e, asyncio.CancelledError):
                raise
            logger.warning("[tts_voice] Erro ao desconectar por inatividade | guild=%s erro=%s", guild.id, e)
            return False

    def _validate_existing_tts_call(self, item: QueueItem, vc) -> None:
        if (not self._voice_client_is_connected(vc)
                or getattr(self._voice_client_channel(vc), "id", None) != item.channel_id):
            raise TTSPlaybackError("voice_channel_changed")

    async def _ensure_connected_fast(self, guild: discord.Guild, item: QueueItem):
        if getattr(item, "existing_voice_only", False):
            vc = self._get_voice_client_for_guild(guild)
            self._validate_existing_tts_call(item, vc)
            return vc
        if getattr(item, "chatbot_no_auto_connect", False):
            vc = self._get_voice_client_for_guild(guild)
            self._validate_chatbot_voice_item(item, vc)
            return vc
        state = self._get_state(guild.id)
        target_channel = guild.get_channel(item.channel_id) or self.bot.get_channel(item.channel_id)
        if target_channel is None:
            return None

        if (
            not bool(getattr(item, "_skip_music_agent_tts_route", False))
            and deve_rotear_tts_para_agente(self.bot, guild.id, item.channel_id)
        ):
            state.last_channel_id = item.channel_id
            logger.debug("[tts_voice] conexão local ignorada; TTS será roteado pelo worker musical | guild=%s channel=%s", guild.id, item.channel_id)
            return None

        vc = self._get_voice_client_for_guild(guild)
        music_handled, vc = await preparar_cliente_voz_tts(self, guild, item, state, vc)
        if music_handled:
            return vc

        is_receive_client = bool(vc is not None and hasattr(vc, "listen") and hasattr(vc, "is_listening"))
        if vc is not None and self._voice_client_is_connected(vc):
            if is_receive_client:
                with contextlib.suppress(Exception):
                    await vc.disconnect(force=True)
                vc = None
            elif self._voice_client_channel(vc) is not None and self._voice_client_channel(vc).id == item.channel_id:
                await self._ensure_self_deaf_fast(guild, target_channel)
                state.last_channel_id = item.channel_id
                self._schedule_worker_voice_agent_register_session(guild, item, vc, source="tts_local_voice")
                return vc
            else:
                try:
                    lock_getter = getattr(self, "_get_voice_connect_lock", None)
                    connect_lock = lock_getter(guild.id) if callable(lock_getter) else asyncio.Lock()
                    async with connect_lock:
                        # A fala do chatbot usa esta mesma trava enquanto toca;
                        # uma nova fala normal pode mover a voz quando ela acabar.
                        vc = self._get_voice_client_for_guild(guild)
                        if vc is None or self._voice_client_owned_by_music(vc) or self._music_should_own_voice(
                            guild, confirmed_agent_offline=bool(getattr(item, "_tts_music_worker_unavailable", False))
                        ):
                            return None
                        await vc.move_to(target_channel)
                    await self._ensure_self_deaf_fast(guild, target_channel)
                    state.last_channel_id = item.channel_id
                    self._schedule_worker_voice_agent_register_session(guild, item, vc, source="tts_local_voice")
                    return vc
                except Exception:
                    pass

        vc = await self._maybe_await(self._ensure_connected(
            guild,
            target_channel,
            report_failure=True,
            failure_context=f"entrada automática do TTS para reproduzir mensagem de {item.author_id}",
            defer_post_connect=True,
            tts_music_worker_unavailable=bool(getattr(item, "_tts_music_worker_unavailable", False)),
        ))
        if vc is None:
            current = self._get_voice_client_for_guild(guild)
            if current is not None and self._voice_client_is_connected(current):
                if self._voice_client_channel(current) is not None and self._voice_client_channel(current).id == item.channel_id:
                    state.last_channel_id = item.channel_id
                    return current
            return None

        if self._voice_client_is_connected(vc):
            pending = getattr(self, "_voice_post_connect_pending", None)
            post_connect_is_pending = bool(
                isinstance(pending, dict) and pending.get(guild.id) is vc
            )
            if not post_connect_is_pending:
                await self._ensure_self_deaf_fast(guild, target_channel)
            state.last_channel_id = item.channel_id
            self._schedule_worker_voice_agent_register_session(guild, item, vc, source="tts_local_voice")
        return vc

    async def _maybe_prefetch_next(self, state: GuildTTSState):
        prefetched_item: Optional[QueueItem] = None
        prefetched_audio_task: Optional[asyncio.Task] = None

        if state.queue.empty():
            return prefetched_item, prefetched_audio_task

        try:
            prefetched_item = state.queue.get_nowait()
            self._decrement_pending_signature(state, prefetched_item)
        except asyncio.QueueEmpty:
            return None, None

        setattr(prefetched_item, "_dequeued_at_monotonic", time.monotonic())
        engine = str(getattr(prefetched_item, "engine", "") or "gtts").strip().lower().replace("-", "_")
        cd_allowed = getattr(self, '_cd_streaming_allowed_for', None)
        if engine in {"edge", "gtts"} or callable(cd_allowed) and cd_allowed(prefetched_item)[0]:
            setattr(prefetched_item, "_tts_prefetch", True)
            setattr(prefetched_item, "_tts_foreground_event", asyncio.Event())
            self._record_prefetch_started()
            prefetched_audio_task = asyncio.create_task(
                self._resolve_audio_path(state, prefetched_item, allow_edge_stream=True)
            )
        return prefetched_item, prefetched_audio_task

    async def _wait_and_prefetch_next(self, state: GuildTTSState):
        item = await state.queue.get()
        self._decrement_pending_signature(state, item)
        setattr(item, "_dequeued_at_monotonic", time.monotonic())
        engine = str(getattr(item, "engine", "") or "gtts").strip().lower().replace("-", "_")
        audio_task: asyncio.Task | None = None
        cd_allowed = getattr(self, '_cd_streaming_allowed_for', None)
        if engine in {"edge", "gtts"} or callable(cd_allowed) and cd_allowed(item)[0]:
            setattr(item, "_tts_prefetch", True)
            setattr(item, "_tts_foreground_event", asyncio.Event())
            self._record_prefetch_started()
            audio_task = asyncio.create_task(
                self._resolve_audio_path(state, item, allow_edge_stream=True)
            )
        return item, audio_task

    def _promote_prefetched_audio(self, item: QueueItem, audio_task: asyncio.Task | None) -> None:
        if not bool(getattr(item, "_tts_prefetch", False)):
            return
        setattr(item, "_tts_prefetch", False)
        setattr(item, "_tts_was_prefetched", True)
        cd_handle = getattr(self, '_cd_stream_for_path', lambda _: None)(getattr(item, '_cd_stream_path', ''))
        if cd_handle is not None:
            cd_handle.buffer.promote()
        promotion_event = getattr(item, "_tts_foreground_event", None)
        if isinstance(promotion_event, asyncio.Event):
            promotion_event.set()
        actual_item = getattr(item, '_tts_actual_item', None) or item
        actual_item._tts_prefetch = False
        job = getattr(actual_item, "_tts_shared_job", None) or getattr(item, "_tts_shared_job", None)
        if job is not None:
            job.foreground.set()
        producer = job.task if job is not None else getattr(item, "_tts_generation_task", audio_task)
        promoted = self._get_synth_semaphore().promote(producer)
        promoted = self._get_gtts_semaphore().promote(producer) or promoted
        metrics = self._get_metrics_store()
        metrics["prefetch_promoted"] = int(metrics.get("prefetch_promoted", 0) or 0) + 1
        if promoted:
            metrics["prefetch_waiter_promoted"] = int(metrics.get("prefetch_waiter_promoted", 0) or 0) + 1

    async def _worker_loop(self, guild_id: int) -> None:
        state = self._get_state(guild_id)
        generation = state.generation
        owner_task = asyncio.current_task()
        prefetched_item: Optional[QueueItem] = None
        prefetched_audio_task: Optional[asyncio.Task] = None

        async def _report_failure(item: QueueItem, reason_code: str, error: Exception | None = None) -> None:
            # O arquivo já foi entregue no chat; falhar a cópia para a call não
            # transforma o envio em erro nem publica avisos/transcrições.
            if getattr(item, "chatbot_is_mirror", False):
                return
            notifier = getattr(self, "_notify_tts_failure", None)
            if not callable(notifier):
                return
            try:
                await self._maybe_await(notifier(item, reason_code, error=error))
            except Exception as exc:
                # A notificação é auxiliar e não pode encerrar a fila ou
                # registrar o texto privado carregado por uma exceção.
                logger.warning("[tts_voice] aviso de falha indisponível | guild=%s erro_tipo=%s", guild_id, type(exc).__name__)

        try:
            while True:
                if generation != state.generation or not state.accepting:
                    return
                guild = self.bot.get_guild(guild_id)
                if guild is None:
                    if TTS_DEBUG_LOGS:
                        self._log_debug(f"[tts_voice] Guild não encontrada no worker | guild={guild_id}")
                    return

                fetched_from_queue = False
                arrival_prefetch_task: asyncio.Task | None = None
                connect_task = None
                resolved_audio_task = None
                active_audio_task = None
                prepared_playback = None
                current_path = None
                source_kind_for_failure = "pending"
                failure_stage = "tts_failed"

                if not state.dashboard_enabled:
                    if prefetched_audio_task is not None:
                        if not prefetched_audio_task.done():
                            prefetched_audio_task.cancel()
                            with contextlib.suppress(BaseException):
                                await prefetched_audio_task
                        elif not prefetched_audio_task.cancelled():
                            with contextlib.suppress(Exception):
                                prefetched_path, should_cleanup = prefetched_audio_task.result()
                                if should_cleanup and prefetched_path:
                                    await self._discard_edge_stream_path(prefetched_path)
                    if prefetched_item is not None:
                        self._release_item_audio(prefetched_item)
                        state.queue.task_done()
                        prefetched_item = None
                    return

                if prefetched_item is not None:
                    item = prefetched_item
                    fetched_from_queue = True
                    prefetched_item = None
                    audio_task = prefetched_audio_task
                    prefetched_audio_task = None
                    self._promote_prefetched_audio(item, audio_task)
                else:
                    try:
                        timeout = TTS_IDLE_DISCONNECT_SECONDS
                        if state.warmed_until > time.monotonic():
                            timeout = min(timeout, max(1.0, state.warmed_until - time.monotonic()))
                        item = await asyncio.wait_for(state.queue.get(), timeout=timeout)
                        self._decrement_pending_signature(state, item)
                        setattr(item, "_dequeued_at_monotonic", time.monotonic())
                        fetched_from_queue = True
                    except asyncio.TimeoutError:
                        if state.warmed_until > time.monotonic():
                            continue
                        disconnected = await self._disconnect_idle(guild)
                        if disconnected:
                            return
                        continue
                    audio_task = None

                try:
                    state.active_item = item
                    self._snapshot_tts_item(item)
                    if item.generation != generation or state.generation != generation:
                        continue
                    if getattr(item, "existing_voice_only", False):
                        active_channel = self._get_bot_voice_state_channel(guild)
                        if getattr(active_channel, "id", None) != item.channel_id:
                            await _report_failure(item, "voice_channel_changed")
                            continue
                    if getattr(item, "chatbot_is_mirror", False):
                        # A fila mantém a ordem junto do TTS comum. Esta cópia
                        # conserva a conexão capturada e os bytes do anexo, sem
                        # rotear música, desconectar ou sintetizar novamente.
                        await self._play_chatbot_mirror_item(item)
                        continue
                    if hasattr(self, "_should_block_for_voice_bot"):
                        target_channel = guild.get_channel(item.channel_id) or self.bot.get_channel(item.channel_id)
                        if target_channel is not None:
                            blocked = await self._maybe_await(self._should_block_for_voice_bot(guild, target_channel))
                            if blocked:
                                logger.info("[tts_voice] Worker bloqueado por outro bot de voz | guild=%s channel=%s", guild_id, item.channel_id)
                                if hasattr(self, "_disconnect_if_blocked"):
                                    await self._maybe_await(self._disconnect_if_blocked(guild))
                                continue

                    item_consumido_pela_musica, audio_task = await rotear_item_tts_para_musica(
                        self, guild, item, audio_task
                    )
                    if item_consumido_pela_musica:
                        continue

                    engine = str(getattr(item, "engine", "") or "gtts").strip().lower().replace("-", "_")
                    direct_first = engine in {"edge", "gtts"} and tts_first_audio_enabled_for(guild_id, "route")
                    direct_worker_result = None
                    if audio_task is None and direct_first:
                        direct_worker_result = await self._try_worker_voice_direct_tts(guild, item)
                    if direct_worker_result is None and audio_task is None and engine in {"edge", "gtts"}:
                        cached_path = self._try_get_cached_path(state, item)
                        if cached_path:
                            ready_audio = asyncio.get_running_loop().create_future()
                            ready_audio.set_result((cached_path, False))
                            audio_task = ready_audio

                    if audio_task is None and not direct_first:
                        direct_worker_result = await self._try_worker_voice_direct_tts(guild, item)
                    if direct_worker_result is not None:
                        failure_stage = "playback_failed"
                        # O wrapper remoto não observa frames no player local;
                        # valide a confirmação do worker, quando disponível.
                        remote_result = direct_worker_result.get("worker_result") if isinstance(direct_worker_result, dict) else None
                        _validate_tts_playback_result(remote_result if isinstance(remote_result, dict) else direct_worker_result)
                        self._record_worker_first_frame_timing(
                            remote_result if isinstance(remote_result, dict) else direct_worker_result,
                            engine=item.engine,
                        )
                        dequeue_started_at = float(getattr(item, "_dequeued_at_monotonic", time.monotonic()))
                        playback_started_at = float(direct_worker_result.get("playback_started_at", time.monotonic()) or time.monotonic())
                        queue_wait_ms = max(0.0, (dequeue_started_at - float(getattr(item, "enqueued_at_monotonic", dequeue_started_at))) * 1000.0)
                        playback_ms = max(0.0, float(direct_worker_result.get("playback_ms", 0.0) or 0.0))
                        dispatch_ms = max(0.0, (playback_started_at - dequeue_started_at) * 1000.0)
                        self._record_queue_timing(
                            queue_wait_ms=queue_wait_ms,
                            dispatch_ms=dispatch_ms,
                            source_setup_ms=0.0,
                            play_call_ms=0.0,
                            playback_ms=playback_ms,
                            total_to_playback_ms=max(0.0, (playback_started_at - float(getattr(item, "enqueued_at_monotonic", playback_started_at))) * 1000.0),
                        )
                        continue

                    existing_vc = self._get_voice_client_for_guild(guild)
                    existing_channel = self._voice_client_channel(existing_vc)
                    setattr(
                        item,
                        "_tts_call_was_hot",
                        bool(
                            existing_vc is not None
                            and self._voice_client_is_connected(existing_vc)
                            and existing_channel is not None
                            and int(getattr(existing_channel, "id", 0) or 0) == int(item.channel_id)
                        ),
                    )
                    connect_task = asyncio.create_task(self._ensure_connected_fast(guild, item))
                    own_audio_task = None
                    if audio_task is None:
                        own_audio_task = asyncio.create_task(
                            self._resolve_audio_path(state, item, allow_edge_stream=True)
                        )
                        active_audio_task = own_audio_task
                    else:
                        active_audio_task = audio_task
                    resolved_audio_task = asyncio.create_task(
                        self._resolve_and_prime_audio(active_audio_task, item)
                    )

                    if prefetched_item is None and not state.queue.empty():
                        prefetched_item, prefetched_audio_task = await self._maybe_prefetch_next(state)
                    elif prefetched_item is None:
                        # Observa a fila durante conexão/síntese/playback. Assim,
                        # uma mensagem que chega enquanto a voz atual toca já
                        # começa a sintetizar, em vez de esperar o áudio acabar.
                        arrival_prefetch_task = asyncio.create_task(
                            self._wait_and_prefetch_next(state)
                        )

                    try:
                        failure_stage = "connection_failed"
                        vc = await connect_task
                    except BaseException:
                        await self._abandon_resolved_audio_task(resolved_audio_task)
                        raise
                    if vc is None:
                        await self._abandon_resolved_audio_task(resolved_audio_task)
                        now = time.monotonic()
                        if now >= float(getattr(state, "connection_warning_logged_until", 0.0) or 0.0):
                            logger.warning("[tts_voice] Worker não conseguiu conectar | guild=%s channel=%s", guild_id, item.channel_id)
                            state.connection_warning_logged_until = now + 20.0
                        await _report_failure(item, "connection_failed")
                        continue

                    failure_stage = "synthesis_failed"
                    current_path, should_cleanup, prepared_playback = await resolved_audio_task
                    if state.generation != generation or not state.accepting:
                        continue
                    edge_stream = self._edge_stream_handle_for_path(current_path)
                    source_kind_for_failure = "fifo" if edge_stream is not None else "arquivo"
                    cd_stream = getattr(self, '_cd_stream_for_path', lambda _: None)(current_path)
                    valid_stream = bool((edge_stream is not None or cd_stream is not None) and os.path.exists(current_path))
                    valid_file = bool(
                        current_path
                        and os.path.isfile(current_path)
                        and os.path.getsize(current_path) > 0
                    )
                    if not (valid_stream or valid_file):
                        logger.warning(
                            "[tts_voice] áudio temporário sumiu antes do playback; descartando item sem resetar voice | guild=%s channel=%s path=%s",
                            guild_id,
                            item.channel_id,
                            current_path,
                        )
                        if prepared_playback is not None:
                            prepared_playback.cleanup()
                        if should_cleanup and current_path:
                            await self._discard_edge_stream_path(current_path)
                        await _report_failure(item, "audio_missing")
                        continue

                    dequeue_started_at = float(getattr(item, "_dequeued_at_monotonic", time.monotonic()))
                    queue_wait_ms = max(0.0, (dequeue_started_at - float(getattr(item, "enqueued_at_monotonic", dequeue_started_at))) * 1000.0)

                    try:
                        failure_stage = "playback_failed"
                        playback_result = await self._play_file_with_recovery(
                            guild,
                            item,
                            vc,
                            current_path,
                            prepared=prepared_playback,
                        )
                        playback_result = _validate_tts_playback_result(playback_result)
                        registrar_reproducao_tts(getattr(self, "bot", None), item, playback_result)
                        playback_started_at = float(playback_result.get("playback_started_at", time.monotonic()) or time.monotonic())
                        first_frame_at = float(playback_result.get("first_frame_at", playback_started_at) or playback_started_at)
                        source_setup_ms = max(0.0, float(playback_result.get("source_setup_ms", 0.0) or 0.0))
                        play_call_ms = max(0.0, float(playback_result.get("play_call_ms", 0.0) or 0.0))
                        playback_duration_ms = max(0.0, float(playback_result.get("playback_ms", 0.0) or 0.0))
                        dispatch_ms = max(0.0, (first_frame_at - dequeue_started_at) * 1000.0)
                        total_to_playback_ms = max(0.0, (first_frame_at - float(getattr(item, "enqueued_at_monotonic", first_frame_at))) * 1000.0)
                        first_frame_observed = bool(playback_result.get("first_frame_observed", False))
                        if first_frame_observed:
                            self._record_latency_sample("total_to_first_frame", total_to_playback_ms)
                            received_at = float(getattr(item, "received_at_monotonic", 0.0) or getattr(item, "enqueued_at_monotonic", first_frame_at))
                            self._record_latency_sample("message_to_first_frame", max(0.0, (first_frame_at - received_at) * 1000.0))
                            source_label = "progressive" if edge_stream is not None else getattr(item, "_tts_audio_origin", "file")
                            call_label = "hot" if bool(getattr(item, "_tts_call_was_hot", False)) else "cold"
                            priority_label = "prefetched" if bool(getattr(item, "_tts_was_prefetched", False)) else "foreground"
                            self._record_latency_sample(
                                f"total_to_first_frame:{getattr(item, '_tts_actual_engine', item.engine)}:{source_label}:{call_label}:{priority_label}",
                                total_to_playback_ms,
                            )
                        else:
                            self._record_latency_sample("total_to_play_call", total_to_playback_ms)
                        self._record_queue_timing(
                            queue_wait_ms=queue_wait_ms,
                            dispatch_ms=dispatch_ms,
                            source_setup_ms=source_setup_ms,
                            play_call_ms=play_call_ms,
                            playback_ms=playback_duration_ms,
                            total_to_playback_ms=total_to_playback_ms,
                        )
                        logger.debug(
                            "[tts_perf] pronto para playback | guild=%s engine=%s queue_wait_ms=%.2f dispatch_ms=%.2f source_setup_ms=%.2f play_call_ms=%.2f total_to_playback_ms=%.2f text_len=%s",
                            guild_id,
                            item.engine,
                            queue_wait_ms,
                            dispatch_ms,
                            source_setup_ms,
                            play_call_ms,
                            total_to_playback_ms,
                            len(item.text or ""),
                        )
                    finally:
                        protected_paths: set[str] = set()
                        if should_cleanup and current_path:
                            await self._discard_edge_stream_path(current_path)
                        if prefetched_audio_task is not None and prefetched_audio_task.done() and not prefetched_audio_task.cancelled():
                            with contextlib.suppress(Exception):
                                prefetched_path, _ = prefetched_audio_task.result()
                                if prefetched_path:
                                    protected_paths.add(prefetched_path)
                        self._schedule_cache_maintenance(state, protected_paths=protected_paths)
                        state.warmed_until = time.monotonic() + TTS_WARM_HOLD_SECONDS

                except Exception as e:
                    cause = e.__cause__
                    voice_connected = False
                    music_active_at_failure = False
                    with contextlib.suppress(Exception):
                        voice_connected = bool(vc is not None and self._voice_client_is_connected(vc))
                    with contextlib.suppress(Exception):
                        music_active_at_failure = bool(self._is_music_active_for_guild(guild_id))
                    # Keep the original exception and safe diagnostic context
                    # in journal; the Discord notice stays generic.
                    logger.warning(
                        "[tts_voice] fala falhou | guild=%s request=%s etapa=%s erro_tipo=%s "
                        "erro=%s causa=%s fonte=%s voice_connected=%s music_active=%s",
                        guild_id, item.request_id, failure_stage, type(e).__name__,
                        _tts_safe_exception_detail(e), _tts_safe_exception_detail(cause),
                        source_kind_for_failure,
                        voice_connected,
                        music_active_at_failure,
                    )
                    await _report_failure(item, failure_stage, e)
                finally:
                    if connect_task is not None and not connect_task.done():
                        connect_task.cancel()
                        await asyncio.gather(connect_task, return_exceptions=True)
                    if resolved_audio_task is not None:
                        await self._abandon_resolved_audio_task(resolved_audio_task)
                    if active_audio_task is not None:
                        if not active_audio_task.done():
                            active_audio_task.cancel()
                            await asyncio.gather(active_audio_task, return_exceptions=True)
                        elif not active_audio_task.cancelled():
                            with contextlib.suppress(Exception):
                                unused_path, temporary = active_audio_task.result()
                                if temporary:
                                    await self._discard_edge_stream_path(unused_path)
                    if prepared_playback is not None:
                        prepared_playback.cleanup()
                    await self._cancel_remote_tts_request(item)
                    self._release_item_audio(item)
                    if getattr(item, "chatbot_is_mirror", False):
                        item.chatbot_mirror_audio = None
                        item.chatbot_mirror_session = None
                        item.chatbot_before_effect = None
                    if state.active_item is item:
                        state.active_item = None
                    if arrival_prefetch_task is not None:
                        if not arrival_prefetch_task.done():
                            arrival_prefetch_task.cancel()
                            with contextlib.suppress(BaseException):
                                await arrival_prefetch_task
                        if arrival_prefetch_task.done() and not arrival_prefetch_task.cancelled():
                            with contextlib.suppress(Exception):
                                arrived_item, arrived_audio_task = arrival_prefetch_task.result()
                                if prefetched_item is None:
                                    prefetched_item = arrived_item
                                    prefetched_audio_task = arrived_audio_task
                                else:
                                    # Só seria possível em uma corrida com uma
                                    # extensão futura de prefetch; devolvemos o
                                    # item sem perder o task_done da fila.
                                    if arrived_audio_task is not None and not arrived_audio_task.done():
                                        arrived_audio_task.cancel()
                                    state.queue.task_done()
                    if fetched_from_queue:
                        state.queue.task_done()
        finally:
            if prefetched_audio_task is not None:
                if not prefetched_audio_task.done():
                    prefetched_audio_task.cancel()
                    await asyncio.gather(prefetched_audio_task, return_exceptions=True)
                if not prefetched_audio_task.cancelled():
                    with contextlib.suppress(Exception):
                        path, temporary = prefetched_audio_task.result()
                        if temporary:
                            await self._discard_edge_stream_path(path)
            if prefetched_item is not None:
                self._release_item_audio(prefetched_item)
                state.queue.task_done()
            if state.worker_task is owner_task:
                state.worker_task = None
                self._cleanup_guild_state_if_idle(guild_id)
