"""Síntese, cache e overlay TTS do Music Agent."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import importlib
import io
import http.client
import json
import math
import os
import queue
import re
import socket
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import discord

from .configuracao import env_float, env_int, truthy
from .estado import GuildMusicState
from .efeitos import filtros_tts
from .mixer_pcm import AgentMixedAudioSource, PCM_FRAME_BYTES
from .utilitarios import safe_id, short_text

_TTS_FFMPEG_BASE_OPTIONS = "-vn -sn -dn -loglevel warning"


def _native_stream_input_options():
    # The native service declares MP3 explicitly; a large generic format probe
    # only delays the first PCM while the provider is still sending its body.
    probe = min(16384, max(32, env_int("TTS_STREAM_FFMPEG_PROBESIZE_BYTES", 512)))
    return f"-nostdin -f mp3 -probesize {probe} -analyzeduration 0"


def _native_tts_enabled():
    return (truthy(os.environ.get("TTS_NATIVE_WORKER"), False)
            or os.environ.get("TTS_BACKEND", "").strip().lower() == "rust")


class _NativeTTSReader(io.RawIOBase):
    """Bounded opaque MP3 relay; closing the reader cancels its native request.

    This transport does not start workers or import any synthesis provider.
    The existing FFmpeg/Discord adapter consumes it on its own feeder thread.
    """

    def __init__(self, body, *, timeout, max_bytes):
        super().__init__()
        self._socket = None
        self._response = None
        self._lock = threading.Lock()
        self._closing = False
        self.path = os.environ.get("TTS_NATIVE_WORKER_SOCKET", "").strip()
        if not self.path:
            raise RuntimeError("TTS_NATIVE_WORKER_SOCKET não configurado no Music Agent")
        if not math.isfinite(timeout) or not 0 < timeout <= 3600 or max_bytes <= 0:
            raise ValueError("prazo ou orçamento TTS nativo inválido")
        self.body = json.dumps(body, ensure_ascii=False, allow_nan=False,
                               separators=(",", ":")).encode("utf-8")
        self.engine = body["engine"]
        self.deadline = time.monotonic() + timeout
        self.max_bytes, self.size = max_bytes, 0
        self.error = None
        self.eof = False
        self.cache_hit = False
        self.audio_format = "mp3"
        self.first_body_at = None
        self.worker_startup_timing_ms = {}

    def readable(self):
        return True

    def _remaining(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("prazo total do TTS nativo esgotado")
        return remaining

    def _open(self):
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        with self._lock:
            if self._closing:
                connection.close()
                raise RuntimeError("TTS nativo cancelado")
            self._socket = connection
        connection.settimeout(self._remaining())
        connection.connect(self.path)
        headers = ("POST /tts-agent/synthesize.stream HTTP/1.1\r\nHost: native-tts\r\n"
                   "Connection: close\r\nContent-Type: application/json\r\n"
                   f"Content-Length: {len(self.body)}\r\n\r\n").encode("ascii")
        connection.sendall(headers + self.body)
        response = http.client.HTTPResponse(connection)
        response.begin()
        with self._lock:
            if self._closing:
                response.close()
                raise RuntimeError("TTS nativo cancelado")
            self._response = response
        if response.status != 200:
            raw = response.read(65537)
            try:
                error = str(json.loads(raw).get("error") or f"HTTP {response.status}")[:512]
            except (ValueError, AttributeError):
                error = f"HTTP {response.status}"
            raise RuntimeError(f"síntese TTS nativa falhou: {error}")
        if (response.getheader("X-Core-Worker-Engine") != self.engine
                or response.getheader("X-Core-Worker-Audio-Format") != "mp3"
                or response.getheader("X-Core-Worker-Stream-Protocol") != "2"
                or not response.chunked):
            raise RuntimeError("resposta TTS nativa retornou engine/formato/protocolo incompatível")
        self.cache_hit = response.getheader("X-Core-Worker-Cache-Hit", "false").lower() == "true"
        for stage, header in (
            ("worker_reported_first_audio", "X-Core-Worker-First-Audio-Ms"),
            ("worker_provider_admission", "X-Core-Worker-Startup-Admission-Ms"),
            ("worker_first_provider_audio", "X-Core-Worker-Startup-Provider-First-Ms"),
        ):
            try:
                value = float(response.getheader(header, ""))
            except ValueError:
                continue
            if math.isfinite(value) and 0 <= value <= 300_000:
                self.worker_startup_timing_ms[stage] = round(value, 2)

    def read(self, size=-1):
        if self.closed or self._closing or self.eof or size == 0:
            return b""
        try:
            if self._response is None:
                self._open()
            self._socket.settimeout(self._remaining())
            chunk = self._response.read1(16384 if size < 0 else min(size, 16384))
            if not chunk:
                self.eof = True
                if not self.size:
                    raise RuntimeError("TTS nativo não enviou áudio")
                return b""
            self.size += len(chunk)
            if self.size > self.max_bytes:
                raise ValueError("áudio TTS nativo excedeu limite de bytes")
            if self.first_body_at is None:
                self.first_body_at = time.monotonic()
            return chunk
        except Exception as error:
            self.error = error
            self.eof = True
            self.close()
            return b""

    def close(self):
        with self._lock:
            self._closing = True
            connection, self._socket = self._socket, None
            response, self._response = self._response, None
        # Shutdown wakes a blocked feeder before closing its buffered file.
        if connection is not None:
            with contextlib.suppress(OSError):
                connection.shutdown(socket.SHUT_RDWR)
        if response is not None:
            with contextlib.suppress(OSError):
                response.close()
        if connection is not None:
            connection.close()
        super().close()


class _TimedTTSSource(discord.AudioSource):
    def __init__(self, source, *, started, reader=None, buffered=False):
        self.source, self.started, self.reader = source, started, reader
        self.first_frame_ms = None
        self.first_pcm_ready_at = None
        self.first_pcm_signal_at = None
        self.first_voice_packet_at = None
        self._signal_read = None
        self._packet_trace_enabled = False
        self.closed = False
        self.error = None
        self.finished = False
        self.frames = queue.Queue(maxsize=25) if buffered else None
        self.ready = threading.Event()
        if buffered:
            threading.Thread(target=self._fill, name='tts-pcm-reader', daemon=True).start()

    def _fill(self):
        saw_pcm = False
        try:
            while not self.closed:
                frame = self.source.read()
                if not frame:
                    # FFmpegPCMAudio não propaga stderr pelo read(). Antes, um
                    # decoder que morria por filtergraph inválido colocava EOF
                    # na fila, marcava ``ready`` e o pedido parecia ter tocado
                    # em silêncio. Exija ao menos um frame PCM real.
                    if self.reader is not None and self.reader.error is not None:
                        self.error = RuntimeError("síntese progressiva incompleta")
                        self.error.__cause__ = self.reader.error
                        self.ready.set()
                    elif not saw_pcm:
                        self.error = RuntimeError("decoder TTS encerrou sem produzir PCM")
                        self.ready.set()
                    break
                saw_pcm = True
                self._observe_pcm(frame)
                while not self.closed:
                    try:
                        self.frames.put(frame, timeout=.1)
                        self.ready.set()
                        break
                    except queue.Full:
                        continue
        except Exception as error:
            self.error = error
            self.ready.set()
        finally:
            self.finished = True
            self.ready.set()

    def _observe_pcm(self, frame):
        if self.first_pcm_signal_at is not None or len(frame) != PCM_FRAME_BYTES or sys.byteorder != "little":
            return
        is_opus = getattr(self.source, "is_opus", None)
        if not callable(is_opus) or is_opus():
            return
        if self.first_pcm_ready_at is None:
            self.first_pcm_ready_at = time.monotonic()
        if self.first_pcm_signal_at is None and self._has_pcm_signal(frame):
            self.first_pcm_signal_at = time.monotonic()

    @staticmethod
    def _has_pcm_signal(frame):
        samples = memoryview(frame).cast("h")
        return sum(value * value for value in samples) >= len(samples) * 32**2

    def startup_timing(self):
        times = dict(getattr(self.reader, "worker_startup_timing_ms", {}))
        for name, at in (
            ("first_mp3_body", getattr(self.reader, "first_body_at", None)),
            ("first_pcm_ready", self.first_pcm_ready_at),
            ("first_pcm_signal", self.first_pcm_signal_at),
            ("first_voice_packet", self.first_voice_packet_at),
        ):
            if at is not None:
                elapsed = (at - self.started) * 1000
                if math.isfinite(elapsed) and 0 <= elapsed <= 300_000:
                    times[name] = round(elapsed, 2)
        return times

    def read(self):
        self._signal_read = None
        if self.closed:
            return b''
        if self.frames is None:
            frame = self.source.read()
        else:
            try:
                frame = self.frames.get_nowait()
            except queue.Empty:
                if self.error:
                    raise self.error
                if self.finished:
                    return b''
                return bytes(3840)  # keep the music clock running during provider stalls
        if not frame and self.reader is not None and self.reader.error is not None:
            raise RuntimeError('síntese progressiva incompleta') from self.reader.error
        if frame and self.first_frame_ms is None:
            self.first_frame_ms = (time.monotonic() - self.started) * 1000
        if frame and self.frames is None:
            self._observe_pcm(frame)
        if (frame and self._packet_trace_enabled and self.first_voice_packet_at is None and self.first_pcm_signal_at is not None
                and len(frame) == PCM_FRAME_BYTES and self._has_pcm_signal(frame)):
            self._signal_read = threading.get_ident()
        return frame

    def is_opus(self):
        return self.source.is_opus()

    def cleanup(self):
        if self.closed:
            return
        self.closed = True
        if self.reader is not None:
            self.reader.close()
        self.source.cleanup()


@contextlib.contextmanager
def _trace_direct_tts_packet(voice_client, source):
    """Time successful UDP send of this TTS source's first PCM with signal."""
    connection = getattr(voice_client, "_connection", None)
    send = getattr(connection, "send_packet", None)
    if not callable(send) or not isinstance(source, _TimedTTSSource):
        yield
        return

    def traced(packet):
        matches = (source._signal_read == threading.get_ident()
                   and getattr(voice_client, "source", None) is source
                   and getattr(voice_client, "_connection", None) is connection)
        if matches:
            source._signal_read = None
        result = send(packet)
        if matches and source.first_voice_packet_at is None:
            source.first_voice_packet_at = time.monotonic()
        return result

    try:
        connection.send_packet = traced
    except (AttributeError, TypeError):
        yield
        return
    source._packet_trace_enabled = True
    try:
        yield
    finally:
        source._packet_trace_enabled = False
        source._signal_read = None
        if getattr(connection, "send_packet", None) is traced:
            with contextlib.suppress(AttributeError, TypeError):
                connection.send_packet = send


def _native_partial_playback_result(source, *, engine, audio_format, started, direct_tts=False):
    """A completed first PCM read forbids replaying a failed native stream."""
    first = getattr(source, "first_frame_ms", None)
    if (not isinstance(getattr(source, "reader", None), _NativeTTSReader)
            or isinstance(first, bool) or not isinstance(first, (int, float))
            or not math.isfinite(first) or first < 0):
        return None
    return {"ok": False, "partial_playback": True, "native_stream": True,
            "first_frame_observed": True, "first_frame_ms": first,
            "engine": engine, "audio_format": audio_format or "mp3", "direct_tts": direct_tts,
            "startup_timing_ms": _startup_timing(source),
            "elapsed_ms": round(max(0.0, time.monotonic() - started) * 1000, 1),
            "error": "fluxo TTS nativo interrompido após o primeiro áudio; não reproduzir novamente"}


def _existing_voice_unavailable(body):
    return {"ok": False, "error": "existing_voice_unavailable", "first_frame_observed": False,
            "tts_request_id": str(body.get("tts_request_id") or "")[:80]}


def _startup_timing(source):
    return source.startup_timing() if isinstance(source, _TimedTTSSource) else {}


def _schedule_tts_prune(callback, path):
    global _TTS_MAINTENANCE_PENDING, _TTS_MAINTENANCE_RUNNING
    with _TTS_MAINTENANCE_LOCK:
        _TTS_MAINTENANCE_PENDING = callback, path
        if _TTS_MAINTENANCE_RUNNING:
            return
        _TTS_MAINTENANCE_RUNNING = True
    def run():
        global _TTS_MAINTENANCE_PENDING, _TTS_MAINTENANCE_RUNNING
        while True:
            with _TTS_MAINTENANCE_LOCK:
                current = _TTS_MAINTENANCE_PENDING
                _TTS_MAINTENANCE_PENDING = None
                if current is None:
                    _TTS_MAINTENANCE_RUNNING = False
                    return
            with contextlib.suppress(Exception):
                current[0](protected=current[1])
    try:
        _TTS_MAINTENANCE_POOL.submit(run)
    except RuntimeError:
        with _TTS_MAINTENANCE_LOCK:
            _TTS_MAINTENANCE_RUNNING = False
            _TTS_MAINTENANCE_PENDING = None


_TTS_MAINTENANCE_LOCK = threading.Lock()
_TTS_MAINTENANCE_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="music-cache-prune")
_TTS_MAINTENANCE_PENDING = None
_TTS_MAINTENANCE_RUNNING = False
_TTS_CACHE_TOUCHES = {}


class _MixerUnavailable(RuntimeError):
    """O mixer ficou indisponível antes da reserva do TTS."""


class TTSMixin:
    def _native_tts_reader(self, body, *, text, engine, key):
        aliases = {"edge_tts": "edge", "google": "gtts", "google_tts": "gtts",
                   "googlecloud": "gtts", "google_cloud": "gtts", "gcloud": "gtts"}
        engine = aliases.get(engine, engine)
        if engine not in {"edge", "gtts"}:
            raise ValueError(f"engine {engine} indisponível para síntese no Music Agent nativo; envie áudio pré-sintetizado")
        timeout = max(1.0, min(90.0, float(body.get("timeout_seconds") or 30)))
        limit = max(1024, int(env_float("MUSIC_AGENT_TTS_MAX_B64_BYTES", 8 * 1024 * 1024)))
        if body.get("max_audio_bytes") is not None:
            requested_limit = body["max_audio_bytes"]
            if isinstance(requested_limit, bool) or not isinstance(requested_limit, int) or requested_limit <= 0:
                raise ValueError("max_audio_bytes TTS nativo deve ser um inteiro positivo")
            limit = min(limit, requested_limit)
        payload = {"engine": engine, "text": text,
                   "voice": str(body.get("voice") or "pt-BR-FranciscaNeural"),
                   "language": self._normalize_tts_language(body.get("language")),
                   "rate": self._normalize_edge_rate(body.get("rate")),
                   "pitch": self._normalize_edge_pitch(body.get("pitch")),
                   "tld": str(body.get("tld") or "com"),
                   "timeout_seconds": timeout, "max_audio_bytes": limit,
                   "cache_mode": body.get("cache_mode") or "prefer"}
        if key:
            payload["cache_key"] = key
        if body.get("cache_only"):
            payload["cache_only"] = body["cache_only"]
        for option in ("startup_segments", "startup_async_cache"):
            if body.get(option) is True:
                payload[option] = True
        if not self._tts_cache_enabled():
            payload["cache_only"] = (payload.get("cache_only") is True
                                     or str(payload["cache_mode"]).strip().lower() in {"only", "cache_only"})
            payload["cache_mode"] = "bypass"
        return _NativeTTSReader(payload, timeout=timeout, max_bytes=limit)

    async def _synthesize_native_tts_file(self, body, target, *, text, engine, key):
        reader = self._native_tts_reader(body, text=text, engine=engine, key=key)

        def materialize():
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(prefix=target.name + ".native-", dir=target.parent,
                                                  delete=False) as output:
                    temporary = Path(output.name)
                    while True:
                        chunk = reader.read(16384)
                        if not chunk:
                            break
                        output.write(chunk)
                if reader.error is not None:
                    raise RuntimeError("síntese TTS nativa incompleta") from reader.error
                if not reader.size:
                    raise RuntimeError("TTS nativo não gerou áudio")
                os.replace(temporary, target)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)

        task = asyncio.create_task(asyncio.to_thread(materialize))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            reader.close()
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not task.cancelled():
                task.exception()
            raise
        finally:
            reader.close()
        body["audio_format"] = reader.audio_format
        body["tts_cache_hit"] = reader.cache_hit
        return f"{reader.engine}-cache" if reader.cache_hit else reader.engine

    async def _finish_tts_voice_session(
        self, guild_id: int, st: GuildMusicState, player: Any, *, previous_mode: str, source: str = "tts_end"
    ) -> None:
        """Restaura a política de saída só depois da última fala na sessão."""
        if st.player is not player:
            return
        audio_source = getattr(player, "source", None)
        pending = getattr(audio_source, "has_pending_tts", None)
        if callable(pending) and pending():
            return
        if st.current is not None or st.queue:
            self._set_voice_session_mode(st, "music_active", reason="tts_end_music_pending")
        elif not self._voice_client_is_connected(player):
            self._set_voice_session_mode(st, "disconnected", reason="tts_end_voice_lost")
        elif previous_mode in {"music_active", "music_idle_grace"} and (self._voice_human_count(st) or 0) > 0:
            # O prazo musical recomeça ao término da fala, para não cortá-la.
            self._schedule_idle_disconnect(guild_id)
        else:
            self._set_voice_session_mode(st, "voice_idle", reason="tts_end")
        await self._refresh_voice_presence_policy(guild_id, source=source)

    def _normalize_tts_language(self, value: Any) -> str:
        raw = str(value or "pt-br").strip().lower().replace("_", "-")
        if raw in {"pt", "ptbr", "pt-br", "br"}:
            return "pt-br"
        if raw in {"en", "en-us", "us"}:
            return "en"
        return raw or "pt-br"

    def _normalize_edge_rate(self, value: Any) -> str:
        raw = str(value or "+0%").strip() or "+0%"
        if re.match(r"^[+-]?\d+%$", raw):
            return raw if raw.startswith(("+", "-")) else "+" + raw
        return "+0%"

    def _normalize_edge_pitch(self, value: Any) -> str:
        raw = str(value or "+0Hz").strip() or "+0Hz"
        if re.match(r"^[+-]?\d+Hz$", raw, re.I):
            return raw if raw.startswith(("+", "-")) else "+" + raw
        return "+0Hz"

    def _tts_ffmpeg_options_from_body(
        self, body: dict[str, Any], *, engine: object | None = None
    ) -> tuple[str, str]:
        effect_filter = filtros_tts(
            engine=body.get("engine") if engine is None else engine,
            nightcore_level=body.get("advanced_nightcore_level", 0),
            slowed_level=body.get("advanced_slowed_level", 0),
            reverb_level=body.get("advanced_reverb_level", 0),
        )
        if effect_filter:
            return f"{_TTS_FFMPEG_BASE_OPTIONS} -af {effect_filter}", effect_filter
        return _TTS_FFMPEG_BASE_OPTIONS, ""

    def _tts_cache_enabled(self) -> bool:
        return truthy(os.getenv("MUSIC_AGENT_TTS_CACHE_ENABLED"), truthy(os.getenv("PHONE_WORKER_TTS_AGENT_CACHE_ENABLED"), True))

    def _tts_cache_root(self) -> Path:
        configured = str(os.getenv("MUSIC_AGENT_TTS_CACHE_DIR") or os.getenv("PHONE_WORKER_TTS_CACHE_DIR") or "").strip()
        if configured:
            return Path(configured).expanduser()
        return Path.home() / "phone-worker" / "cache" / "tts"

    def _tts_cache_limits(self) -> tuple[int, int]:
        max_mb = max(16, min(32768, env_int("MUSIC_AGENT_TTS_CACHE_MAX_MB", env_int("PHONE_WORKER_TTS_CACHE_MAX_MB", 4096))))
        max_files = max(64, min(100000, env_int("MUSIC_AGENT_TTS_CACHE_MAX_FILES", env_int("PHONE_WORKER_TTS_CACHE_MAX_FILES", 20000))))
        return max_mb * 1024 * 1024, max_files

    def _sanitize_tts_cache_key(self, raw: Any) -> str:
        key = re.sub(r"[^a-z0-9_\-]", "", str(raw or "").strip().lower())
        if len(key) < 16:
            raise ValueError("cache_key curta")
        return key[:96]

    def _tts_cache_path(self, key: str, audio_format: str) -> Path:
        fmt = str(audio_format or "mp3").strip().lower().replace(".", "")
        if fmt in {"wave", "wav"}:
            fmt = "wav"
        elif fmt in {"ogg", "opus"}:
            fmt = "ogg"
        else:
            fmt = "mp3"
        return self._tts_cache_root() / f"{key}.{fmt}"

    def _find_tts_cache_file(self, key: str) -> tuple[Path | None, str]:
        root = self._tts_cache_root()
        for fmt in ("mp3", "wav", "ogg"):
            path = root / f"{key}.{fmt}"
            try:
                if path.exists() and path.stat().st_size > 0:
                    return path, fmt
            except Exception:
                continue
        return None, ""

    def _touch_tts_cache_file(self, path: Path) -> None:
        now = time.monotonic()
        key = str(path)
        with _TTS_MAINTENANCE_LOCK:
            if now - _TTS_CACHE_TOUCHES.get(key, -60) < 30:
                return
            if len(_TTS_CACHE_TOUCHES) >= 4096:
                _TTS_CACHE_TOUCHES.pop(next(iter(_TTS_CACHE_TOUCHES)))
            _TTS_CACHE_TOUCHES[key] = now
        with contextlib.suppress(OSError):
            os.utime(path, None)

    def _prune_tts_cache(self, *, protected: Path | None = None) -> None:
        import fcntl
        root = self._tts_cache_root()
        max_bytes, max_files = self._tts_cache_limits()
        stats = []
        with contextlib.suppress(OSError):
            with os.scandir(root) as entries:
                for entry in entries:
                    if Path(entry.name).suffix not in {'.mp3', '.wav', '.ogg'} or not entry.is_file(follow_symlinks=False):
                        continue
                    with contextlib.suppress(OSError):
                        st = entry.stat(follow_symlinks=False)
                        stats.append((st.st_mtime, st.st_size, entry.path))
        count, total = len(stats), sum(row[1] for row in stats)
        if count <= max_files and total <= max_bytes:
            return
        fresh = time.time() - 180
        for mtime, size, path in sorted(stats):
            if count <= max_files and total <= max_bytes:
                break
            if mtime > fresh or protected is not None and path == str(protected):
                continue
            try:
                with open(path, 'rb') as handle:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    before, current = os.fstat(handle.fileno()), os.stat(path)
                    if (before.st_dev, before.st_ino) != (current.st_dev, current.st_ino):
                        continue
                    os.unlink(path)
                    count -= 1
                    total -= size
            except OSError:
                continue

    def _tts_cache_key_for_body(self, body: dict[str, Any], *, engine: str, text: str) -> str:
        requested_engine = str(body.get("engine") or engine or "gtts").strip().lower().replace("-", "_") or "gtts"
        aliases = {"google": "gtts", "google_tts": "gtts", "googlecloud": "gtts", "google_cloud": "gtts", "gcloud": "gtts", "edge_tts": "edge"}
        requested_engine = aliases.get(requested_engine, requested_engine)
        normalized_engine = aliases.get(str(engine or requested_engine).strip().lower().replace("-", "_"), str(engine or requested_engine).strip().lower().replace("-", "_"))
        provided = str(body.get("cache_key") or "").strip()
        if provided and requested_engine == normalized_engine:
            with contextlib.suppress(Exception):
                return self._sanitize_tts_cache_key(provided)
        normalized_text = str(text or "").strip()
        if engine == "edge":
            voice = str(body.get("voice") or "pt-BR-FranciscaNeural").strip() or "pt-BR-FranciscaNeural"
            payload = f"edge|{voice}|{self._normalize_edge_rate(body.get('rate'))}|{self._normalize_edge_pitch(body.get('pitch'))}|{normalized_text}"
        else:
            language = self._normalize_tts_language(body.get("language"))
            payload = f"gtts|{language}|{body.get('tld') or 'com'}|{normalized_text}"
        return hashlib.sha256(("tts-v2|" + payload).encode("utf-8")).hexdigest()

    def _tts_cache_mode_allows_read(self, body: dict[str, Any]) -> bool:
        mode = str(body.get("cache_mode") or "prefer").strip().lower()
        return mode not in {"0", "false", "off", "disabled", "none", "bypass", "refresh"}

    def _tts_cache_mode_allows_store(self, body: dict[str, Any]) -> bool:
        mode = str(body.get("cache_mode") or "prefer").strip().lower()
        return mode not in {"0", "false", "off", "disabled", "none", "bypass", "no_store"}

    def _try_read_tts_cache_to_target(self, *, key: str, target: Path, body: dict[str, Any]) -> bool:
        path, audio_format = self._find_tts_cache_file(key)
        if path is None:
            return False
        data = path.read_bytes()
        if not data:
            return False
        max_bytes = max(1024, int(env_float("MUSIC_AGENT_TTS_MAX_B64_BYTES", 8 * 1024 * 1024)))
        if len(data) > max_bytes:
            return False
        target.write_bytes(data)
        body["audio_format"] = audio_format
        body["tts_cache_hit"] = True
        self._touch_tts_cache_file(path)
        self.log("tts_cache_hit", engine=str(body.get("engine") or ""), file=path.name, bytes=len(data))
        return True

    def _store_tts_cache_bytes(self, *, key: str, data: bytes, audio_format: str, engine: str) -> None:
        if not key or not data:
            return
        path = self._tts_cache_path(key, audio_format)
        tmp = path.with_suffix(path.suffix + f".tmp-{os.getpid()}-{threading.get_ident()}")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_bytes(data)
            os.replace(tmp, path)
            self._touch_tts_cache_file(path)
            _schedule_tts_prune(self._prune_tts_cache, path)
            self.log("tts_cache_store", engine=engine, file=path.name, bytes=len(data))
        except Exception as exc:
            self.log("tts_cache_store_failed", engine=engine, error=f"{type(exc).__name__}: {short_text(exc, 120)}")
        finally:
            with contextlib.suppress(Exception):
                tmp.unlink()

    async def _synthesize_tts_file(self, body: dict[str, Any], target: Path) -> str:
        text = short_text(body.get("text") or body.get("content") or "", 1600)
        if not text:
            raise ValueError("texto TTS vazio")
        engine = str(body.get("engine") or "gtts").strip().lower().replace("-", "_")
        if engine in {"google", "google_tts", "googlecloud", "google_cloud", "gcloud"}:
            engine = "gtts"
        if _native_tts_enabled():
            if engine == "edge_tts":
                engine = "edge"
            key = self._tts_cache_key_for_body(body, engine=engine, text=text) if self._tts_cache_enabled() else ""
            return await self._synthesize_native_tts_file(body, target, text=text, engine=engine, key=key)
        cache_key = ""
        if self._tts_cache_enabled():
            with contextlib.suppress(Exception):
                cache_key = self._tts_cache_key_for_body(body, engine=engine, text=text)
            if cache_key and self._tts_cache_mode_allows_read(body) and self._try_read_tts_cache_to_target(key=cache_key, target=target, body=body):
                return f"{engine}-cache"
        audio_format = "mp3"
        try:
            transport = importlib.import_module('tts_transport')
        except ImportError:
            transport = None
        if transport is not None:
            stream = transport.AudioStream(engine=engine, text=text,
                voice=str(body.get('voice') or 'pt-BR-FranciscaNeural'),
                language=self._normalize_tts_language(body.get('language')),
                rate=self._normalize_edge_rate(body.get('rate')),
                pitch=self._normalize_edge_pitch(body.get('pitch')),
                tld=str(body.get('tld') or 'com'), timeout=float(body.get('timeout_seconds') or 30))
            try:
                data = await asyncio.to_thread(lambda: b''.join(stream))
            finally:
                stream.close()
        elif engine == 'edge':
            import edge_tts
            communicate = edge_tts.Communicate(text=text, voice=str(body.get('voice') or 'pt-BR-FranciscaNeural'),
                rate=self._normalize_edge_rate(body.get('rate')), pitch=self._normalize_edge_pitch(body.get('pitch')),
                connect_timeout=4, receive_timeout=15)
            chunks = []
            async for chunk in communicate.stream():
                if chunk.get('type') == 'audio' and chunk.get('data'):
                    chunks.append(chunk['data'])
            data = b''.join(chunks)
        else:
            from gtts import gTTS
            def synthesize():
                buffer = io.BytesIO()
                gTTS(text=text, lang=self._normalize_tts_language(body.get('language')), timeout=(3.5, 8)).write_to_fp(buffer)
                return buffer.getvalue()
            data = await asyncio.to_thread(synthesize)
        if not data:
            raise RuntimeError("TTS não gerou áudio")
        target.write_bytes(data)
        body.setdefault("audio_format", audio_format)
        if cache_key and self._tts_cache_enabled() and self._tts_cache_mode_allows_store(body):
            self._store_tts_cache_bytes(key=cache_key, data=data, audio_format=str(body.get("audio_format") or audio_format), engine=engine)
        return engine

    def _tts_requests(self):
        if not hasattr(self, '_active_tts_requests'):
            self._active_tts_requests = {}
            self._cancelled_tts_requests = {}
        return self._active_tts_requests

    async def _run_tts_request(self, body, *, direct):
        active = self._tts_requests()
        now = time.monotonic()
        self._cancelled_tts_requests = {key: when for key, when in self._cancelled_tts_requests.items() if now - when < 60}
        request = str(body.get('tts_request_id') or '')[:80]
        strict = body.get('require_existing_voice') is True
        key = (safe_id(body.get('guild_id')), request)
        if request and key in self._cancelled_tts_requests:
            return {'ok': False, 'cancelled': True, 'error': 'TTS cancelado antes da admissão'}
        if request and key in active:
            return {'ok': False, 'error': 'pedido TTS já está ativo'}
        owner = asyncio.current_task()
        if request:
            active[key] = owner
        try:
            result = await (self.cmd_voice_tts(body) if direct else self.cmd_tts(body))
            if strict:
                result['tts_request_id'] = request
            return result
        finally:
            if active.get(key) is owner:
                active.pop(key, None)

    async def cmd_cancel_tts(self, body):
        active = self._tts_requests()
        request = str(body.get('tts_request_id') or '')[:80]
        if not request:
            return {'ok': False, 'error': 'tts_request_id obrigatório'}
        key = (safe_id(body.get('guild_id')), request)
        if len(self._cancelled_tts_requests) >= 256:
            self._cancelled_tts_requests.pop(next(iter(self._cancelled_tts_requests)))
        self._cancelled_tts_requests[key] = time.monotonic()
        task = active.get(key)
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return {'ok': True, 'cancelled': True, 'tts_request_id': request}

    async def _buffer_tts_source(self, source, *, started, timeout, reader=None):
        timed = _TimedTTSSource(source, started=started, reader=reader, buffered=True)
        try:
            ready = await asyncio.to_thread(timed.ready.wait, min(20.0, max(1.0, float(timeout))))
            if not ready or timed.error:
                raise RuntimeError('TTS não preparou o primeiro PCM') from timed.error
            return timed
        except BaseException:
            timed.cleanup()
            raise

    async def _prepare_tts_source(self, body, target, *, started):
        text = str(body.get('text') or body.get('content') or '').strip()
        if not text or len(text) > 1600:
            raise ValueError('tamanho de texto TTS inválido')
        engine = str(body.get('engine') or 'gtts').lower().replace('-', '_')
        if engine in {'google', 'google_tts', 'googlecloud', 'google_cloud', 'gcloud'}:
            engine = 'gtts'
        if _native_tts_enabled() and engine == 'edge_tts':
            engine = 'edge'
        ffmpeg_options, _ = self._tts_ffmpeg_options_from_body(body, engine=engine)
        key = self._tts_cache_key_for_body(body, engine=engine, text=text) if self._tts_cache_enabled() else ''
        if _native_tts_enabled():
            reader = self._native_tts_reader(body, text=text, engine=engine, key=key)
            timed = None
            try:
                source = discord.FFmpegPCMAudio(reader, pipe=True, executable=self.ffmpeg_executable,
                    before_options=_native_stream_input_options(),
                    options=ffmpeg_options)
                timed = await self._buffer_tts_source(source, started=started, reader=reader,
                                                      timeout=body.get('timeout_seconds') or 30)
                body["audio_format"] = reader.audio_format
                body["tts_cache_hit"] = reader.cache_hit
                return timed, f"{reader.engine}-cache" if reader.cache_hit else reader.engine
            except BaseException:
                reader.close()
                if timed is not None:
                    timed.cleanup()
                raise
        cache_hit = key and self._tts_cache_mode_allows_read(body) and await asyncio.to_thread(
            self._try_read_tts_cache_to_target, key=key, target=target, body=body)
        if cache_hit:
            source = discord.FFmpegPCMAudio(str(target), executable=self.ffmpeg_executable,
                before_options='-nostdin', options=ffmpeg_options)
            return await self._buffer_tts_source(source, started=started, timeout=body.get('timeout_seconds') or 30), f'{engine}-cache'
        try:
            transport = importlib.import_module('tts_transport')
        except ImportError:
            await self._synthesize_tts_file(body, target)
            source = discord.FFmpegPCMAudio(str(target), executable=self.ffmpeg_executable,
                before_options='-nostdin', options=ffmpeg_options)
            return await self._buffer_tts_source(source, started=started, timeout=body.get('timeout_seconds') or 30), engine

        provider_module = {'gtts': 'gtts', 'edge': 'edge_tts'}.get(engine)
        if provider_module:
            try:
                importlib.import_module(provider_module)
            except Exception as exc:
                raise RuntimeError(
                    f"provider TTS {engine} indisponível no Music Agent; envie áudio pré-sintetizado"
                ) from exc

        stream = transport.AudioStream(engine=engine, text=text,
            voice=str(body.get('voice') or 'pt-BR-FranciscaNeural'),
            language=self._normalize_tts_language(body.get('language')),
            rate=self._normalize_edge_rate(body.get('rate')), pitch=self._normalize_edge_pitch(body.get('pitch')),
            tld=str(body.get('tld') or 'com'), timeout=float(body.get('timeout_seconds') or 30))
        publish = None
        if key and self._tts_cache_mode_allows_store(body):
            publish = lambda data: self._store_tts_cache_bytes(key=key, data=data, audio_format='mp3', engine=engine)
        reader = transport.AudioReader(stream, on_complete=publish)
        timed = None
        try:
            source = discord.FFmpegPCMAudio(reader, pipe=True, executable=self.ffmpeg_executable,
                before_options='-nostdin -f mp3 -probesize 32768 -analyzeduration 0',
                options=ffmpeg_options)
            timed = await self._buffer_tts_source(source, started=started, reader=reader, timeout=body.get('timeout_seconds') or 30)
            return timed, engine
        except BaseException:
            reader.close()
            if timed is not None:
                timed.cleanup()
            raise

    async def cmd_tts(self, body: dict[str, Any], *, _allow_direct_fallback: bool = True) -> dict[str, Any]:
        guild_id = safe_id(body.get("guild_id"))
        strict = body.get("require_existing_voice") is True
        if strict and not self._tts_existing_voice_client(body):
            return _existing_voice_unavailable(body)
        st = self.states.setdefault(guild_id, GuildMusicState(guild_id=guild_id))
        self._update_auto_leave_from_body(st, body)
        player = st.player
        source = getattr(player, "source", None) if player is not None else None
        if st.current is None and guild_id and (
            not isinstance(source, AgentMixedAudioSource)
            or bool(getattr(source, "_closed", False))
            or not bool(getattr(player, "is_playing", lambda: False)())
        ):
            # A música acabou, mas o agente ainda pode ser dono da call. TTS
            # direto reaproveita essa sessão sem criar um VoiceClient na VPS.
            if not _allow_direct_fallback:
                raise _MixerUnavailable("mixer de voz encerrado antes do TTS")
            return await self.cmd_voice_tts(body)
        if not guild_id or player is None:
            return {"ok": False, "error": "sem sessão de voz ativa no worker", "state": st.public()}
        if not isinstance(source, AgentMixedAudioSource):
            return {"ok": False, "error": "sessão atual não suporta TTS no worker sem interromper música", "state": st.public()}
        timeout = max(1.0, min(90.0, float(body.get("timeout_seconds") or 30.0)))
        started = time.monotonic()
        engine = "worker"
        tts_source = None
        future = None
        reserved = False
        previous_mode = str(st.voice_session_mode or "disconnected")
        reserve = getattr(source, "reserve_tts", None)
        if callable(reserve):
            try:
                reserve()
            except RuntimeError as exc:
                if st.current is None:
                    if not _allow_direct_fallback:
                        raise _MixerUnavailable("mixer de voz encerrado antes do TTS") from exc
                    return await self.cmd_voice_tts(body)
                raise
            reserved = True
        if st.current is None:
            self._cancel_idle_disconnect(guild_id)
            self._cancel_voice_presence_disconnect(guild_id)
            self._set_voice_session_mode(st, "tts_active", reason="idle_overlay_tts_start")
        st.ducked = True
        st.updated_at = time.time()
        try:
            with tempfile.TemporaryDirectory(prefix="music-agent-tts-") as tmp:
                path = Path(tmp) / "tts.mp3"
                audio_url = str(body.get("audio_url") or body.get("url") or "").strip()
                audio_b64 = str(body.get("audio_b64") or body.get("audioBase64") or "").strip()
                tts_input = ""
                if audio_url.startswith(("http://", "https://", "file://")):
                    tts_input = audio_url
                    engine = str(body.get("engine") or "prebuilt-url").strip() or "prebuilt-url"
                elif audio_b64:
                    try:
                        raw = base64.b64decode(audio_b64.encode("ascii"), validate=True)
                    except Exception as exc:
                        raise ValueError(f"audio_b64 inválido: {type(exc).__name__}") from exc
                    max_bytes = max(1024, int(env_float("MUSIC_AGENT_TTS_MAX_B64_BYTES", 8 * 1024 * 1024)))
                    if len(raw) > max_bytes:
                        raise ValueError("áudio TTS grande demais para o Music Agent")
                    path.write_bytes(raw)
                    tts_input = str(path)
                    engine = str(body.get("engine") or "prebuilt-b64").strip() or "prebuilt-b64"
                else:
                    tts_source, engine = await self._prepare_tts_source(body, path, started=started)
                if tts_source is None:
                    ffmpeg_options, _ = self._tts_ffmpeg_options_from_body(body)
                    tts_source = await self._buffer_tts_source(
                        discord.FFmpegPCMAudio(tts_input, executable=self.ffmpeg_executable,
                            before_options="-nostdin", options=ffmpeg_options),
                        started=started, timeout=timeout,
                    )
                if strict and (self._tts_existing_voice_client(body) is not player
                               or getattr(player, "source", None) is not source):
                    return _existing_voice_unavailable(body)
                future = source.add_tts(tts_source, volume=max(0.0, min(2.0, env_float("MUSIC_AGENT_TTS_VOLUME", 1.0))))
                self.log("tts_overlay_start", guild_id=guild_id, engine=engine, chars=len(str(body.get("text") or "")), prebuilt=bool(audio_url or audio_b64))
                await asyncio.wait_for(future, timeout=timeout)
        except Exception as exc:
            self.log("tts_overlay_interrupted", guild_id=guild_id, error=f"{type(exc).__name__}: {short_text(exc, 180)}")
            if strict or not _allow_direct_fallback:
                partial = _native_partial_playback_result(
                    tts_source, engine=engine, audio_format="mp3", started=started)
                if partial is not None:
                    return partial
            elif body.get("command_id") and getattr(tts_source, "first_frame_ms", None) is not None:
                # dispatch só guarda resultados retornados. Uma exceção aqui
                # liberaria outra cópia do mesmo comando para tocar do início.
                return {"ok": False, "partial_playback": True,
                        "first_frame_observed": True, "first_frame_ms": tts_source.first_frame_ms,
                        "engine": engine, "error": "TTS interrompido após o início da reprodução"}
            raise
        finally:
            if future is not None:
                source.cancel_tts(future)
            if tts_source is not None:
                tts_source.cleanup()
            if reserved:
                source.release_tts()
            has_tts = getattr(source, "has_tts", None)
            st.ducked = bool(has_tts()) if callable(has_tts) else False
            st.updated_at = time.time()
            if st.current is None:
                await self._finish_tts_voice_session(guild_id, st, player, previous_mode=previous_mode)
            else:
                await self._refresh_voice_presence_policy(guild_id, source="tts_end")
        elapsed_ms = max(0.0, (time.monotonic() - started) * 1000.0)
        self.log("tts_overlay_done", guild_id=guild_id, elapsed_ms=round(elapsed_ms, 1))
        return {"ok": True, "engine": engine, "playback_ms": round(elapsed_ms, 1), "first_frame_observed": tts_source.first_frame_ms is not None, "first_frame_ms": tts_source.first_frame_ms,
                "startup_timing_ms": _startup_timing(tts_source),
                "native_stream": isinstance(getattr(tts_source, "reader", None), _NativeTTSReader), "state": st.public()}

    @contextlib.asynccontextmanager
    async def _direct_voice_with_prepared_tts(self, guild_id, body, *, started, existing_voice=None):
        """Overlap a cold voice connection with native MP3 preparation.

        The caller enters only after its guild lock and music ownership checks.
        A bounded PCM reader keeps decoding off the voice thread. Its task and
        physical input are reclaimed even if the voice connection fails.
        """
        if existing_voice is not None:
            yield existing_voice, False, None
            return
        engine = str(body.get("engine") or "gtts").strip().lower().replace("-", "_")
        native_stream = (_native_tts_enabled()
                         and engine in {"edge", "edge_tts", "gtts", "google", "google_tts", "googlecloud", "google_cloud", "gcloud"}
                         and not str(body.get("audio_url") or body.get("url") or "").strip()
                         and not (body.get("audio_b64") or body.get("audioBase64")))
        preparation = None
        temporary_context = (tempfile.TemporaryDirectory(prefix="music-agent-tts-prepare-")
                             if native_stream else contextlib.nullcontext(None))
        with temporary_context as temporary:
            if native_stream:
                preparation = asyncio.create_task(self._prepare_tts_source(
                    body, Path(temporary) / "tts.mp3", started=started))
            try:
                voice_client, created = await self._ensure_direct_voice_client(guild_id)
                yield voice_client, created, preparation
            finally:
                if preparation is not None:
                    if not preparation.done():
                        preparation.cancel()
                    result = (await asyncio.gather(preparation, return_exceptions=True))[0]
                    if isinstance(result, tuple):
                        # _TimedTTSSource.cleanup is idempotent. The normal
                        # playback path may already have closed this source.
                        with contextlib.suppress(Exception):
                            result[0].cleanup()

    async def cmd_voice_tts(self, body: dict[str, Any]) -> dict[str, Any]:
        """Play a short TTS directly from the worker-owned Discord voice plane.

        This is intentionally only a voice/audio-plane command. The VPS still owns
        commands, permissions, panels and DB state. The Music Agent uses its
        existing Discord voice client solely to connect/play audio in the target
        voice channel.
        """
        guild_id = safe_id(body.get("guild_id"))
        voice_channel_id = safe_id(body.get("voice_channel_id") or body.get("channel_id"))
        if guild_id <= 0 or voice_channel_id <= 0:
            raise ValueError("guild_id/voice_channel_id obrigatórios para TTS direto")
        timeout = max(3.0, min(90.0, float(body.get("timeout_seconds") or 30.0)))
        started = time.monotonic()
        strict = body.get("require_existing_voice") is True
        async with self._registry_lock(self._tts_direct_locks, self._tts_direct_lock_users, guild_id):
            existing_voice = self._tts_existing_voice_client(body) if strict else None
            if strict and existing_voice is None:
                return _existing_voice_unavailable(body)
            st = self.states.setdefault(guild_id, GuildMusicState(guild_id=guild_id))
            self._update_auto_leave_from_body(st, body)
            st.voice_channel_id = voice_channel_id
            st.text_channel_id = safe_id(body.get("text_channel_id") or st.text_channel_id)
            # If worker music is currently playing through the mixed source, reuse
            # the overlay path so TTS and music do not fight over the same voice connection.
            player = st.player
            source = getattr(player, "source", None)
            if isinstance(source, AgentMixedAudioSource) and not bool(getattr(source, "_closed", False)) and (
                st.current is not None or bool(getattr(player, "is_playing", lambda: False)())
            ):
                try:
                    return await self.cmd_tts(body, _allow_direct_fallback=False)
                except _MixerUnavailable:
                    # O mixer terminou entre a checagem e a reserva. A conexão
                    # direta segue abaixo, sem readquirir este mesmo lock.
                    pass
            if st.current is not None:
                return {"ok": False, "error": "música ativa sem mixer TTS direto; evitando interromper player", "state": st.public()}

            # Música e TTS compartilham a mesma sessão Discord Voice. Passe pelo
            # mesmo single-flight para não competir com preconnect/playback.
            self.log("voice_direct_tts_prepare", guild_id=guild_id, channel=voice_channel_id)
            async with self._direct_voice_with_prepared_tts(guild_id, body, started=started, existing_voice=existing_voice) as (
                voice_client, _created, preparation
            ):
                self._cancel_idle_disconnect(guild_id)
                self._cancel_voice_presence_disconnect(guild_id)
                previous_mode = str(st.voice_session_mode or "disconnected")
                self._set_voice_session_mode(st, "tts_active", reason="direct_tts_start")
                st.player = voice_client
                st.transport = "worker_voice_direct_tts"
                st.status = "tts_direct"
                st.updated_at = time.time()

                try:
                    if getattr(voice_client, "is_playing", lambda: False)() or getattr(voice_client, "is_paused", lambda: False)():
                        if strict:
                            return _existing_voice_unavailable(body)
                        with contextlib.suppress(Exception):
                            voice_client.stop()
                        await asyncio.sleep(0.15)

                    loop = asyncio.get_running_loop()
                    finished = loop.create_future()
                    def _after(error: Exception | None) -> None:
                        def complete():
                            if not finished.done():
                                finished.set_exception(error) if error else finished.set_result(None)
                        loop.call_soon_threadsafe(complete)

                    engine = "worker"
                    with tempfile.TemporaryDirectory(prefix="music-agent-direct-tts-") as tmp:
                        def _audio_suffix_from_format(value: Any) -> str:
                            fmt = str(value or "").strip().lower().replace(".", "").replace("-", "_")
                            if fmt in {"ogg", "opus", "ogg_opus"}:
                                return ".ogg"
                            if fmt in {"wav", "wave", "linear16", "pcm"}:
                                return ".wav"
                            if fmt == "m4a":
                                return ".m4a"
                            return ".mp3"

                        def _build_tts_audio_source(tts_input_path: str, *, audio_format: str = "") -> Any:
                            suffix = _audio_suffix_from_format(audio_format or Path(str(tts_input_path)).suffix)
                            ffmpeg_options, effect_filter = self._tts_ffmpeg_options_from_body(body)
                            opus_cls = getattr(discord, "FFmpegOpusAudio", None)
                            if suffix == ".ogg" and opus_cls is not None:
                                if not effect_filter:
                                    try:
                                        return opus_cls(
                                            tts_input_path,
                                            executable=self.ffmpeg_executable,
                                            before_options="-nostdin",
                                            options=ffmpeg_options,
                                            codec="copy",
                                        )
                                    except TypeError:
                                        pass
                                    except Exception as exc:
                                        self.log("voice_direct_tts_opus_copy_fallback", error=short_text(exc, 180))
                                try:
                                    return opus_cls(
                                        tts_input_path,
                                        executable=self.ffmpeg_executable,
                                        before_options="-nostdin",
                                        options=ffmpeg_options,
                                    )
                                except Exception as exc:
                                    self.log("voice_direct_tts_opus_source_fallback", error=short_text(exc, 180))
                            return discord.FFmpegPCMAudio(
                                tts_input_path, executable=self.ffmpeg_executable,
                                before_options="-nostdin", options=ffmpeg_options
                            )

                        audio_format = str(body.get("audio_format") or body.get("format") or "").strip().lower()
                        path = Path(tmp) / f"tts{_audio_suffix_from_format(audio_format)}"
                        audio_url = str(body.get("audio_url") or body.get("url") or "").strip()
                        audio_b64 = str(body.get("audio_b64") or body.get("audioBase64") or "").strip()
                        tts_input = ""
                        audio_source = None
                        if audio_url.startswith(("http://", "https://", "file://")):
                            tts_input = audio_url
                            engine = str(body.get("engine") or "prebuilt-url").strip() or "prebuilt-url"
                        elif audio_b64:
                            raw = base64.b64decode(audio_b64.encode("ascii"), validate=True)
                            max_bytes = max(1024, int(env_float("MUSIC_AGENT_TTS_MAX_B64_BYTES", 8 * 1024 * 1024)))
                            if len(raw) > max_bytes:
                                raise ValueError("áudio TTS grande demais para o Music Agent")
                            path.write_bytes(raw)
                            tts_input = str(path)
                            engine = str(body.get("engine") or "prebuilt-b64").strip() or "prebuilt-b64"
                        else:
                            path = Path(tmp) / "tts.mp3"
                            if preparation is not None:
                                audio_source, engine = await preparation
                            else:
                                audio_source, engine = await self._prepare_tts_source(body, path, started=started)
                            audio_format = "mp3"
                        if audio_source is None:
                            audio_source = _TimedTTSSource(_build_tts_audio_source(tts_input, audio_format=audio_format), started=started)

                        def stop_this_playback():
                            if strict and getattr(voice_client, "source", None) is not audio_source:
                                return
                            if (getattr(voice_client, "is_playing", lambda: False)()
                                    or getattr(voice_client, "is_paused", lambda: False)()):
                                voice_client.stop()

                        play_started = time.monotonic()
                        try:
                            if strict and (self._tts_existing_voice_client(body) is not voice_client
                                           or st.current is not None
                                           or voice_client.is_playing() or voice_client.is_paused()):
                                return _existing_voice_unavailable(body)
                            with _trace_direct_tts_packet(voice_client, audio_source):
                                voice_client.play(audio_source, after=_after)
                                self.log("voice_direct_tts_start", guild_id=guild_id, engine=engine, channel=voice_channel_id, chars=len(str(body.get("text") or "")))
                                await asyncio.wait_for(finished, timeout=timeout)
                        except (asyncio.TimeoutError, TimeoutError):
                            self.log(
                                "voice_direct_tts_timeout",
                                guild_id=guild_id,
                                engine=engine,
                                channel=voice_channel_id,
                                timeout_seconds=round(timeout, 2),
                                elapsed_ms=round(max(0.0, (time.monotonic() - started) * 1000.0), 1),
                            )
                            with contextlib.suppress(Exception):
                                stop_this_playback()
                            partial = _native_partial_playback_result(
                                audio_source, engine=engine, audio_format=audio_format, started=started, direct_tts=True)
                            if partial is not None:
                                return partial
                            raise
                        except BaseException as error:
                            with contextlib.suppress(Exception):
                                stop_this_playback()
                            if isinstance(error, Exception):
                                partial = _native_partial_playback_result(
                                    audio_source, engine=engine, audio_format=audio_format, started=started, direct_tts=True)
                                if partial is not None:
                                    return partial
                            raise
                        finally:
                            with contextlib.suppress(Exception):
                                audio_source.cleanup()
                    elapsed_ms = max(0.0, (time.monotonic() - started) * 1000.0)
                    playback_ms = max(0.0, (time.monotonic() - play_started) * 1000.0)
                    st.status = "idle"
                    st.updated_at = time.time()
                    self.log("voice_direct_tts_done", guild_id=guild_id, engine=engine, elapsed_ms=round(elapsed_ms, 1))
                    return {
                        "ok": True,
                        "engine": engine,
                        "audio_format": audio_format or "mp3",
                        "direct_tts": True,
                        "voice_connected": bool(getattr(voice_client, "is_connected", lambda: False)()),
                        "playback_ms": round(playback_ms, 1),
                        "elapsed_ms": round(elapsed_ms, 1),
                        "first_frame_observed": audio_source.first_frame_ms is not None,
                        "first_frame_ms": audio_source.first_frame_ms,
                        "startup_timing_ms": _startup_timing(audio_source),
                        "native_stream": isinstance(getattr(audio_source, "reader", None), _NativeTTSReader),
                        "state": st.public(),
                    }

                finally:
                    if st.player is voice_client and st.current is None and st.status == "tts_direct":
                        self._set_status(st, "idle", event="voice_direct_tts_end")
                    if (st.player is voice_client and st.current is None
                            and (not strict or self._tts_existing_voice_client(body) is voice_client)):
                        await self._finish_tts_voice_session(
                            guild_id, st, voice_client, previous_mode=previous_mode, source="direct_tts_end"
                        )
