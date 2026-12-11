from __future__ import annotations

import asyncio
import hashlib
import contextlib
import copy
import json
import logging
import os
import re
import shlex
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import discord
from discord.ext import commands

from utility.commands.workers_registry import get_core_workers_registry
from utility.interaction_safety import (
    safe_defer_interaction,
    safe_edit_original_or_message,
)


logger = logging.getLogger(__name__)


WORKERS_COMMAND_GUILD_ID = 927002914449424404
WORKERS_COMMAND_GUILD = discord.Object(id=WORKERS_COMMAND_GUILD_ID)
WORKERS_PANEL_TIMEOUT_SECONDS = 180.0
WORKERS_DEFAULT_ROLES = (
    "vps",
    "diagnostics",
    "log-summary",
    "ffmpeg",
    "ffprobe",
    "tts-convert",
)
CORE_WORKER_AUTO_WAKE_DEFAULT_INTERVAL_SECONDS = 180.0
CORE_WORKER_IMPORTANT_WAKE_ROLES = {
    "diagnostics",
    "log-summary",
    "ffmpeg",
    "ffprobe",
    "tts-convert",
    "service-control",
    "boot-repair",
}
CORE_WORKER_IMPORTANT_WAKE_TASKS = {
    "worker_self_check",
    "worker_logs",
    "service_status",
    "service_start",
    "service_stop",
    "service_restart",
    "boot_status",
    "boot_repair",
}

WORKER_ROLE_PROFILES: dict[str, tuple[str, ...]] = {
    "leve": ("phone-worker", "diagnostics", "log-summary"),
    "midia": ("phone-worker", "diagnostics", "log-summary", "ffmpeg", "ffprobe", "tts-convert"),
    "completo": ("phone-worker", "diagnostics", "log-summary", "ffmpeg", "ffprobe", "tts-convert"),
    "turbo": ("phone-worker", "diagnostics", "log-summary", "ffmpeg", "ffprobe", "tts-convert"),
}

WORKER_ROLE_LABELS: dict[str, str] = {
    "phone-worker": "Phone Worker Termux",
    "diagnostics": "Diagnósticos",
    "log-summary": "Resumo de logs",
    "ffmpeg": "FFmpeg",
    "ffprobe": "FFprobe",
    "tts-convert": "Converter/cache TTS",
    "media-probe": "Análise de mídia",
    "audio-convert": "Converter áudio",
    "worker-logs": "Logs do worker",
    "network-probe": "Teste de rede",
    "tailscale-status": "Status Tailscale",
    "service-control": "Controle de serviços",
    "boot-repair": "Reparo de boot",
}

WORKER_ROLE_PROFILE_DESCRIPTIONS: dict[str, str] = {
    "leve": "economia, diagnósticos e logs",
    "midia": "perfil normal recomendado",
    "completo": "monitoramento e reparo de boot",
    "turbo": "música e síntese de áudio no celular",
}

WORKER_EDITABLE_FEATURES: tuple[dict[str, Any], ...] = (
    {"value": "diagnostics", "label": "Diagnóstico", "description": "Saúde e checks básicos", "emoji": "🩺", "roles": ("diagnostics",), "capabilities": ("diagnostics",), "tasks": ("diagnostic_basic", "worker_self_check")},
    {"value": "log-summary", "label": "Logs", "description": "Resumo e leitura de logs", "emoji": "🧾", "roles": ("log-summary",), "capabilities": ("log-summary", "worker-logs"), "tasks": ("log_summary", "worker_logs", "text_stats")},
    {"value": "ffmpeg", "label": "FFmpeg", "description": "Conversão de áudio curta", "emoji": "🎚️", "roles": ("ffmpeg",), "capabilities": ("ffmpeg", "audio-convert"), "tasks": ("ffmpeg_check", "audio_convert")},
    {"value": "ffprobe", "label": "FFprobe", "description": "Analisar mídia", "emoji": "🔎", "roles": ("ffprobe",), "capabilities": ("ffprobe", "media-probe"), "tasks": ("ffprobe_check", "media_probe")},
    {"value": "tts-convert", "label": "TTS/cache", "description": "Preparar áudio para TTS", "emoji": "🔊", "roles": ("tts-convert",), "capabilities": ("tts-convert", "audio-convert"), "tasks": ("audio_convert",)},
    {"value": "network-probe", "label": "Rede", "description": "Teste de rede", "emoji": "📡", "roles": (), "capabilities": ("network-probe",), "tasks": ("network_probe",)},
    {"value": "tailscale-status", "label": "Tailscale", "description": "Status da rede privada", "emoji": "🌐", "roles": (), "capabilities": ("tailscale-status",), "tasks": ("tailscale_status",)},
)

_FEATURE_BY_VALUE: dict[str, dict[str, Any]] = {str(item["value"]): item for item in WORKER_EDITABLE_FEATURES}
LEGACY_WORKER_ID = "__legacy_phone_worker__"
AUTO_WORKER_ID = "__auto_core_worker__"

WORKER_ACTION_SPECS: tuple[dict[str, Any], ...] = (
    {"label": "Testar worker", "value": "ping", "job_type": "ping", "payload": {}, "summary": "teste manual pelo painel workers", "description": "Testa comunicação", "emoji": "🧪", "category": "quick"},
    {"label": "Diagnóstico da conexão", "value": "ssh_connection_diagnostic", "job_type": "ssh_connection_diagnostic", "payload": {}, "summary": "diagnóstico seguro da conexão SSH", "description": "Canais, rede e recuperação", "emoji": "🔎", "requires_declared": True, "ssh_only": True, "category": "quick"},
    {"label": "Saúde", "value": "worker_self_check", "job_type": "worker_self_check", "payload": {}, "summary": "saúde completa pelo painel workers", "description": "Bateria, rede e sistema", "emoji": "🩺", "category": "quick"},
    {"label": "Atualizar agent", "value": "worker_update_quick", "job_type": "worker_update", "payload": {}, "summary": "atualizar arquivos do phone-worker", "description": "Corrige agent antigo", "emoji": "⬆️", "category": "quick"},
    {"label": "Atualizar agent", "value": "worker_update", "job_type": "worker_update", "payload": {}, "summary": "atualizar arquivos do phone-worker", "description": "Atualiza e reinicia", "emoji": "⬆️", "requires_declared": True, "category": "maintenance"},
    {"label": "Reparar scripts", "value": "worker_repair_scripts", "job_type": "worker_update", "payload": {"scripts_only": True}, "summary": "reinstalar scripts auxiliares do worker", "description": "Reinstala scripts", "emoji": "🛠️", "requires_declared": True, "category": "maintenance"},
    {"label": "Reparar boot automático", "value": "boot_repair", "job_type": "boot_repair", "payload": {}, "summary": "reparar inicialização automática no Termux:Boot", "description": "Auto-start pós-reboot", "emoji": "🚀", "requires_declared": True, "category": "maintenance"},
    {"label": "Logs", "value": "worker_logs", "job_type": "worker_logs", "payload": {"lines": 140}, "summary": "logs recentes do Phone Worker", "description": "Mostra logs recentes", "emoji": "📜", "category": "quick"},
    {"label": "Tailscale", "value": "tailscale_status", "job_type": "tailscale_status", "payload": {}, "summary": "status Tailscale e alcance da VPS", "description": "Rede privada/VPS", "emoji": "🌐", "category": "monitor"},
    {"label": "Iniciar watchdog", "value": "service_start_watch", "job_type": "service_start", "payload": {"service": "phone-worker-watch"}, "summary": "iniciar watchdog do phone-worker", "description": "Inicia watchdog", "emoji": "▶️", "category": "maintenance"},
    {"label": "Parar watchdog", "value": "service_stop_watch", "job_type": "service_stop", "payload": {"service": "phone-worker-watch"}, "summary": "parar watchdog do phone-worker", "description": "Para watchdog", "emoji": "⏹️", "category": "maintenance"},
    {"label": "Reiniciar worker", "value": "service_restart_worker", "job_type": "service_restart", "payload": {"service": "phone-worker"}, "summary": "reiniciar phone-worker no celular", "description": "Reinicia agent", "emoji": "🔁", "category": "maintenance"},
    {"label": "Parar worker", "value": "service_stop_worker", "job_type": "service_stop", "payload": {"service": "phone-worker"}, "summary": "parar phone-worker no celular", "description": "Para agent", "emoji": "🛑", "category": "maintenance"},
 )


WORKER_ACTION_CATEGORIES: tuple[dict[str, str], ...] = (
    {"label": "Ações rápidas", "value": "quick", "description": "Teste, saúde, logs", "emoji": "⚡"},
    {"label": "Monitoramento", "value": "monitor", "description": "Rede, Tailscale, serviços", "emoji": "📊"},
    {"label": "Manutenção", "value": "maintenance", "description": "Reparar, reiniciar e boot", "emoji": "🛠️"},
    {"label": "Organizar", "value": "organize", "description": "Nome, funções, pausar/remover", "emoji": "🧩"},
    {"label": "Adicionar celular", "value": "add", "description": "Pareamento e guia simples", "emoji": "📲"},
)


WORKER_PANEL_ACTION_ORDER: tuple[str, ...] = (
    "_connection_details",
    "_worker_details",
    "ping",
    "ssh_connection_diagnostic",
    "worker_self_check",
    "worker_logs",
    "_show_last_result",
    "_rename_worker",
    "_pause_worker",
    "_resume_worker",
    "_delete_worker",
)
WORKER_PANEL_ACTION_ORDER_INDEX: dict[str, int] = {value: index for index, value in enumerate(WORKER_PANEL_ACTION_ORDER)}
WORKER_PANEL_ACTION_VALUES: set[str] = set(WORKER_PANEL_ACTION_ORDER)


_SECRET_PATTERNS = (
    re.compile(r"(Authorization:\s*Bearer\s+)[^\s]+", re.IGNORECASE),
    re.compile(r"(PHONE_WORKER_TOKEN\s*=\s*)[^\s]+", re.IGNORECASE),
    re.compile(r"(CORE_WORKER_TOKEN\s*=\s*)[^\s]+", re.IGNORECASE),
    re.compile(r"(X-Phone-Worker-Token:\s*)[^\s]+", re.IGNORECASE),
    re.compile(r"(X-Core-Worker-Token:\s*)[^\s]+", re.IGNORECASE),
    re.compile(r"(\"(?:apkSigningKeystoreB64|apkSigningStorePassword|apkSigningKeyPassword)\"\s*:\s*\")[^\"]+", re.IGNORECASE),
    re.compile(r"(apkSigning(?:KeystoreB64|StorePassword|KeyPassword)\s*[:=]\s*)[^,}\s]+", re.IGNORECASE),
    re.compile(r"(CORE_WORKER_SIGNING_(?:STORE_PASSWORD|KEY_PASSWORD)\s*[:=]\s*)[^,}\s]+", re.IGNORECASE),
)


def _env_bool(name: str, default: bool = False) -> bool:
    raw = str(os.getenv(name, "") or "").strip().lower()
    if raw in {"1", "true", "yes", "y", "on", "sim"}:
        return True
    if raw in {"0", "false", "no", "n", "off", "nao", "não"}:
        return False
    return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(str(os.getenv(name, default)).strip().replace(",", "."))
    except Exception:
        return default


def _shorten(text: object, *, limit: int = 80) -> str:
    value = str(text or "").replace("\n", " ").strip()
    value = re.sub(r"\s+", " ", value)
    if len(value) > limit:
        return value[: max(1, limit - 1)].rstrip() + "…"
    return value


def _redact(text: object) -> str:
    value = str(text or "")
    for pattern in _SECRET_PATTERNS:
        value = pattern.sub(r"\1[redacted]", value)
    return value


def _format_seconds(value: object) -> str:
    try:
        seconds = max(0, int(float(value or 0)))
    except Exception:
        return "desconhecido"
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if secs or not parts:
        parts.append(f"{secs}s")
    return " ".join(parts[:3])


def _format_age(value: object) -> str:
    if value is None:
        return "nunca"
    try:
        seconds = max(0.0, float(value))
    except Exception:
        return "desconhecido"
    if seconds < 2:
        return "agora"
    return f"há {_format_seconds(seconds)}"


def _format_bytes(value: object) -> str:
    try:
        size = max(0, float(value or 0))
    except Exception:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB"]
    index = 0
    while size >= 1024 and index < len(units) - 1:
        size /= 1024
        index += 1
    if index == 0:
        return f"{int(size)} {units[index]}"
    return f"{size:.1f} {units[index]}"




def _expected_phone_worker_version() -> str:
    path = _repo_root() / "deploy" / "termux" / "phone-worker" / "phone_worker.py"
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return ""
    match = re.search(r'^PHONE_WORKER_VERSION\s*=\s*["\']([^"\']+)["\']', text, re.MULTILINE)
    return match.group(1) if match else ""


def _version_tuple(value: object) -> tuple[int, ...]:
    parts = re.findall(r"\d+", str(value or ""))
    return tuple(int(part) for part in parts[:4]) if parts else (0,)




def _active_workers_need_agent_version(workers: list[dict[str, Any]], target_version: object) -> bool:
    target = str(target_version or "").strip()
    if not target:
        return False
    for worker in workers or []:
        if not isinstance(worker, dict) or not worker.get("online") or worker.get("enabled") is False:
            continue
        tokens = set(str(item).replace("-", "_") for item in (worker.get("supported_tasks") or []))
        caps = {str(item) for item in (worker.get("capabilities") or [])} | {str(item) for item in (worker.get("roles") or [])}
        if "phone-worker" not in caps:
            continue
        if tokens and "worker_update" not in tokens:
            continue
        current = str(worker.get("version") or "")
        if not current or _version_tuple(current) < _version_tuple(target):
            return True
    return False

def _agent_version_label(current: object) -> str:
    version = _shorten(current or "sem versão", limit=24)
    expected = _expected_phone_worker_version()
    if expected and current and _version_tuple(current) < _version_tuple(expected):
        return f"{version} → {expected} pendente"
    if expected and not current:
        return f"sem versão → {expected} pendente"
    return version


def _parse_roles(raw: str | None, *, status: dict[str, Any] | None = None) -> list[str]:
    roles: list[str] = []
    for item in str(raw or "").replace(";", ",").split(","):
        clean = item.strip().lower().replace("_", "-")
        if clean and clean not in roles:
            roles.append(clean)
    if not roles:
        roles.extend(WORKERS_DEFAULT_ROLES)
    status = status or {}
    if status.get("ffmpeg") and "ffmpeg" not in roles:
        roles.append("ffmpeg")
    if status.get("ffprobe") and "ffprobe" not in roles:
        roles.append("ffprobe")
    return roles[:16]


def _split_role_list(raw: object, *, limit: int = 24) -> list[str]:
    roles: list[str] = []
    for item in re.split(r"[,;\s]+", str(raw or "")):
        clean = item.strip().lower().replace("_", "-")
        clean = re.sub(r"[^a-z0-9_.:-]+", "-", clean).strip("-._:")
        if clean and clean not in roles:
            roles.append(clean[:32])
        if len(roles) >= limit:
            break
    return roles


def _role_label(role: object) -> str:
    key = str(role or "").strip().lower().replace("_", "-")
    return WORKER_ROLE_LABELS.get(key, key or "função")


def _normalize_worker_profile(value: object, *, default: str = "midia") -> str:
    clean = str(value or "").strip().lower().replace("í", "i").replace("_", "-")
    aliases = {
        "media": "midia",
        "mídia": "midia",
        "midia": "midia",
        "leve": "leve",
        "lite": "leve",
        "completo": "completo",
        "complete": "completo",
        "full": "completo",
        "builder": "completo",
        "turbo": "turbo",
        "max": "turbo",
        "rapido": "turbo",
        "rápido": "turbo",
    }
    clean = aliases.get(clean, clean)
    if clean not in WORKER_ROLE_PROFILES:
        return default if default in WORKER_ROLE_PROFILES else "midia"
    return clean



def _unique_ordered(items: list[str] | tuple[str, ...] | set[str]) -> list[str]:
    result: list[str] = []
    for item in items:
        clean = str(item or "").strip().lower().replace("_", "-")
        clean = re.sub(r"[^a-z0-9_.:-]+", "-", clean).strip("-._:")
        if clean and clean not in result:
            result.append(clean[:40])
    return result


def _worker_profile_label(worker: dict[str, Any] | None) -> str:
    if not isinstance(worker, dict):
        return "Normal"
    status = worker.get("status") if isinstance(worker.get("status"), dict) else {}
    raw = worker.get("profile") or status.get("profile") or worker.get("profile_label") or status.get("profile_label") or "midia"
    profile = _normalize_worker_profile(raw)
    labels = {
        "leve": "Leve",
        "midia": "Normal",
        "completo": "Completo",
        "turbo": "Turbo",
    }
    return labels.get(profile, "Normal")



def _worker_runtime_label(worker: dict[str, Any] | None) -> str:
    if not isinstance(worker, dict):
        return "desconhecido"
    status = worker.get("status") if isinstance(worker.get("status"), dict) else {}
    runtime = status.get("runtime") if isinstance(status.get("runtime"), dict) else worker.get("runtime") if isinstance(worker.get("runtime"), dict) else {}
    raw = str(worker.get("runtime_mode") or status.get("runtime_mode") or runtime.get("mode") or "").strip().lower()
    source = str(worker.get("source") or "").strip().lower()
    if not raw and "termux" in source:
        raw = "termux"
    if raw in {"termux", "termux-phone-worker"}:
        return "Termux atual"
    if raw in {"internal", "core-runtime", "internal-runtime"}:
        return "Runtime interno"
    if raw in {"internal_preview", "preview"}:
        return "Runtime interno preview"
    return raw or "desconhecido"

def _profile_feature_values(profile: str) -> set[str]:
    values: set[str] = {"phone-worker"}
    roles = set(WORKER_ROLE_PROFILES.get(profile, WORKER_ROLE_PROFILES.get("midia", ())))
    for value, feature in _FEATURE_BY_VALUE.items():
        feature_roles = set(str(x) for x in feature.get("roles") or ())
        feature_caps = set(str(x) for x in feature.get("capabilities") or ())
        if value == "phone-worker" or value in roles or roles.intersection(feature_roles | feature_caps):
            values.add(value)
    if profile == "turbo":
        values.update(_FEATURE_BY_VALUE)
    return values


def _feature_values_from_worker(worker: dict[str, Any]) -> set[str]:
    raw_roles = [str(x) for x in (worker.get("roles") or []) if x]
    raw_caps = [str(x) for x in (worker.get("capabilities") or []) if x]
    all_tokens = set(_unique_ordered(raw_roles + raw_caps))
    values: set[str] = {"phone-worker"}
    for value, feature in _FEATURE_BY_VALUE.items():
        tokens = {value}
        tokens.update(str(x) for x in feature.get("roles") or ())
        tokens.update(str(x) for x in feature.get("capabilities") or ())
        normalized = set(_unique_ordered(list(tokens)))
        if all_tokens.intersection(normalized):
            values.add(value)
    return values


def _roles_caps_tasks_for_features(values: set[str], *, profile: str = "manter") -> tuple[list[str], list[str], list[str]]:
    selected = set(values or set())
    selected.add("phone-worker")
    roles: list[str] = []
    caps: list[str] = []
    tasks: list[str] = []
    # Começa pelo perfil quando ele é explícito, depois aplica as marcações.
    if profile in WORKER_ROLE_PROFILES:
        roles.extend(WORKER_ROLE_PROFILES.get(profile, ()))
    for value in selected:
        feature = _FEATURE_BY_VALUE.get(value)
        if not feature:
            continue
        roles.extend(str(x) for x in feature.get("roles") or ())
        caps.extend(str(x) for x in feature.get("capabilities") or ())
        tasks.extend(str(x) for x in feature.get("tasks") or ())
    caps.extend(roles)
    roles = _unique_ordered(roles)[:16]
    caps = _unique_ordered(caps)[:24]
    tasks_normalized: list[str] = []
    for item in tasks:
        clean = _task_name(item)
        if clean and clean not in tasks_normalized:
            tasks_normalized.append(clean[:48])
    return roles, caps, tasks_normalized[:96]

def _host_label(host: str) -> str:
    host = str(host or "").strip()
    if not host:
        return "não configurado"
    # Tailscale costuma usar 100.x.y.z. Não é segredo, mas mascarar reduz
    # vazamento acidental em print do painel.
    if re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", host):
        parts = host.split(".")
        return f"{parts[0]}.{parts[1]}.x.x"
    if len(host) > 28:
        return host[:14] + "…" + host[-8:]
    return host


def _repo_root() -> Path:
    # utility/commands/workers.py -> repo root
    return Path(__file__).resolve().parents[2]



def _load_worker_update_automation():
    # Reuse the same manifest release as the automatic updater. An older
    # inline updater cannot accept newly introduced runtime modules.
    import importlib.util
    path = _repo_root() / "scripts" / "core-worker-automation.py"
    spec = importlib.util.spec_from_file_location("core_worker_panel_release", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("empacotador do phone-worker indisponível")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _public_base_url() -> str:
    """URL pública/privada que novos workers devem usar para parear.

    Preferência:
    1. CORE_WORKER_PUBLIC_BASE_URL/VPS_PUBLIC_BASE_URL explícito;
    2. Tailscale da própria VPS + PORT;
    3. placeholder curto para não mostrar comando errado.
    """
    if _ssh_transport_enabled():
        # This URL is local to the phone, forwarded to the paired VPS. Public
        # host discovery or Tailscale inference would produce unusable commands.
        port = _ssh_local_api_port()
        return f"http://127.0.0.1:{port}"
    explicit = str(os.getenv("CORE_WORKER_PUBLIC_BASE_URL") or os.getenv("VPS_PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if explicit and "IP_TAILSCALE_DA_VPS" not in explicit:
        return explicit
    port = str(os.getenv("CORE_WORKER_PUBLIC_PORT") or os.getenv("PORT") or "10000").strip() or "10000"
    host = str(os.getenv("CORE_WORKER_PUBLIC_HOST") or os.getenv("VPS_TAILSCALE_HOST") or "").strip()
    if not host:
        try:
            proc = subprocess.run(
                ["tailscale", "ip", "-4"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=1.5,
                check=False,
            )
            for line in (proc.stdout or "").splitlines():
                candidate = line.strip()
                if re.fullmatch(r"100(?:\.\d{1,3}){3}", candidate):
                    host = candidate
                    break
            if not host:
                host = next((line.strip() for line in (proc.stdout or "").splitlines() if line.strip()), "")
        except Exception:
            host = ""
    if host:
        return f"http://{host}:{port}"
    return f"http://IP_TAILSCALE_DA_VPS:{port}"


def _termux_command_block(command: str) -> str:
    command = re.sub(r"\s+", " ", str(command or "")).strip()
    return f"```bash\n{command}\n```"


def _worker_connection(worker: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(worker, dict):
        return {}
    status = worker.get("status") if isinstance(worker.get("status"), dict) else {}
    value = status.get("connection") or worker.get("connection")
    return value if isinstance(value, dict) else {}


def _ssh_transport_enabled(worker: dict[str, Any] | None = None) -> bool:
    mode = str(_worker_connection(worker).get("mode") or "").strip().lower()
    if mode:
        return mode == "ssh"
    configured = str(os.getenv("PHONE_WORKER_TRANSPORT") or "legacy").strip().lower() == "ssh"
    if not isinstance(worker, dict):
        return configured
    expected = str(os.getenv("PHONE_WORKER_ID") or os.getenv("CORE_WORKER_ID") or "").strip()
    if expected:
        return configured and str(worker.get("worker_id") or "") == expected
    endpoint = str(worker.get("endpoint") or "")
    return configured and (endpoint.startswith("http://127.0.0.1:") or endpoint.startswith("http://localhost:"))


def _open_worker_http_request(request: urllib.request.Request, *, timeout: float):
    if not _ssh_transport_enabled():
        return urllib.request.urlopen(request, timeout=timeout)

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    return opener.open(request, timeout=timeout)


def _ssh_local_api_port() -> int:
    try:
        port = int(os.getenv("CORE_WORKER_SSH_LOCAL_PORT") or 19000)
        return port if 1 <= port <= 65535 else 19000
    except (TypeError, ValueError):
        return 19000


def _connection_observation(worker: dict[str, Any], *, now: float | None = None) -> dict[str, Any]:
    """Describe SSH only from fresh HTTP evidence, never from an open socket.

    The phone's last_ok_at measures its own round trip through the local
    forward. A separate stamp added by the VPS panel proves the reverse route.
    """
    connection = _worker_connection(worker)
    ts = time.time() if now is None else float(now)
    ttl = max(10.0, min(120.0, _env_float("CORE_WORKER_SSH_OBSERVATION_MAX_AGE_SECONDS", 45.0)))
    last_ok = _telemetry_epoch(connection.get("last_ok_at"))
    age = ts - last_ok if last_ok > 0.0 else None
    fresh = age is not None and -5.0 <= age <= ttl
    observed_at = _telemetry_epoch(connection.get("updated_at") or connection.get("observed_at")
                                   or worker.get("last_heartbeat_at") or last_ok)
    observation_age = ts - observed_at if observed_at > 0.0 else None
    observation_fresh = observation_age is not None and -5.0 <= observation_age <= ttl
    verified = _telemetry_epoch(worker.get("_panel_http_verified_at"))
    verified_id = str(worker.get("_panel_http_verified_worker_id") or "")
    worker_id = str(worker.get("worker_id") or "")
    reverse_ok = bool(verified_id and verified_id == worker_id and verified > 0.0 and -5.0 <= ts - verified <= ttl)
    state = str(connection.get("state") or "not_configured").strip().lower()
    interactive = str(connection.get("interactive_state") or "unknown").strip().lower()
    bulk = str(connection.get("bulk_state") or "unknown").strip().lower()
    if reverse_ok:
        if (fresh and state in {"connected", "ready", "online"}
                and interactive in {"connected", "ready", "online"}
                and bulk in {"connected", "ready", "online"}):
            icon, label = "🟢", "Conectado via SSH"
        else:
            icon, label = "🟡", "SSH conectado · conexão parcial"
    elif state in {"not_configured", "disabled", "unconfigured"}:
        icon, label = "⚪", "Configurar conexão SSH"
    elif connection and observed_at > 0.0 and not observation_fresh:
        icon, label = "🟡", "Dados da conexão desatualizados"
    elif state in {"worker_unavailable", "worker_down", "worker_not_ready"} or connection.get("worker_ready") is False:
        icon, label = "🟠", "SSH ativo · worker sem resposta"
    elif state in {"connected", "ready", "online"}:
        icon, label = "🟡", "SSH ativo · confirmar acesso da VPS"
    elif state in {"connecting", "starting", "pending"}:
        icon, label = "🟠", "Conectando via SSH"
    elif state in {"reconnecting", "degraded", "offline", "error", "network_error"}:
        icon, label = "🟠", "Reconectando via SSH"
    else:
        icon, label = "⚪", "Configurar conexão SSH"
    rtt = None
    if fresh:
        try:
            value = float(connection.get("rtt_ms"))
            if 0.0 < value < 60_000.0:
                rtt = value
        except (TypeError, ValueError):
            pass
    return {"icon": icon, "label": label, "fresh": fresh, "reverse_ok": reverse_ok,
            "age_seconds": max(0.0, age) if age is not None else None, "last_ok_at": last_ok,
            "rtt_ms": rtt, "interactive_state": interactive, "bulk_state": bulk}


def _connection_summary(worker: dict[str, Any], *, now: float | None = None) -> str:
    observed = _connection_observation(worker, now=now)
    parts = [f"{observed['icon']} **{observed['label']}**"]
    if observed["rtt_ms"] is not None:
        parts.append(f"HTTP {observed['rtt_ms']:.0f} ms")
    if observed["age_seconds"] is not None:
        parts.append(f"confirmado {_format_age(observed['age_seconds'])}")
    return " · ".join(parts)


def _connection_detail_text(worker: dict[str, Any] | None) -> str:
    if not isinstance(worker, dict) or not _ssh_transport_enabled(worker):
        return "## 🔗 Conexão do celular\nEste worker usa o transporte configurado anteriormente. Use **Guia de conexão SSH** para migrar."
    observed = _connection_observation(worker)
    connection = _worker_connection(worker)
    lines = ["## 🔗 Conexão SSH", _connection_summary(worker), "",
             "**TTS e comandos:** " + _shorten(observed["interactive_state"], limit=32),
             "**Transferências:** " + _shorten(observed["bulk_state"], limit=32)]
    for label, key in (("Reconexões", "reconnect_count"), ("Geração", "generation")):
        value = connection.get(key)
        if isinstance(value, (int, float)) and 0 <= value < 2**53:
            lines.append(f"**{label}:** {int(value)}")
    error = connection.get("last_error")
    if error:
        lines.append("**Último erro:** " + _shorten(_redact(error), limit=180))
    if worker.get("endpoint"):
        try:
            endpoint = urllib.parse.urlsplit(str(worker["endpoint"]))
            label = endpoint.scheme + "://" + (endpoint.hostname or "?")
            if endpoint.port:
                label += ":" + str(endpoint.port)
        except ValueError:
            label = "endpoint inválido"
        lines.append("**Endpoint:** `" + _shorten(label, limit=120) + "`")
    lines.extend(["", "-# A latência HTTP atravessa o túnel. O acesso da VPS é confirmado separadamente."])
    if not observed["reverse_ok"]:
        lines.append("Abra o Termux no telefone e mantenha o app autorizado a executar em segundo plano. O watchdog tentará reconectar automaticamente.")
    return "\n".join(lines)[:1900]


def _ssh_onboarding_text(worker_id: str = "") -> str:
    identity = str(worker_id or os.getenv("PHONE_WORKER_ID") or os.getenv("CORE_WORKER_ID") or "ID_DO_WORKER").strip()
    quoted_id = shlex.quote(identity)
    return (
        "## 🔗 Conectar Termux por SSH\n"
        "**1 · Preparar a VPS**\n"
        "Use o IP público da Oracle no lugar de `IP_PUBLICO_DA_VPS`. O comando gera um pacote público de configuração:\n"
        + _termux_command_block("cd /home/ubuntu/bot && bash deploy/oci/ssh-phone-vps.sh prepare --host IP_PUBLICO_DA_VPS --worker-id " + quoted_id)
        + "\n**2 · Preparar o telefone**\n"
        "Salve o JSON exibido em `~/storage/downloads/osaka-ssh.json` e gere a chave pública:\n"
        + _termux_command_block("python ~/phone-worker/phone_worker_runtime/ssh_transport.py prepare --bundle ~/storage/downloads/osaka-ssh.json")
        + "\n**3 · Cadastrar e validar**\n"
        "Na VPS, use `enroll --public-key-file` com a chave pública do telefone. No Termux, execute `activate --apply-worker` em uma janela sem reprodução. Conclua com `activate` na VPS e reinicie o bot para carregar os endereços novos. Cada etapa valida a ligação antes da troca.\n\n"
        "O ID, os ajustes e os tokens do worker existente são preservados. A chave privada fica no telefone.\n"
        "-# Mantenha Termux/Termux:Boot com inicialização automática e bateria sem restrição."
    )[:1900]


def _configured_ssh_worker(snapshot: "WorkerSnapshot") -> dict[str, Any]:
    """A small direct-worker view, including the VPS's own HTTP confirmation."""
    status = snapshot.status if isinstance(snapshot.status, dict) else {}
    return {
        "worker_id": str(status.get("worker_id") or os.getenv("PHONE_WORKER_ID") or ""),
        "name": snapshot.name,
        "endpoint": snapshot.base_url_label if snapshot.configured else "",
        "status": status,
        "_panel_http_verified_at": status.get("_panel_http_verified_at"),
        "_panel_http_verified_worker_id": status.get("_panel_http_verified_worker_id"),
    }


def _ssh_engine_summary(worker: dict[str, Any]) -> str:
    status = worker.get("status") if isinstance(worker.get("status"), dict) else {}
    agent = status.get("tts_agent") if isinstance(status.get("tts_agent"), dict) else {}
    engines = {str(value).lower() for value in (agent.get("available_engines") or [])}
    labels = [name for value, name in (("edge", "Edge"), ("teto", "Teto")) if value in engines]
    if not labels:
        return "Síntese: aguardando confirmação"
    return "**Vozes:** " + " · ".join(labels) + (" · prontas" if agent.get("ok") else " · verificar disponibilidade")


def _battery_text(worker: dict[str, Any]) -> str:
    battery = worker.get("battery") if isinstance(worker.get("battery"), dict) else {}
    if not battery:
        return "bat n/a"
    level = battery.get("level") or battery.get("percent") or battery.get("percentage")
    charging = battery.get("charging")
    parts: list[str] = []
    try:
        if level is not None:
            parts.append(f"{int(float(level))}%")
    except Exception:
        pass
    if isinstance(charging, bool):
        parts.append("⚡" if charging else "🔋")
    elif charging is not None:
        parts.append(_shorten(charging, limit=12))
    try:
        temp = battery.get("temperature_c") or battery.get("temperature")
        if temp is not None:
            temp_f = float(temp)
            if 0 < temp_f < 90:
                parts.append(f"{temp_f:.0f}°C")
    except Exception:
        pass
    return " ".join(parts) if parts else "bat n/a"


def _telemetry_epoch(value: object) -> float:
    try:
        result = float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return result / 1000.0 if result > 10_000_000_000 else result


def _physical_telemetry_snapshot(
    members: list[dict[str, Any]], *, now: float | None = None, max_age_seconds: float | None = None
) -> dict[str, Any]:
    """Escolhe cada métrica física independentemente pela observação mais nova."""
    ts = time.time() if now is None else float(now)
    ttl = max_age_seconds
    if ttl is None:
        ttl = min(1800.0, max(30.0, _env_float("CORE_WORKER_TELEMETRY_MAX_AGE_SECONDS", 300.0)))
    selected: dict[str, Any] = {"battery": None, "temperature": None, "network": None, "ping": None}

    def consider(metric: str, value: Any, observed_raw: object, worker: dict[str, Any], extra: dict[str, Any] | None = None) -> None:
        observed = _telemetry_epoch(observed_raw)
        age = ts - observed if observed > 0.0 else float("inf")
        if observed <= 0.0 or age < -300.0 or age > float(ttl):
            return
        current = selected.get(metric)
        if isinstance(current, dict) and float(current.get("observed_at") or 0.0) >= observed:
            return
        selected[metric] = {
            "value": value,
            "observed_at": observed,
            "age_seconds": max(0.0, age),
            "source_worker_id": str(worker.get("worker_id") or ""),
            "source_runtime_kind": str(worker.get("runtime_kind") or ""),
            **(extra or {}),
        }

    for worker in members:
        battery = worker.get("battery") if isinstance(worker.get("battery"), dict) else {}
        level = next((battery.get(key) for key in ("level", "percent", "percentage") if battery.get(key) is not None), None)
        try:
            level_value = float(level) if level is not None else None
        except (TypeError, ValueError):
            level_value = None
        if level_value is not None and 0.0 <= level_value <= 100.0:
            consider("battery", level_value, battery.get("_level_observed_at"), worker, {"charging": battery.get("charging")})
        temperature = next((battery.get(key) for key in ("temperature_c", "temperature", "temperatureC") if battery.get(key) is not None), None)
        try:
            temperature_value = float(temperature) if temperature is not None else None
        except (TypeError, ValueError):
            temperature_value = None
        if temperature_value is not None and 0.0 < temperature_value < 90.0:
            consider("temperature", temperature_value, battery.get("_temperature_observed_at"), worker)

        network = worker.get("network") if isinstance(worker.get("network"), dict) else {}
        kind = next((str(network.get(key) or "").strip() for key in ("type", "kind", "transport", "name") if str(network.get(key) or "").strip()), "")
        if kind:
            consider("network", kind, network.get("_network_observed_at"), worker)
        ping = next((network.get(key) for key in ("vps_ping_ms", "ping_ms", "latency_ms", "vps_latency_ms") if network.get(key) is not None), None)
        try:
            ping_value = float(ping) if ping is not None else None
        except (TypeError, ValueError):
            ping_value = None
        if ping_value is not None and 0.0 <= ping_value < 60_000.0:
            consider("ping", ping_value, network.get("_ping_observed_at"), worker)
    selected["max_age_seconds"] = float(ttl)
    return selected


def _physical_telemetry_text(members: list[dict[str, Any]], *, now: float | None = None) -> str:
    metrics = _physical_telemetry_snapshot(members, now=now)
    parts: list[str] = []
    battery = metrics.get("battery")
    if isinstance(battery, dict):
        charging = battery.get("charging")
        parts.append(f"{float(battery['value']):.0f}% {'⚡' if charging is True else '🔋'}")
    else:
        parts.append("bateria indisponível")
    temperature = metrics.get("temperature")
    parts.append(f"{float(temperature['value']):.0f}°C" if isinstance(temperature, dict) else "temperatura indisponível")
    network = metrics.get("network")
    parts.append(_shorten(network["value"], limit=14).lower() if isinstance(network, dict) else "rede indisponível")
    ping = metrics.get("ping")
    parts.append(f"{float(ping['value']):.0f}ms" if isinstance(ping, dict) else "ping indisponível")
    return " · ".join(parts)



def _ping_text(network: dict[str, Any]) -> str:
    for key in ("vps_ping_ms", "ping_ms", "latency_ms", "vps_latency_ms"):
        value = network.get(key)
        if value is None:
            continue
        try:
            return f"ping {float(value):.0f}ms"
        except Exception:
            continue
    if network.get("vps_reachable") is False or network.get("vps_ping_error"):
        return "ping n/a"
    return ""

def _network_text(worker: dict[str, Any]) -> str:
    network = worker.get("network") if isinstance(worker.get("network"), dict) else {}
    if not network:
        return "rede n/a"
    kind = network.get("type") or network.get("kind") or network.get("transport") or network.get("name")
    tailscale = network.get("tailscale")
    tailscale_state = str(network.get("tailscale_state") or "").strip().lower()
    tailscale_cli = bool(network.get("tailscale_cli"))
    via_vps = bool(network.get("tailscale_via_vps_url"))
    parts: list[str] = []
    if kind and str(kind).lower() not in {"unknown", ""}:
        label = "rede ok" if str(kind).lower() == "connected" else _shorten(kind, limit=16)
        parts.append(label)
    if isinstance(tailscale, bool):
        if tailscale:
            if tailscale_cli:
                label = "ts cli ok"
            elif via_vps or tailscale_state in {"app/vpn", "vpn", "app"}:
                label = "ts app ok"
            else:
                label = "ts ok"
        else:
            label = "ts n/a" if not tailscale_cli else "ts off"
        if tailscale_state and tailscale_state not in {"unknown", "no-cli", "app/vpn"}:
            label += f"/{_shorten(tailscale_state, limit=12)}"
        parts.append(label)
    elif tailscale_state and tailscale_state not in {"unknown", ""}:
        parts.append(f"ts {_shorten(tailscale_state, limit=14)}")
    ping_label = _ping_text(network)
    if ping_label:
        parts.append(ping_label)
    if network.get("tailscale_ip_masked"):
        parts.append(str(network.get("tailscale_ip_masked")))
    return " · ".join(parts) if parts else "rede n/a"




def _simple_network_text(worker: dict[str, Any]) -> str:
    network = worker.get("network") if isinstance(worker.get("network"), dict) else {}
    if not network:
        return "rede não informada"
    parts: list[str] = []
    kind = str(network.get("type") or network.get("kind") or network.get("transport") or "").strip().lower()
    if kind and kind not in {"unknown", "connected"}:
        parts.append(_shorten(kind, limit=14))
    elif kind == "connected":
        parts.append("rede ok")
    tailscale = network.get("tailscale")
    tailscale_state = str(network.get("tailscale_state") or "").strip().lower()
    if tailscale is True or tailscale_state in {"app/vpn", "vpn", "app", "running"}:
        parts.append("rede privada ok")
    elif tailscale is False and network.get("tailscale_cli"):
        parts.append("rede privada off")
    ping_label = _ping_text(network)
    if ping_label:
        parts.append(ping_label)
    return " · ".join(parts[:3]) if parts else "rede ok"

def _worker_ping_numeric(worker: dict[str, Any]) -> float | None:
    network = worker.get("network") if isinstance(worker.get("network"), dict) else {}
    for key in ("vps_ping_ms", "ping_ms", "latency_ms", "vps_latency_ms"):
        value = network.get(key)
        if value is None:
            continue
        try:
            ms = float(value)
            if 0 <= ms < 60000:
                return ms
        except Exception:
            continue
    return None


def _worker_battery_numeric(worker: dict[str, Any]) -> float | None:
    battery = worker.get("battery") if isinstance(worker.get("battery"), dict) else {}
    for key in ("level", "percent", "percentage"):
        value = battery.get(key)
        if value is None:
            continue
        try:
            pct = float(value)
            if 0 <= pct <= 100:
                return pct
        except Exception:
            continue
    return None


def _worker_score_key(worker: dict[str, Any]) -> tuple[Any, ...]:
    ping = _worker_ping_numeric(worker)
    battery = _worker_battery_numeric(worker)
    return (
        0 if worker.get("online") else 1,
        ping if ping is not None else 999999.0,
        -(battery if battery is not None else -1.0),
        str(worker.get("name") or worker.get("worker_id") or "").casefold(),
    )

def _script_health_label(worker: dict[str, Any]) -> str:
    status = worker.get("status") if isinstance(worker.get("status"), dict) else {}
    health = worker.get("health") if isinstance(worker.get("health"), dict) else {}
    scripts = status.get("scripts") if isinstance(status.get("scripts"), dict) else {}
    if not scripts and isinstance(health.get("scripts"), dict):
        scripts = health.get("scripts")
    if not scripts:
        scripts_ok = health.get("scripts_ok")
        if scripts_ok is True:
            return "scripts ok"
        if scripts_ok is False:
            return "scripts incompletos"
        return "scripts n/a"
    complete = scripts.get("complete")
    mirrored = scripts.get("mirrored")
    if complete and mirrored:
        return "scripts ok"
    if complete:
        return "scripts ok parcial"
    return "scripts incompletos"



def _runtime_health_label(worker: dict[str, Any]) -> str:
    status = worker.get("status") if isinstance(worker.get("status"), dict) else {}
    health = worker.get("health") if isinstance(worker.get("health"), dict) else {}
    supervisor = status.get("supervisor") if isinstance(status.get("supervisor"), dict) else {}
    if not supervisor:
        sup_ok = health.get("supervisor_ok")
        if sup_ok is True:
            return "runtime ok"
        if sup_ok is False:
            return "runtime atenção"
        return "runtime n/a"
    duplicates = supervisor.get("duplicates")
    pid = supervisor.get("pid_file_pid") or supervisor.get("current_pid")
    if supervisor.get("supervisor_ok") is False or (isinstance(duplicates, int) and duplicates > 0):
        return f"runtime atenção{f' · dup {duplicates}' if isinstance(duplicates, int) and duplicates > 0 else ''}"
    if pid:
        return f"runtime ok · pid {pid}"
    return "runtime ok"


def _wake_channel_text(worker: dict[str, Any]) -> str:
    status = worker.get("status") if isinstance(worker.get("status"), dict) else {}
    sshd = status.get("sshd") if isinstance(status.get("sshd"), dict) else {}
    supervisor = status.get("supervisor") if isinstance(status.get("supervisor"), dict) else {}
    shell_autostart = status.get("shell_autostart") if isinstance(status.get("shell_autostart"), dict) else {}
    pieces: list[str] = []
    if supervisor:
        if supervisor.get("watchdog_ok") is True:
            pieces.append("watchdog ok")
        elif supervisor.get("watchdog_ok") is False:
            pieces.append("watchdog off")
    if shell_autostart:
        if shell_autostart.get("ok") is True:
            pieces.append("shell auto ok")
        elif shell_autostart.get("ok") is False:
            pieces.append("shell auto off")
    if sshd:
        if sshd.get("ok"):
            port = str(sshd.get("port") or "8022")
            pieces.append(f"SSHD ok:{port}")
        elif sshd.get("installed") is False:
            pieces.append("SSHD ausente")
        elif sshd.get("running") is False:
            pieces.append("SSHD parado")
        elif sshd.get("listening") is False:
            pieces.append("SSHD sem porta")
    return " · ".join(pieces[:4])


def _boot_health_label(worker: dict[str, Any]) -> str:
    status = worker.get("status") if isinstance(worker.get("status"), dict) else {}
    health = worker.get("health") if isinstance(worker.get("health"), dict) else {}
    boot = status.get("boot") if isinstance(status.get("boot"), dict) else {}
    if not boot and isinstance(health.get("boot"), dict):
        boot = health.get("boot")
    if not boot:
        boot_ok = health.get("boot_ok")
        if boot_ok is True:
            return "boot ok"
        if boot_ok is False:
            return "boot faltando"
        return "boot n/a"
    if boot.get("ok"):
        package = boot.get("package") if isinstance(boot.get("package"), dict) else {}
        mode = str(boot.get("mode") or "").strip()
        if package.get("available") is False:
            return "boot script ok · Termux:Boot?"
        return "boot ok" + (f" · {mode}" if mode and mode != "watchdog" else "")
    if boot.get("exists"):
        mode = str(boot.get("mode") or "").strip()
        return "boot incompleto" + (f" · {mode}" if mode else "")
    return "boot faltando"




def _queue_status_text(worker: dict[str, Any]) -> str:
    status = worker.get("status") if isinstance(worker.get("status"), dict) else {}
    queue = status.get("core_worker_jobs") if isinstance(status.get("core_worker_jobs"), dict) else {}
    if not queue:
        return ""

    state = str(queue.get("last_poll_state") or "").strip().lower()
    if state == "no_compatible_job":
        reason = _shorten(queue.get("last_poll_reason"), limit=60)
        return f"sem job compatível{f' · {reason}' if reason else ''}"
    # Estados normais como "poll agora · sem job" poluem o card principal.
    # Detalhes completos ficam em "Ver último resultado"/logs.
    return ""

def _worker_stale_note(worker: dict[str, Any]) -> str:
    age = worker.get("last_seen_age_seconds")
    try:
        age_f = float(age)
    except Exception:
        age_f = 999999.0
    if bool(worker.get("online")) and age_f <= 120:
        return ""
    status = worker.get("status") if isinstance(worker.get("status"), dict) else {}
    net_runtime = status.get("core_worker_network") if isinstance(status.get("core_worker_network"), dict) else {}
    network = worker.get("network") if isinstance(worker.get("network"), dict) else {}
    issue = str(net_runtime.get("last_error_kind") or "").replace("_", " ")
    if not issue and network.get("vps_ping_error"):
        issue = "rota/ping VPS falhou"
    prefix = f"offline { _format_age(age) }" if age is not None else "offline"
    if issue:
        return f"{prefix} · último erro: {issue}"
    return f"{prefix} · dados abaixo são último estado conhecido"


def _role_text(roles: list[str], *, limit: int = 8) -> str:
    selected = [str(role) for role in roles[:limit] if role]
    if not selected:
        return "`nenhuma`"
    return " ".join(f"`{_shorten(role, limit=24)}`" for role in selected)


def _task_name(value: object) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", str(value or "").strip().lower().replace("-", "_")).strip("_")


def _task_set(value: object) -> set[str]:
    if isinstance(value, (list, tuple, set)):
        raw_items = value
    elif isinstance(value, str):
        raw_items = value.replace(";", ",").split(",")
    else:
        raw_items = []
    result: set[str] = set()
    for item in raw_items:
        clean = _task_name(item)
        if clean:
            result.add(clean)
    return result


def _compact_failure(exc: BaseException) -> str:
    text = _redact(str(exc) or type(exc).__name__)
    match = re.search(r"HTTP\s+(\d+)\s*:\s*(\{.*\})", text, flags=re.IGNORECASE | re.DOTALL)
    if match:
        code = match.group(1)
        try:
            data = json.loads(match.group(2))
        except Exception:
            data = {}
        error = str((data or {}).get("error") or "").strip()
        if error:
            lowered = error.lower()
            if "task não suportada" in lowered or "task nao suportada" in lowered:
                return f"worker desatualizado/sem suporte para essa ação (HTTP {code})"
            return f"HTTP {code}: {_shorten(error, limit=90)}"
    lowered = text.lower()
    if "task não suportada" in lowered or "task nao suportada" in lowered:
        return "worker desatualizado/sem suporte para essa ação"
    return _shorten(text, limit=110)




def _automation_failure_hint(item: dict[str, Any]) -> str:
    detail = _shorten(_redact(item.get("last_failure_detail") or item.get("error") or ""), limit=72)
    if not detail:
        return ""
    detail = re.sub(r"^(RuntimeError|ValueError|FileNotFoundError|Exception):\s*", "", detail, flags=re.IGNORECASE)
    return detail


def _automation_phase_label(item: dict[str, Any], *, target: object = "") -> str:
    phase = str(item.get("phase") or item.get("state") or "").strip().lower()
    version = _shorten(target or "?", limit=24)
    if phase == "blocked_by_config":
        key = _shorten(item.get("blocked_key") or item.get("block_reason") or "", limit=36)
        return f"Worker: bloqueado pela configuração{f' · {key}' if key else ''}"
    labels = {
        "target_published": f"Worker: alvo {version} publicado",
        "waiting_device": f"Worker: aguardando celular ({version})",
        "waiting_worker": f"Worker: aguardando celular ({version})",
        "job_queued": f"Worker: atualização na fila ({version})",
        "downloading": f"Worker: baixando {version}",
        "validating": f"Worker: validando {version}",
        "installing": f"Worker: instalando {version}",
        "restart_pending": f"Worker: reinício pendente ({version})",
        "verifying_runtime": f"Worker: verificando runtime {version}",
        "succeeded": f"Worker: {version} em dia",
        "rolled_back": f"Worker: rollback de {version}",
        "port_conflict_control_plane_alive": "Worker: conflito de porta · control plane ativo",
        "failed": f"Worker: atualização falhou ({version})",
    }
    value = labels.get(phase, "")
    if phase in {"rolled_back", "failed"}:
        hint = _automation_failure_hint(item)
        if hint:
            value += f" · {hint}"
    return value


def _automation_status_text(snapshot_workers: list[dict[str, Any]] | None = None) -> str:
    """Renderiza a automação com o snapshot já coletado, sem esperar o registry."""
    root = _repo_root()
    for name in ("core_worker_automation_pending.json", "core_worker_automation_status.json"):
        try:
            data = json.loads((root / "data" / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        status = data.get("process_pending")
        if isinstance(status, dict):
            data = status
        agent = data.get("agent_update")
        if not isinstance(agent, dict) or not agent:
            continue
        target = agent.get("target_version") or _expected_phone_worker_version() or "?"
        label = _automation_phase_label(agent, target=target)
        if label:
            return label
        if name == "core_worker_automation_status.json":
            queued = agent.get("queued") or []
            if queued:
                return f"Worker: {len(queued)} atualização(ões) na fila"
            if not agent.get("pending"):
                continue
        if _active_workers_need_agent_version(snapshot_workers or [], target):
            return f"Worker: atualização pendente ({target})"
    return "tudo em dia"


def _worker_wake_tokens(worker: dict[str, Any]) -> set[str]:
    tokens: set[str] = set()
    for key in ("roles", "capabilities", "supported_tasks", "supportedTasks"):
        raw = worker.get(key) if isinstance(worker, dict) else None
        if isinstance(raw, (list, tuple, set)):
            items = raw
        else:
            items = re.split(r"[,;\s]+", str(raw or ""))
        for item in items:
            clean = str(item or "").strip().lower().replace("_", "-")
            clean = re.sub(r"[^a-z0-9_.:-]+", "-", clean).strip("-._:")
            if clean:
                tokens.add(clean)
                tokens.add(clean.replace("-", "_"))
    return tokens


def _worker_has_important_responsibility(worker: dict[str, Any]) -> bool:
    tokens = _worker_wake_tokens(worker)
    if tokens.intersection(CORE_WORKER_IMPORTANT_WAKE_ROLES):
        return True
    return bool(tokens.intersection(CORE_WORKER_IMPORTANT_WAKE_TASKS))


def _offline_important_worker_labels(snapshot: "WorkerSnapshot") -> list[str]:
    registry = snapshot.registry_snapshot if isinstance(snapshot.registry_snapshot, dict) else {}
    workers = registry.get("workers") if isinstance(registry.get("workers"), list) else []
    labels: list[str] = []
    for worker in workers:
        if not isinstance(worker, dict):
            continue
        if worker.get("online") or not bool(worker.get("enabled", True)):
            continue
        if not _worker_has_important_responsibility(worker):
            continue
        name = worker.get("name") or worker.get("worker_id") or "worker"
        labels.append(_shorten(name, limit=36))
    return labels


def _snapshot_has_online_worker(snapshot: "WorkerSnapshot") -> bool:
    summary = (snapshot.registry_snapshot or {}).get("summary") if isinstance(snapshot.registry_snapshot, dict) else {}
    try:
        if int((summary or {}).get("online") or 0) > 0:
            return True
    except Exception:
        pass
    return bool(snapshot.online)


def _watch_output_note(output: object) -> str:
    text = _redact(str(output or "")).strip()
    lowered = text.lower()
    if not text:
        return "watchdog sem saída"
    if "host ou token não configurados" in lowered:
        return "host/token do phone-worker ausente no .env"
    if "phone_worker_enabled=false" in lowered:
        return "PHONE_WORKER_ENABLED=false"
    if "cooldown ativo" in lowered:
        return "cooldown ativo; tentativa não enviada"
    if "phone_worker_ssh_user vazio" in lowered:
        return "SSH do celular não configurado; aguardando watchdog local"
    if "ssh não encontrado" in lowered or "ssh nao encontrado" in lowered:
        return "SSH não encontrado na VPS"
    if "probe ssh:" in lowered and "connection-refused" in lowered:
        return "porta SSH fechada/sshd parado no celular"
    if "probe ssh:" in lowered and "timeout" in lowered:
        return "SSH/Tailscale não respondeu dentro do timeout"
    if "probe ssh:" in lowered and "no-route" in lowered:
        return "sem rota da VPS até o celular"
    if "health: http 401" in lowered or "health: http 403" in lowered:
        return "phone-worker respondeu, mas token/config da VPS não bate"
    if "probe worker-http:" in lowered and "connection-refused" in lowered:
        return "porta do phone-worker fechada no celular"
    if "probe worker-http:" in lowered and "timeout" in lowered:
        return "porta do phone-worker não respondeu"
    if "não consegui acionar" in lowered or "nao consegui acionar" in lowered:
        if "auth-failed" in lowered:
            return "SSH respondeu, mas autenticação/chave falhou"
        if "connection-refused" in lowered:
            return "SSH recusado; sshd provavelmente parado"
        if "no-route" in lowered:
            return "sem rota da VPS até o celular"
        if "timeout" in lowered:
            return "SSH/Tailscale sem resposta"
        return "SSH falhou ou celular não respondeu"
    if "celular respondeu ao ssh" in lowered:
        return "SSH respondeu, mas o agent ainda não confirmou heartbeat/token/porta"
    if "worker voltou" in lowered:
        return "script informou worker voltou"
    if "worker online" in lowered:
        return "script informou worker online"
    return _shorten(text, limit=120)


def _wake_attempt_note(*, before: "WorkerSnapshot" | None, after: "WorkerSnapshot", attempt: dict[str, Any], reason: str = "manual") -> str:
    elapsed = attempt.get("elapsed_seconds")
    elapsed_text = f" em {float(elapsed):.1f}s" if isinstance(elapsed, (int, float)) else ""
    reason_label = "auto-wake" if reason == "auto" else "wake manual"
    if before is not None and _snapshot_has_online_worker(before):
        return f"✅ {reason_label}: worker já estava online"
    if _snapshot_has_online_worker(after):
        return f"✅ {reason_label}: worker voltou{elapsed_text}"
    if attempt.get("timeout"):
        return f"⚠️ {reason_label}: tentativa excedeu timeout; worker ainda offline"
    detail = _watch_output_note(attempt.get("output") or attempt.get("error") or "")
    return f"⚠️ {reason_label}: worker ainda offline · {detail}"


def _job_result_note(job_type: object, job: dict[str, Any] | None) -> str:
    kind = _task_name(job_type)
    if not isinstance(job, dict) or not job:
        return f"`{kind}` enviado; aguardando resultado"
    status = str(job.get("status") or "queued").strip().lower()
    result = job.get("result") if isinstance(job.get("result"), dict) else {}
    if status == "succeeded" and isinstance(result, dict) and result.get("ok") is False:
        status = "failed"
    raw_summary = result.get("summary") or job.get("summary") or job.get("error") or status
    summary = _shorten(raw_summary, limit=72)
    if summary.strip().lower() in {"succeeded", "success", "ok", "true"}:
        summary = ""
    suffix = f": {summary}" if summary else ""
    if status == "succeeded":
        return f"✅ `{kind}` concluído{suffix}"
    if status == "failed":
        return f"❌ `{kind}` falhou{suffix}"
    if status in {"superseded", "resolved", "resolved_by_manual_sync"}:
        return f"✅ `{kind}` superado{suffix}"
    if status == "running":
        return f"⏳ `{kind}` em execução"
    if status == "queued":
        return f"⏳ `{kind}` aguardando worker"
    return f"`{kind}`{suffix or f': {status}'}"


def _status_badge(status: object) -> tuple[str, str]:
    raw = str(status or "desconhecido").strip().lower()
    if raw == "succeeded":
        return "✅", "concluído"
    if raw == "failed":
        return "❌", "falhou"
    if raw == "running":
        return "⏳", "em execução"
    if raw == "queued":
        return "🕒", "aguardando"
    if raw == "expired":
        return "⌛", "expirado"
    if raw in {"superseded", "resolved", "resolved_by_manual_sync"}:
        return "✅", "superado"
    return "📄", raw or "desconhecido"


def _check_text(value: object, *, ok_label: str = "ok", fail_label: str = "atenção") -> str:
    if value is True:
        return f"✅ {ok_label}"
    if value is False:
        return f"⚠️ {fail_label}"
    return "—"


def _job_elapsed_seconds(job: dict[str, Any], result: dict[str, Any]) -> float | None:
    for key in ("duration_seconds", "elapsed_seconds"):
        if result.get(key) is not None:
            with contextlib.suppress(Exception):
                return max(0.0, float(result.get(key)))
        if job.get(key) is not None:
            with contextlib.suppress(Exception):
                return max(0.0, float(job.get(key)))
    started = job.get("started_at") or result.get("started_at")
    finished = job.get("finished_at") or result.get("finished_at") or job.get("updated_at")
    if started and finished:
        with contextlib.suppress(Exception):
            return max(0.0, float(finished) - float(started))
    return None


def _append_job_technical_lines(lines: list[str], *, job: dict[str, Any], result: dict[str, Any]) -> None:
    lines.append("")
    lines.append("### Detalhes técnicos")
    compact_job = {
        key: job.get(key)
        for key in ("job_id", "type", "status", "created_at", "updated_at", "started_at", "finished_at", "worker_id", "target_worker_id", "attempts", "lease_until")
        if job.get(key) not in (None, "", [], {})
    }
    if compact_job:
        lines.append("`job`: " + _shorten(_redact(json.dumps(compact_job, ensure_ascii=False, separators=(",", ":"))), limit=520))
    interesting_keys = [
        "source", "scripts", "battery", "network", "ping", "tailscale", "services",
        "ffmpeg", "ffprobe", "lines", "error_lines", "path", "work_dir",
    ]
    shown = 0
    for key in interesting_keys:
        if key not in result:
            continue
        value = result.get(key)
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":")) if isinstance(value, (dict, list)) else str(value)
        lines.append(f"`{key}`: {_shorten(_redact(text), limit=520)}")
        shown += 1
        if shown >= 6:
            break
    for tail_key, label in (("stderr_tail", "stderr"), ("stdout_tail", "stdout"), ("tail", "log")):
        tail = result.get(tail_key)
        if isinstance(tail, str) and tail.strip():
            tail = _redact(tail.strip())
            nl = chr(10)
            lines.append(f"```txt{nl}{label}:{nl}" + tail[-900:] + f"{nl}```")
            break


def _job_detail_text(job: dict[str, Any] | None, *, include_technical: bool = False) -> str:
    if not isinstance(job, dict) or not job:
        return "Nenhum resultado recente encontrado para este worker."
    raw_status = str(job.get("status") or "desconhecido").strip().lower()
    kind = _task_name(job.get("type") or "job")
    result = job.get("result") if isinstance(job.get("result"), dict) else {}
    if raw_status == "succeeded" and isinstance(result, dict) and result.get("ok") is False:
        raw_status = "failed"
    icon, status_label = _status_badge(raw_status)
    lines = [
        f"## {icon} Resultado do worker",
        f"**Ação:** `{_shorten(kind, limit=48)}`",
        f"**Status:** `{_shorten(status_label, limit=32)}`",
    ]
    worker_id = job.get("worker_id") or job.get("target_worker_id")
    if worker_id:
        lines.append(f"**Worker:** `{_shorten(worker_id, limit=72)}`")
    duration = _job_elapsed_seconds(job, result)
    if duration is not None:
        lines.append(f"**Duração:** `{duration:.1f}s`")
    summary = result.get("summary") or job.get("summary") or job.get("error")
    if summary:
        lines.append(f"**Resumo:** {_shorten(_redact(summary), limit=300)}")
    if job.get("error") and job.get("error") != summary:
        lines.append(f"**Erro:** `{_shorten(_redact(job.get('error')), limit=260)}`")

    if kind == "boot_status" and result:
        checks = [
            ("Script", result.get("exists")),
            ("Executável", result.get("executable")),
            ("Conteúdo", result.get("content_ok")),
            ("Termux:Boot", result.get("package_available")),
        ]
        lines.append("")
        lines.append("### Boot")
        lines.append(" · ".join(f"{name}: {_check_text(ok)}" for name, ok in checks))
        if result.get("path"):
            lines.append(f"**Caminho:** `{_shorten(result.get('path'), limit=120)}`")
        if result.get("warning"):
            lines.append(f"**Aviso:** {_shorten(result.get('warning'), limit=220)}")
    elif kind == "log_summary" and result:
        counts = result.get("counts") if isinstance(result.get("counts"), dict) else {}
        if counts:
            top_counts = ", ".join(f"{k}={v}" for k, v in sorted(counts.items(), key=lambda kv: int(kv[1] or 0), reverse=True)[:8] if v)
            if top_counts:
                lines.append(f"**Contagens:** `{_shorten(top_counts, limit=240)}`")
        top_messages = result.get("top_messages") if isinstance(result.get("top_messages"), list) else []
        if top_messages:
            lines.append("")
            lines.append("### Mais repetidos")
            for item in top_messages[:5]:
                if isinstance(item, dict):
                    lines.append(f"- `{item.get('count')}`× {_shorten(_redact(item.get('message')), limit=160)}")
        recent = result.get("recent") if isinstance(result.get("recent"), list) else []
        if recent:
            lines.append("")
            lines.append("### Recentes importantes")
            for item in recent[-5:]:
                lines.append(f"- {_shorten(_redact(item), limit=170)}")

    if include_technical:
        _append_job_technical_lines(lines, job=job, result=result)
    elif result:
        lines.append("")
        lines.append("-# Detalhes técnicos ocultos. Use o botão abaixo se precisar depurar.")
    return chr(10).join(lines)[:3800 if include_technical else 1900]


def _worker_detail_text(worker: dict[str, Any] | None) -> str:
    if not isinstance(worker, dict) or not worker:
        return "Selecione um celular registrado para ver os detalhes."
    name = _shorten(worker.get("name") or worker.get("worker_id") or "Core Worker", limit=64)
    worker_id = _shorten(worker.get("worker_id") or "", limit=72)
    online = "online" if worker.get("online") else "offline"
    seen = _format_age(worker.get("last_seen_age_seconds"))
    version = _agent_version_label(worker.get("version"))
    roles = [str(role) for role in (worker.get("roles") or []) if role]
    caps = [str(role) for role in (worker.get("capabilities") or []) if role]
    supported = [str(task) for task in (worker.get("supported_tasks") or worker.get("supportedTasks") or []) if task]
    lines = [
        f"## 📱 {name}",
        f"**Estado:** {online} · visto {seen}",
        f"**Versão:** `{version}`",
        f"**Perfil:** {_worker_profile_label(worker)}",
        f"**Modo:** {_worker_runtime_label(worker)}",
        f"**Bateria:** {_battery_text(worker)}",
        f"**Rede:** {_network_text(worker)}",
        f"**Scripts:** {_script_health_label(worker)}",
        f"**Boot automático:** {_boot_health_label(worker)}",
        f"**Canal wake:** {_wake_channel_text(worker) or 'não reportado'}",
        f"**Runtime:** {_runtime_health_label(worker)}",
        "",
        "### Funções",
        _role_text(roles, limit=16),
    ]
    if caps and caps != roles:
        lines.extend(["", "### Capacidades", _role_text(caps, limit=16)])
    if supported:
        compact_tasks = ", ".join(f"`{_shorten(task, limit=28)}`" for task in supported[:18])
        if len(supported) > 18:
            compact_tasks += f" +{len(supported) - 18}"
        lines.extend(["", "### Ações suportadas", compact_tasks])
    lines.extend(["", "### Técnico", f"ID: `{worker_id}`"])
    endpoint = worker.get("endpoint")
    if endpoint:
        lines.append(f"Endpoint: `{_shorten(endpoint, limit=120)}`")
    return "\n".join(lines)[:1900]


def _profile_help_text() -> str:
    lines = ["Perfis disponíveis:"]
    for key, roles in WORKER_ROLE_PROFILES.items():
        label = WORKER_ROLE_PROFILE_DESCRIPTIONS.get(key, "")
        lines.append(f"`{key}` — {label}: " + ", ".join(_role_label(role) for role in roles[:8]))
    return "\n".join(lines)


def _has_online_registry_worker(snapshot: "WorkerSnapshot") -> bool:
    summary = (snapshot.registry_snapshot or {}).get("summary") if isinstance(snapshot.registry_snapshot, dict) else {}
    try:
        return int((summary or {}).get("online") or 0) > 0
    except Exception:
        return False


@dataclass(slots=True)
class WorkerSnapshot:
    enabled: bool
    configured: bool
    online: bool
    host: str = ""
    port: str = "8766"
    scheme: str = "http"
    name: str = "Core Phone Worker"
    roles: list[str] = field(default_factory=list)
    status: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    checked_at: float = field(default_factory=time.time)
    action_note: str = ""
    watch_output: str = ""
    registry_snapshot: dict[str, Any] = field(default_factory=dict)
    registry_error: str = ""

    @property
    def base_url_label(self) -> str:
        if not self.configured:
            return "não configurado"
        return f"{self.scheme}://{_host_label(self.host)}:{self.port}"

    @property
    def state_label(self) -> str:
        registered_online = int(((self.registry_snapshot or {}).get("summary") or {}).get("online") or 0)
        if registered_online > 0:
            noun = "celular" if registered_online == 1 else "celulares"
            return f"🟢 **Operacional** · {registered_online} {noun} online"
        if self.online:
            return "🟢 **Operacional** · runtime direto online"
        if not self.enabled:
            return "⚫ **Desativado**"
        if not self.configured:
            return "🟠 **Configuração incompleta**"
        return "🔴 **Offline** · nenhum celular disponível"

    @property
    def accent(self) -> discord.Color:
        summary = (self.registry_snapshot or {}).get("summary") if isinstance(self.registry_snapshot, dict) else {}
        if int((summary or {}).get("online") or 0) > 0 or self.online:
            return discord.Color.green()
        if self.configured and self.enabled:
            return discord.Color.orange()
        return discord.Color.dark_grey()



class WorkerRolesEditorView(discord.ui.LayoutView):
    def __init__(self, parent: "WorkersPanelView", *, worker: dict[str, Any]):
        super().__init__(timeout=180.0)
        self.parent = parent
        self.cog = parent.cog
        self.owner_id = parent.owner_id
        self.worker_id = str(worker.get("worker_id") or "")
        self.worker_name = _shorten(worker.get("name") or self.worker_id or "Core Worker", limit=48)
        self.profile = "manter"
        self.selected_features: set[str] = _feature_values_from_worker(worker)
        if not self.selected_features:
            self.selected_features = _profile_feature_values("midia")
        self._rebuild()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if int(getattr(interaction.user, "id", 0) or 0) == self.owner_id:
            return True
        if interaction.response.is_done():
            await interaction.followup.send("Só quem abriu o painel pode editar este worker.", ephemeral=True)
        else:
            await interaction.response.send_message("Só quem abriu o painel pode editar este worker.", ephemeral=True)
        return False

    def _clear_items(self) -> None:
        for item in list(self.children):
            self.remove_item(item)

    def _new_select(self, **kwargs: Any):
        select_cls = getattr(discord.ui, "StringSelect", None) or getattr(discord.ui, "Select")
        return select_cls(**kwargs)

    def _profile_options(self) -> list[discord.SelectOption]:
        return [
            discord.SelectOption(label="Manter seleção atual", value="manter", description="Não troca o perfil base sozinho", emoji="📌", default=self.profile == "manter"),
            discord.SelectOption(label="Leve", value="leve", description="Reserva, diagnóstico e logs", emoji="🍃", default=self.profile == "leve"),
            discord.SelectOption(label="Normal", value="midia", description="Perfil recomendado", emoji="🎧", default=self.profile == "midia"),
            discord.SelectOption(label="Completo", value="completo", description="Mídia + manutenção", emoji="🧰", default=self.profile == "completo"),
            discord.SelectOption(label="Turbo", value="turbo", description="Ajuda máxima para acelerar a VPS", emoji="⚡", default=self.profile == "turbo"),
        ]

    def _feature_options(self) -> list[discord.SelectOption]:
        options: list[discord.SelectOption] = []
        selected = set(self.selected_features)
        for feature in WORKER_EDITABLE_FEATURES:
            value = str(feature.get("value") or "")
            if not value:
                continue
            options.append(discord.SelectOption(
                label=str(feature.get("label") or value)[:100],
                value=value[:100],
                description=_shorten(feature.get("description") or "", limit=100),
                emoji=str(feature.get("emoji") or "🧩"),
                default=value in selected,
            ))
        return options[:25]

    def _preview_text(self) -> str:
        roles, caps, tasks = _roles_caps_tasks_for_features(self.selected_features, profile=(self.profile if self.profile != "manter" else ""))
        role_preview = ", ".join(_role_label(role) for role in roles[:10]) or "Base do worker"
        task_preview = ", ".join(f"`{task}`" for task in tasks[:12]) or "`ping`/`status`"
        if len(tasks) > 12:
            task_preview += f" +{len(tasks) - 12}"
        return (
            f"## 🧩 Editar funções do celular\n"
            f"**Worker:** {_shorten(self.worker_name, limit=64)}\n"
            "Escolha por opções. Nada de digitar lista de funções na mão.\n\n"
            f"**Perfil base:** `{self.profile}`\n"
            f"**Funções finais:** {role_preview}\n"
            f"**Jobs que serão declarados:** {task_preview}\n"
            "-# Isso salva um override manual no registry. O agent ainda deve estar atualizado para executar os jobs."
        )

    def _rebuild(self, *, done: str = "") -> None:
        self._clear_items()
        if done:
            self.add_item(discord.ui.Container(discord.ui.TextDisplay(done[:1900]), accent_color=discord.Color.green()))
            return
        profile_select = self._new_select(
            placeholder="Perfil base",
            min_values=1,
            max_values=1,
            options=self._profile_options(),
        )
        profile_select.callback = self._select_profile
        feature_options = self._feature_options()
        features_select = self._new_select(
            placeholder="Funções deste celular",
            min_values=1,
            max_values=min(25, len(feature_options)),
            options=feature_options,
        )
        features_select.callback = self._select_features
        apply_button = discord.ui.Button(label="Aplicar funções", emoji="✅", style=discord.ButtonStyle.primary)
        apply_button.callback = self._apply
        cancel_button = discord.ui.Button(label="Fechar", emoji="✖️", style=discord.ButtonStyle.secondary)
        cancel_button.callback = self._cancel
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay(self._preview_text()),
            discord.ui.Separator(),
            discord.ui.ActionRow(profile_select),
            discord.ui.ActionRow(features_select),
            discord.ui.ActionRow(apply_button, cancel_button),
            accent_color=discord.Color.blurple(),
        ))

    async def _select_profile(self, interaction: discord.Interaction) -> None:
        values = list(getattr(getattr(interaction, "data", None), "get", lambda _k, _d=None: _d)("values", []) or [])
        if not values:
            with contextlib.suppress(Exception):
                values = list(getattr(interaction, "values", []) or [])
        profile = _normalize_worker_profile(str((values or ["manter"])[0] or "manter"), default="midia")
        if str((values or [""])[0]) == "manter":
            profile = "manter"
        self.profile = profile
        if profile != "manter":
            self.selected_features = _profile_feature_values(profile)
        self._rebuild()
        await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

    async def _select_features(self, interaction: discord.Interaction) -> None:
        values = list(getattr(getattr(interaction, "data", None), "get", lambda _k, _d=None: _d)("values", []) or [])
        if not values:
            with contextlib.suppress(Exception):
                values = list(getattr(interaction, "values", []) or [])
        self.selected_features = {str(value) for value in values if str(value) in _FEATURE_BY_VALUE}
        self.selected_features.add("phone-worker")
        self._rebuild()
        await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

    async def _apply(self, interaction: discord.Interaction) -> None:
        await safe_defer_interaction(interaction, thinking=False, log=logger, label="workers.roles_editor")
        roles, caps, tasks = _roles_caps_tasks_for_features(self.selected_features, profile=(self.profile if self.profile != "manter" else ""))
        try:
            await self.cog._update_core_worker_roles(self.worker_id, ", ".join(roles), ", ".join(caps), ", ".join(tasks))
            self.parent.snapshot = await self.cog._collect_workers_snapshot(action_note=f"funções atualizadas por seleção · {_shorten(self.worker_name, limit=32)}")
            self.parent._ensure_selected_worker()
            self.parent._rebuild_layout()
            if self.parent.message is not None:
                await self.parent.message.edit(view=self.parent, allowed_mentions=discord.AllowedMentions.none())
            text = "✅ Funções atualizadas.\n\n" + _role_text(roles, limit=16) + "\n\nJobs: " + ", ".join(f"`{task}`" for task in tasks[:20])
            self._rebuild(done=text[:1900])
            await safe_edit_original_or_message(
                interaction,
                view=self,
                allowed_mentions=discord.AllowedMentions.none(),
                log=logger,
                label="workers.roles_editor",
            )
        except Exception as exc:
            text = f"Não consegui atualizar as funções: {_compact_failure(exc)}"
            self._rebuild(done=text)
            await safe_edit_original_or_message(
                interaction,
                view=self,
                allowed_mentions=discord.AllowedMentions.none(),
                log=logger,
                label="workers.roles_editor",
            )

    async def _cancel(self, interaction: discord.Interaction) -> None:
        self._rebuild(done="Edição fechada. Nada foi alterado.")
        await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())


class LastJobResultView(discord.ui.LayoutView):
    def __init__(self, *, owner_id: int, job: dict[str, Any] | None):
        super().__init__(timeout=120.0)
        self.owner_id = int(owner_id or 0)
        self.job = job if isinstance(job, dict) else None
        self.show_technical = False
        self._rebuild()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if int(getattr(interaction.user, "id", 0) or 0) == self.owner_id:
            return True
        if interaction.response.is_done():
            await interaction.followup.send("Só quem abriu o painel pode ver esses detalhes.", ephemeral=True)
        else:
            await interaction.response.send_message("Só quem abriu o painel pode ver esses detalhes.", ephemeral=True)
        return False

    def _clear_items(self) -> None:
        for item in list(self.children):
            self.remove_item(item)

    def _rebuild(self) -> None:
        self._clear_items()
        if not self.job:
            container = discord.ui.Container()
            container.add_item(discord.ui.TextDisplay("Nenhum resultado recente encontrado para este worker."))
            self.add_item(container)
            return
        container = discord.ui.Container()
        container.add_item(discord.ui.TextDisplay(_job_detail_text(self.job, include_technical=self.show_technical)))
        row = discord.ui.ActionRow()
        label = "Ocultar detalhes técnicos" if self.show_technical else "Mostrar detalhes técnicos"
        button = discord.ui.Button(label=label, emoji="🧾", style=discord.ButtonStyle.secondary)
        button.callback = self._toggle_technical
        row.add_item(button)
        container.add_item(row)
        self.add_item(container)

    async def _toggle_technical(self, interaction: discord.Interaction) -> None:
        self.show_technical = not self.show_technical
        self._rebuild()
        await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

class WorkersPanelView(discord.ui.LayoutView):
    def __init__(
        self,
        cog: "WorkersCommandMixin",
        *,
        owner_id: int,
        snapshot: WorkerSnapshot,
        selected_worker_id: str = "",
        selected_action_category: str = "quick",
    ):
        super().__init__(timeout=WORKERS_PANEL_TIMEOUT_SECONDS)
        self.cog = cog
        self.owner_id = int(owner_id)
        self.snapshot = snapshot
        self.selected_worker_id = str(selected_worker_id or "")
        # O painel antigo tinha categorias demais. Mantemos o atributo só para
        # compatibilidade com mensagens já abertas, mas o select visível agora
        # mostra apenas as ações realmente úteis.
        self.selected_action_category = "main"
        self.message: discord.Message | None = None
        self._ensure_selected_worker()
        self._rebuild_layout()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if int(getattr(interaction.user, "id", 0) or 0) == self.owner_id:
            return True
        message = "Só quem abriu o painel de workers pode usar esses controles."
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
        return False

    async def on_timeout(self) -> None:
        self._rebuild_layout(expired=True)
        with contextlib.suppress(Exception):
            if self.message is not None:
                await self.message.edit(view=self, allowed_mentions=discord.AllowedMentions.none())

    def _clear_items(self) -> None:
        for item in list(self.children):
            self.remove_item(item)

    def _registry_workers(self) -> list[dict[str, Any]]:
        registry = self.snapshot.registry_snapshot or {}
        workers = registry.get("workers") if isinstance(registry.get("workers"), list) else []
        return [worker for worker in workers if isinstance(worker, dict)
                and str(worker.get("runtime_kind") or "").lower() != "apk"
                and not str(worker.get("source") or "").lower().startswith("core-worker-apk")]

    @staticmethod
    def _physical_worker_id(worker: dict[str, Any]) -> str:
        return str(
            worker.get("physical_worker_id")
            or worker.get("parent_worker_id")
            or worker.get("worker_id")
            or ""
        ).strip()

    def _physical_groups(self) -> list[list[dict[str, Any]]]:
        groups: dict[str, list[dict[str, Any]]] = {}
        for worker in self._registry_workers():
            physical_id = self._physical_worker_id(worker)
            if not physical_id:
                continue
            groups.setdefault(physical_id, []).append(worker)
        return list(groups.values())

    @staticmethod
    def _preferred_runtime(members: list[dict[str, Any]]) -> dict[str, Any] | None:
        if not members:
            return None

        def score(worker: dict[str, Any]) -> tuple[Any, ...]:
            return (
                1 if worker.get("online") else 0,
                1 if worker.get("enabled") is not False else 0,
                float(worker.get("last_seen") or 0),
            )

        return max(members, key=score)

    def _visible_registry_workers(self) -> list[dict[str, Any]]:
        visible: list[dict[str, Any]] = []
        for members in self._physical_groups():
            preferred = self._preferred_runtime(members)
            if preferred is not None:
                visible.append(preferred)
        visible.sort(key=_worker_score_key)
        return visible

    def _physical_group_for_worker_id(self, worker_id: str) -> list[dict[str, Any]]:
        wanted = str(worker_id or "").strip()
        if not wanted:
            return []
        for members in self._physical_groups():
            if any(str(item.get("worker_id") or "") == wanted for item in members):
                return members
        return []

    @staticmethod
    def _group_parent(members: list[dict[str, Any]]) -> dict[str, Any] | None:
        if not members:
            return None
        physical_id = str(members[0].get("physical_worker_id") or members[0].get("parent_worker_id") or members[0].get("worker_id") or "").strip()
        return next((item for item in members if str(item.get("worker_id") or "") == physical_id), None)

    def _group_display_name(self, members: list[dict[str, Any]]) -> str:
        parent = self._group_parent(members)
        preferred = self._preferred_runtime(members) or {}
        physical_id = self._physical_worker_id(preferred)
        return str(
            (parent or {}).get("name")
            or preferred.get("name")
            or physical_id
            or "Core Worker"
        ).strip()

    def _online_registry_workers(self) -> list[dict[str, Any]]:
        workers = [worker for worker in self._visible_registry_workers() if worker.get("online")]
        workers.sort(key=_worker_score_key)
        return workers

    def _has_legacy_worker(self) -> bool:
        return bool(self.snapshot.configured and self.snapshot.online and not _has_online_registry_worker(self.snapshot))

    def _worker_choices_exist(self) -> bool:
        return bool(self._visible_registry_workers() or self._has_legacy_worker())

    def _ensure_selected_worker(self) -> None:
        workers = self._visible_registry_workers()
        online_workers = self._online_registry_workers()
        worker_ids = [str(worker.get("worker_id") or "") for worker in workers if worker.get("worker_id")]
        if self.selected_worker_id == AUTO_WORKER_ID and len(online_workers) >= 2:
            return
        if self.selected_worker_id:
            if self.selected_worker_id in worker_ids or (self.selected_worker_id == LEGACY_WORKER_ID and self._has_legacy_worker()):
                return
            members = self._physical_group_for_worker_id(self.selected_worker_id)
            preferred = self._preferred_runtime(members)
            if preferred and preferred.get("worker_id"):
                self.selected_worker_id = str(preferred.get("worker_id"))
                return
        if len(online_workers) >= 2:
            self.selected_worker_id = AUTO_WORKER_ID
            return
        online = online_workers[0] if online_workers else None
        if isinstance(online, dict):
            self.selected_worker_id = str(online.get("worker_id") or "")
            return
        first = next((worker for worker in workers if worker.get("worker_id")), None)
        if isinstance(first, dict):
            self.selected_worker_id = str(first.get("worker_id") or "")
            return
        self.selected_worker_id = LEGACY_WORKER_ID if self._has_legacy_worker() else ""

    def _selected_worker(self) -> dict[str, Any] | None:
        wanted = str(self.selected_worker_id or "")
        for worker in self._registry_workers():
            if str(worker.get("worker_id") or "") == wanted:
                return worker
        return None

    def _selected_is_legacy(self) -> bool:
        return self.selected_worker_id == LEGACY_WORKER_ID and self._has_legacy_worker()

    def _selected_is_auto(self) -> bool:
        return self.selected_worker_id == AUTO_WORKER_ID and len(self._online_registry_workers()) >= 2

    def _job_target_worker_id(self) -> str:
        if self._selected_is_legacy() or self._selected_is_auto():
            return ""
        worker = self._selected_worker()
        if not worker:
            return ""
        return str(worker.get("worker_id") or "")

    def _worker_select_options(self) -> list[discord.SelectOption]:
        options: list[discord.SelectOption] = []
        online_workers = self._online_registry_workers()
        if len(online_workers) >= 2:
            best = online_workers[0]
            best_group = self._physical_group_for_worker_id(str(best.get("worker_id") or ""))
            best_name = _shorten(self._group_display_name(best_group), limit=28)
            options.append(discord.SelectOption(
                label="Melhor celular disponível",
                value=AUTO_WORKER_ID,
                description=_shorten(f"failover automático · melhor agora: {best_name}", limit=100),
                emoji="⚙️",
                default=(self.selected_worker_id == AUTO_WORKER_ID),
            ))
        for members in self._physical_groups()[:24]:
            worker = self._preferred_runtime(members)
            if not worker:
                continue
            worker_id = str(worker.get("worker_id") or "").strip()
            if not worker_id:
                continue
            name = _shorten(self._group_display_name(members), limit=80)
            parent = self._group_parent(members)
            details: list[str] = []
            if parent is not None:
                details.append("Termux" if parent.get("online") else "Termux offline")
            online = any(bool(item.get("online")) for item in members)
            options.append(discord.SelectOption(
                label=name[:100],
                value=worker_id[:100],
                description=_shorten(" · ".join(details) or ("online" if online else "offline"), limit=100),
                emoji="🟢" if online else "🔴",
                default=(worker_id == self.selected_worker_id),
            ))
        if self._has_legacy_worker():
            roles = ", ".join(self.snapshot.roles[:3]) or "phone-worker"
            options.append(discord.SelectOption(
                label=_shorten(self.snapshot.name or "phone-worker direto", limit=100),
                value=LEGACY_WORKER_ID,
                description=_shorten(f"direto online · {roles}", limit=100),
                emoji="🟢",
                default=(self.selected_worker_id == LEGACY_WORKER_ID),
            ))
        return options

    def _selected_supported_tasks(self) -> set[str] | None:
        if self._selected_is_auto():
            union: set[str] = set()
            for worker in self._online_registry_workers():
                supported = _task_set(worker.get("supported_tasks"))
                if not supported:
                    return None
                union.update(supported)
            return union
        if self._selected_is_legacy():
            status = self.snapshot.status if isinstance(self.snapshot.status, dict) else {}
            supported = _task_set(status.get("supported_tasks"))
            legacy_direct = {
                "ping", "status", "worker_self_check", "diagnostic_basic",
                "worker_logs", "worker_update",
                "boot_status", "boot_repair", "service_status", "service_start",
                "service_stop", "service_restart", "network_probe", "tailscale_status",
            }
            return supported | legacy_direct
        worker = self._selected_worker()
        if not worker:
            return set()
        supported = _task_set(worker.get("supported_tasks")) or _task_set(worker.get("supportedTasks"))
        if not supported:
            health = worker.get("health") if isinstance(worker.get("health"), dict) else {}
            status = worker.get("status") if isinstance(worker.get("status"), dict) else {}
            supported = (
                _task_set(health.get("supported_tasks"))
                or _task_set(health.get("supportedTasks"))
                or _task_set(status.get("supported_tasks"))
                or _task_set(status.get("supportedTasks"))
            )
        # None = worker registrado antigo/externo sem declarar suporte; manter ações visíveis.
        return supported or None

    def _panel_action_specs_for_selected(self) -> list[dict[str, Any]]:
        selected_worker = self._selected_worker()
        specs: list[dict[str, Any]] = [
            {"label": "Recovery de pareamento", "value": "_pairing_modal", "description": "Código manual excepcional", "emoji": "🔐", "panel_action": "pair", "category": "organize"},
            {"label": "Como adicionar", "value": "_onboarding_guide", "description": "Guia simples", "emoji": "📲", "panel_action": "onboarding", "category": "add"},
            {"label": "Testar troca automática", "value": "_failover_test", "description": "Precisa de 2+ workers", "emoji": "🧪", "panel_action": "failover", "category": "add"},
            {"label": "Limpar jobs", "value": "_cleanup_jobs", "description": "Remove travados/antigos", "emoji": "🧹", "panel_action": "cleanup", "category": "organize"},
        ]
        if selected_worker is not None or self._selected_is_legacy() or self._selected_is_auto():
            specs.append({"label": "Ver último resultado", "value": "_show_last_result", "description": "Detalhes do último job", "emoji": "📄", "panel_action": "last_result", "category": "quick"})

        if _ssh_transport_enabled(selected_worker):
            specs.append({"label": "Detalhes da conexão", "value": "_connection_details", "description": "Canais SSH, latência e recuperação", "emoji": "🔗", "panel_action": "connection", "category": "quick"})

        if selected_worker is not None:
            specs.extend([
                {"label": "Detalhes do celular", "value": "_worker_details", "description": "Resumo completo", "emoji": "📱", "panel_action": "details", "category": "quick"},
                {"label": "Renomear celular", "value": "_rename_worker", "description": "Troca o nome exibido", "emoji": "✏️", "panel_action": "rename", "category": "organize"},
                {"label": "Editar funções", "value": "_edit_roles", "description": "Perfil + extras/remoções", "emoji": "🧩", "panel_action": "roles", "category": "organize"},
            ])
            if selected_worker.get("enabled", True):
                specs.append({"label": "Pausar celular", "value": "_pause_worker", "description": "Não recebe jobs", "emoji": "⏸️", "panel_action": "pause", "category": "organize"})
            else:
                specs.append({"label": "Ativar celular", "value": "_resume_worker", "description": "Volta a receber jobs", "emoji": "▶️", "panel_action": "resume", "category": "organize"})
            if not selected_worker.get("online"):
                specs.append({"label": "Remover offline", "value": "_delete_worker", "description": "Remove do registry", "emoji": "🗑️", "panel_action": "delete", "category": "organize"})
        return specs

    def _action_specs_for_selected(self, *, category: str | None = None) -> list[dict[str, Any]]:
        supported = self._selected_supported_tasks()
        specs_by_value: dict[str, dict[str, Any]] = {}

        def add_if_visible(spec: dict[str, Any]) -> None:
            value = str(spec.get("value") or "")
            if value not in WORKER_PANEL_ACTION_VALUES:
                return
            specs_by_value.setdefault(value, dict(spec))

        for spec in self._panel_action_specs_for_selected():
            add_if_visible(spec)

        for spec in WORKER_ACTION_SPECS:
            value = str(spec.get("value") or "")
            if value not in WORKER_PANEL_ACTION_VALUES:
                continue
            if spec.get("ssh_only") and not _ssh_transport_enabled(self._selected_worker()):
                continue
            job_type = _task_name(spec.get("job_type"))
            requires_declared = bool(spec.get("requires_declared"))
            if requires_declared and (supported is None or job_type not in supported):
                continue
            if supported is not None and job_type not in supported:
                continue
            if value == "ping" and _ssh_transport_enabled(self._selected_worker()):
                spec = {**spec, "label": "Testar conexão", "description": "Confirma ida e volta pelo SSH", "emoji": "📡"}
            add_if_visible(spec)

        return sorted(
            specs_by_value.values(),
            key=lambda item: WORKER_PANEL_ACTION_ORDER_INDEX.get(str(item.get("value") or ""), 999),
        )

    def _category_select_options(self) -> list[discord.SelectOption]:
        return []

    def _action_select_options(self) -> list[discord.SelectOption]:
        specs = self._action_specs_for_selected()
        if not specs:
            return [discord.SelectOption(
                label="Sem ações disponíveis",
                value="_unsupported",
                description="Atualize o worker ou escolha outro celular",
                emoji="⚠️",
            )]
        return [
            discord.SelectOption(
                label=str(spec["label"])[:100],
                value=str(spec["value"])[:100],
                description=_shorten(spec.get("description"), limit=100),
                emoji=str(spec.get("emoji") or "⚙️"),
            )
            for spec in specs[:25]
        ]

    def _new_select(self, **kwargs: Any):
        select_cls = getattr(discord.ui, "StringSelect", None) or getattr(discord.ui, "Select")
        return select_cls(**kwargs)

    def _rebuild_layout(self, *, expired: bool = False) -> None:
        self._clear_items()
        snapshot = self.snapshot
        if expired:
            self.add_item(discord.ui.Container(
                discord.ui.TextDisplay(
                    "# 📱 Core Workers\n"
                    "Painel expirado. Use `workers`, `worker` ou `w` para abrir novamente."
                ),
                accent_color=discord.Color.dark_grey(),
            ))
            return

        self._ensure_selected_worker()
        summary = (snapshot.registry_snapshot or {}).get("summary") if isinstance(snapshot.registry_snapshot, dict) else {}
        queued = int((summary or {}).get('jobs_queued') or 0)
        running = int((summary or {}).get('jobs_running') or 0)
        online = int((summary or {}).get('online') or 0)
        pairings = int((summary or {}).get('pairings_active') or 0)
        queue_label = "livre"
        if queued or running:
            queue_label = f"{queued} na fila · {running} em execução"
            if queued and not online and not self._has_legacy_worker():
                queue_label += " · sem celular online"
        registry_workers = []
        if isinstance(snapshot.registry_snapshot, dict):
            registry_workers = [w for w in (snapshot.registry_snapshot.get("workers") or []) if isinstance(w, dict)]
        automation_label = _shorten(_automation_status_text(registry_workers), limit=190)
        if snapshot.registry_error:
            automation_label = _shorten(f"{automation_label} · registry: {snapshot.registry_error}", limit=190)
        pairing_note = f" · {pairings} código{'s' if pairings != 1 else ''} de pareamento ativo{'s' if pairings != 1 else ''}" if pairings else ""
        header = discord.ui.TextDisplay(
            "# 📱 Core Workers\n"
            f"{snapshot.state_label}{pairing_note}\n"
            f"**Fila:** {queue_label}\n"
            f"**Atualização:** {automation_label}"
        )


        worker_options = self._worker_select_options()
        worker_select = None
        action_select = None
        if worker_options:
            worker_select = self._new_select(
                placeholder="Selecionar celular",
                min_values=1,
                max_values=1,
                options=worker_options,
                disabled=False,
            )
            worker_select.callback = self._select_worker

            action_options = self._action_select_options()
            action_disabled = bool(action_options and str(action_options[0].value) == "_unsupported")
            action_placeholder = "Escolher ação" if not action_disabled else "Sem ações disponíveis"
            action_select = self._new_select(
                placeholder=action_placeholder,
                min_values=1,
                max_values=1,
                options=action_options,
                disabled=action_disabled,
            )
            action_select.callback = self._select_action

        refresh = discord.ui.Button(label="Atualizar", emoji="🔄", style=discord.ButtonStyle.primary)
        refresh.callback = self._refresh_panel

        connect = discord.ui.Button(label="Guia de conexão SSH", emoji="🔗", style=discord.ButtonStyle.secondary)
        connect.callback = self._show_onboarding_guide

        wake = discord.ui.Button(
            label="Acordar phone-worker",
            emoji="📡",
            style=discord.ButtonStyle.secondary,
            disabled=not snapshot.configured,
        )
        wake.callback = self._wake_worker

        components: list[Any] = [
            header,
            discord.ui.Separator(),
            discord.ui.TextDisplay("\n".join(self._selected_worker_lines(snapshot))),
        ]
        if worker_select is not None and action_select is not None:
            components.extend([
                discord.ui.Separator(),
                discord.ui.ActionRow(worker_select),
                discord.ui.ActionRow(action_select),
            ])
            components.append(discord.ui.ActionRow(refresh, connect))
        else:
            components.append(discord.ui.ActionRow(refresh, connect))
        if not _ssh_transport_enabled() and not _snapshot_has_online_worker(snapshot):
            components.append(discord.ui.ActionRow(wake))
        container = discord.ui.Container(*components, accent_color=snapshot.accent)
        self.add_item(container)

    def _selected_worker_lines(self, snapshot: WorkerSnapshot) -> list[str]:
        if snapshot.registry_error:
            return [
                "## Worker",
                f"Registry indisponível: `{_shorten(_redact(snapshot.registry_error), limit=120)}`",
            ]

        workers = self._registry_workers()
        worker = self._selected_worker()
        lines = ["## Worker"]
        if self._selected_is_auto():
            online_workers = self._online_registry_workers()
            best = online_workers[0] if online_workers else {}
            best_name = _shorten(best.get("name") or best.get("worker_id") or "worker", limit=36) if isinstance(best, dict) else "worker"
            lines.append("⚙️ **Melhor celular disponível** · `failover`")
            lines.append(f"-# {len(online_workers)} online · melhor agora: {best_name} · jobs sem alvo podem migrar se um worker cair")
            roles_union: list[str] = []
            for item in online_workers:
                for role in item.get("roles") or []:
                    role_s = str(role)
                    if role_s and role_s not in roles_union:
                        roles_union.append(role_s)
            if roles_union:
                lines.append(f"-# {len(roles_union)} função(ões) técnicas disponíveis nos celulares online")
        elif worker:
            members = self._physical_group_for_worker_id(str(worker.get("worker_id") or "")) or [worker]
            parent = self._group_parent(members)
            online = any(bool(item.get("online")) for item in members)
            icon = "🟢" if online else "🔴"
            name = _shorten(self._group_display_name(members), limit=36)
            lines[0] = f"## {icon} {name}"

            seen_values = [float(item.get("last_seen_age_seconds") or 10**9) for item in members if item.get("last_seen_age_seconds") is not None]
            seen = _format_age(min(seen_values)) if seen_values else "n/a"
            lines.append(f"**Status:** {('online' if online else 'offline')} · visto {seen}")

            if _ssh_transport_enabled(worker):
                lines.append(_connection_summary(worker))
                lines.append(_ssh_engine_summary(worker))
                if not _connection_observation(worker)["reverse_ok"]:
                    lines.append("-# A recuperação é automática enquanto Termux executa. Se o app foi encerrado, abra-o no telefone.")

            if parent is not None:
                parent_version = _agent_version_label(parent.get("version"))
                parent_state = "Online" if parent.get("online") else "Offline"
                lines.append(f"**Termux `{parent_version}`** · {parent_state}")

            lines.append(f"**Aparelho:** {_physical_telemetry_text(members)}")
            if len(members) <= 1:
                queue_text = _queue_status_text(worker)
                if queue_text:
                    lines.append(f"**Fila:** {queue_text}")
        elif self._selected_is_legacy():
            version = _shorten((snapshot.status or {}).get("version") or "sem versão", limit=24)
            lines[0] = f"## 🟢 {_shorten(snapshot.name or 'phone-worker direto', limit=36)}"
            status = snapshot.status if isinstance(snapshot.status, dict) else {}
            lines.append("**Status:** online direto")
            lines.append(f"**Runtime:** `{version}` · {_script_health_label({'status': status})}")
            if _ssh_transport_enabled():
                direct = _configured_ssh_worker(snapshot)
                lines.append(_connection_summary(direct))
                lines.append(_ssh_engine_summary(direct))
            lines.append("-# Diagnóstico completo em **Detalhes do celular**.")
        elif workers:
            lines.append("Selecione um worker.")
        elif snapshot.configured:
            legacy_state = "🟢 direto online" if snapshot.online else "🔴 direto offline"
            lines.append(f"{legacy_state}. Nenhum worker pareado ainda.")
            if _ssh_transport_enabled():
                lines.append(_connection_summary(_configured_ssh_worker(snapshot)))
                if not snapshot.online:
                    lines.append("Abra o Termux no telefone para retomar a recuperação automática.")
        else:
            lines.append("Nenhum worker configurado ou pareado.")

        supported = self._selected_supported_tasks()
        if self._selected_is_legacy() and supported is not None and "service_status" not in supported:
            lines.append("-# Ações avançadas ocultas: phone-worker legado/desatualizado.")
        elif supported == set():
            lines.append("-# Nenhuma ação compatível declarada por este worker.")

        if snapshot.action_note:
            note = _shorten(_redact(snapshot.action_note), limit=80)
            label = "Última falha de wake" if _snapshot_has_online_worker(snapshot) and "worker ainda offline" in note.lower() else "Última ação"
            lines.append(f"-# {label}: {note}")
        # Saídas completas de watchdog/sync ficam fora do painel principal para manter o card compacto.
        return lines

    async def _select_worker(self, interaction: discord.Interaction):
        values = list(getattr(getattr(interaction, "data", None), "get", lambda _k, _d=None: _d)("values", []) or [])
        if not values:
            with contextlib.suppress(Exception):
                values = list(getattr(interaction, "values", []) or [])
        if values:
            self.selected_worker_id = str(values[0] or "")
        # Selecionar worker é navegação visual, não uma ação/job real.
        self._ensure_selected_worker()
        self._rebuild_layout()
        await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

    async def _select_action_category(self, interaction: discord.Interaction):
        values = list(getattr(getattr(interaction, "data", None), "get", lambda _k, _d=None: _d)("values", []) or [])
        if not values:
            with contextlib.suppress(Exception):
                values = list(getattr(interaction, "values", []) or [])
        category = str((values or [""])[0] or "")
        if category not in {str(item.get("value")) for item in WORKER_ACTION_CATEGORIES}:
            category = "quick"
        self.selected_action_category = category
        # Abrir categoria é só navegação; não altera a última ação útil do painel.
        self._rebuild_layout()
        await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

    async def _select_action(self, interaction: discord.Interaction):
        values = list(getattr(getattr(interaction, "data", None), "get", lambda _k, _d=None: _d)("values", []) or [])
        if not values:
            with contextlib.suppress(Exception):
                values = list(getattr(interaction, "values", []) or [])
        action = str((values or [""])[0] or "")
        if action == "_unsupported":
            await interaction.response.send_message("Esse worker está desatualizado ou não declarou suporte para ações seguras.", ephemeral=True)
            return
        if action == "_create_pairing":
            await self._create_pairing(interaction)
            return
        if action == "_pairing_modal":
            await self._open_pairing_modal(interaction)
            return
        if action == "_cleanup_jobs":
            await self._cleanup_jobs(interaction)
            return
        if action == "_onboarding_guide":
            await self._show_onboarding_guide(interaction)
            return
        if action == "_failover_test":
            await self._run_failover_test(interaction)
            return
        if action == "_worker_details":
            await self._show_worker_details(interaction)
            return
        if action == "_connection_details":
            await self._show_connection_details(interaction)
            return
        if action == "_show_last_result":
            await self._show_last_result(interaction)
            return
        if action == "_rename_worker":
            await self._open_rename_modal(interaction)
            return
        if action == "_edit_roles":
            await self._open_roles_modal(interaction)
            return
        if action == "_pause_worker":
            await self._set_selected_worker_enabled(interaction, enabled=False)
            return
        if action == "_resume_worker":
            await self._set_selected_worker_enabled(interaction, enabled=True)
            return
        if action == "_delete_worker":
            await self._delete_selected_worker(interaction)
            return
        specs = {str(spec.get("value")): spec for spec in self._action_specs_for_selected()}
        spec = specs.get(action)
        if spec is None:
            await interaction.response.send_message("Ação indisponível para esse worker.", ephemeral=True)
            return
        await self._queue_named_job(
            interaction,
            job_type=str(spec.get("job_type") or action),
            payload=dict(spec.get("payload") or {}),
            summary=str(spec.get("summary") or spec.get("label") or action),
        )

    async def _edit_panel_after_response(self, interaction: discord.Interaction) -> None:
        await safe_edit_original_or_message(
            interaction,
            message=self.message,
            view=self,
            allowed_mentions=discord.AllowedMentions.none(),
            log=logger,
            label="workers.panel_edit",
        )

    async def _send_ephemeral(self, interaction: discord.Interaction, message: str) -> None:
        with contextlib.suppress(Exception):
            await interaction.followup.send(message[:1900], ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    async def _open_flow_message(self, interaction: discord.Interaction, message: str):
        try:
            return await interaction.followup.send(
                message[:1900],
                ephemeral=True,
                wait=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception:
            return None

    async def _edit_flow_message(self, flow_message: Any, message: str) -> None:
        if flow_message is None:
            return
        with contextlib.suppress(Exception):
            await flow_message.edit(content=message[:1900], allowed_mentions=discord.AllowedMentions.none())

    async def _refresh_panel(self, interaction: discord.Interaction):
        # Botão de refresh precisa reconhecer a interação imediatamente. Se a VPS
        # estiver engasgada e Discord já tiver invalidado o token, ainda tentamos
        # atualizar a mensagem salva sem transformar isso em traceback na view.
        acked = await safe_defer_interaction(
            interaction,
            thinking=False,
            log=logger,
            label="workers.refresh",
        )
        previous_note = self.snapshot.action_note
        self.snapshot = await self.cog._collect_workers_snapshot(action_note=previous_note)
        self._ensure_selected_worker()
        self._rebuild_layout()
        if acked:
            await safe_edit_original_or_message(
                interaction,
                message=self.message,
                view=self,
                allowed_mentions=discord.AllowedMentions.none(),
                log=logger,
                label="workers.refresh",
            )
        elif self.message is not None:
            with contextlib.suppress(Exception):
                await self.message.edit(view=self, allowed_mentions=discord.AllowedMentions.none())

    async def _wake_worker(self, interaction: discord.Interaction):
        if _ssh_transport_enabled():
            await interaction.response.send_message(
                "O SSH é recuperado pelo watchdog do telefone. Se o Termux foi encerrado, abra-o no celular; "
                "a VPS voltará a confirmar a conexão automaticamente.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        # Responde imediatamente para o Discord não mostrar "Esta interação falhou".
        await safe_defer_interaction(interaction, thinking=False, log=logger, label="workers.wake")
        flow = await self._open_flow_message(
            interaction,
            "## 📡 Acordando phone-worker\n"
            "Status: tentativa manual enviada ao watchdog da VPS.\n"
            "-# O painel só marca sucesso se o worker voltar a responder heartbeat/health.",
        )
        snapshot = await self.cog._wake_phone_worker(force=True, reason="manual")
        self.snapshot = snapshot
        self._ensure_selected_worker()
        self._rebuild_layout()
        await self._edit_panel_after_response(interaction)
        await self._edit_flow_message(
            flow,
            "## 📡 Acordar phone-worker\n"
            f"Resultado: {_shorten(snapshot.action_note or snapshot.error or 'verifique o painel', limit=260)}\n"
            "-# Saída técnica fica fora do painel principal para não vazar detalhes nem poluir a mensagem.",
        )

    async def _sync_worker(self, interaction: discord.Interaction):
        await safe_defer_interaction(interaction, thinking=False, log=logger, label="workers.sync")
        snapshot = await self.cog._sync_phone_worker()
        self.snapshot = snapshot
        self._ensure_selected_worker()
        self._rebuild_layout()
        await self._edit_panel_after_response(interaction)
        await self._send_ephemeral(interaction, f"🔁 Sync phone-worker: {_shorten(snapshot.action_note or snapshot.error or 'verifique o painel', limit=120)}")

    async def _open_pairing_modal(self, interaction: discord.Interaction):
        view = self

        class PairWorkerModal(discord.ui.Modal, title="Adicionar celular"):
            worker_name = discord.ui.TextInput(
                label="Nome do celular",
                placeholder="Ex.: Xiaomi principal",
                default="Core Worker 2",
                min_length=2,
                max_length=48,
                required=True,
            )
            profile = discord.ui.TextInput(
                label="Perfil",
                placeholder="leve, midia, completo ou turbo",
                default="midia",
                min_length=3,
                max_length=16,
                required=True,
            )

            async def on_submit(self, modal_interaction: discord.Interaction) -> None:
                await view._create_pairing(
                    modal_interaction,
                    worker_name=str(self.worker_name.value or "Core Worker 2"),
                    profile=str(self.profile.value or "midia"),
                )

        await interaction.response.send_modal(PairWorkerModal())

    async def _create_pairing(self, interaction: discord.Interaction, *, worker_name: str = "Core Worker 2", profile: str = "midia"):
        await safe_defer_interaction(interaction, thinking=False, log=logger, label="workers.pairing")
        try:
            pairing = await self.cog._create_core_worker_pairing(interaction.user)
            code = str(pairing.get("code") or "")
            expires = _format_seconds(max(0, float(pairing.get("expires_at") or 0) - time.time()))
            base_url = _public_base_url()
            default_name = _shorten(worker_name or "Core Worker 2", limit=48)
            default_profile = _normalize_worker_profile(profile)
            profile_roles = ", ".join(_role_label(role) for role in WORKER_ROLE_PROFILES.get(default_profile, ()))
            msg = (
                "## 🔐 Recovery manual de pareamento\n"
                f"**Código:** `{code}` · expira em `{expires}`\n"
                f"**Nome:** `{default_name}` · **perfil:** `{default_profile}`\n\n"
                "Use este código somente para adicionar ou reparar o pareamento de um celular. "
                "Um worker já pareado mantém seu ID e seus ajustes durante a migração SSH.\n\n"
                "**No Termux, com a conexão à VPS preparada:**\n"
                + _termux_command_block("bash ~/phone-worker/pair-phone-worker.sh " + " ".join(
                    shlex.quote(value) for value in (code, base_url, default_name, default_profile)))
                + "\n"
                f"Funções desse perfil: `{_shorten(profile_roles, limit=220)}`\n"
                "-# O código é temporário. Os tokens permanentes ficam no telefone."
            )
            self.snapshot = await self.cog._collect_workers_snapshot(action_note=f"código de pareamento gerado: {code}")
            self._ensure_selected_worker()
            self._rebuild_layout()
            await self._edit_panel_after_response(interaction)
            await interaction.followup.send(msg[:1900], ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        except Exception as exc:
            self.snapshot = await self.cog._collect_workers_snapshot(action_note=f"falha ao gerar pareamento: {_compact_failure(exc)}")
            self._ensure_selected_worker()
            self._rebuild_layout()
            await self._edit_panel_after_response(interaction)
            await interaction.followup.send("Não consegui gerar o pareamento agora.", ephemeral=True)

    async def _show_onboarding_guide(self, interaction: discord.Interaction):
        worker = self._selected_worker()
        msg = _ssh_onboarding_text(str((worker or {}).get("worker_id") or ""))
        await interaction.response.send_message(msg[:1900], ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    async def _run_failover_test(self, interaction: discord.Interaction):
        await safe_defer_interaction(interaction, thinking=False, log=logger, label="workers.failover")
        online_workers = self._online_registry_workers()
        if len(online_workers) < 2:
            self.snapshot = await self.cog._collect_workers_snapshot(action_note="teste failover precisa de 2 workers online")
            self._ensure_selected_worker()
            self._rebuild_layout()
            await self._edit_panel_after_response(interaction)
            await interaction.followup.send("O teste de failover real precisa de pelo menos 2 workers online. Com 1 worker, use `Testar worker`.", ephemeral=True)
            return
        try:
            result = await self.cog._queue_core_worker_job(
                interaction.user,
                job_type="ping",
                payload={"source": "workers_panel_failover_test"},
                summary="teste failover multi-worker",
                target_worker_id="",
            )
            job = result.get("job") if isinstance(result, dict) else {}
            job_id = str((job or {}).get("job_id") or "")
            self.snapshot = await self.cog._collect_workers_snapshot(action_note="⏳ teste failover enviado; aguardando melhor worker")
            self._ensure_selected_worker()
            self._rebuild_layout()
            await self._edit_panel_after_response(interaction)
            final_job = await self.cog._wait_core_worker_job(job_id, timeout=_env_float("WORKERS_PANEL_ACTION_WAIT_SECONDS", 12.0)) if job_id else None
            worker_id = str((final_job or {}).get("worker_id") or "")
            worker_name = self._worker_name_by_id(worker_id) if worker_id else "worker desconhecido"
            if isinstance(final_job, dict) and str(final_job.get("status") or "").lower() == "succeeded":
                note = f"✅ failover ok: `{_shorten(worker_name, limit=32)}` executou"
            else:
                note = _job_result_note("failover", final_job)
            self.snapshot = await self.cog._collect_workers_snapshot(action_note=note)
        except Exception as exc:
            self.snapshot = await self.cog._collect_workers_snapshot(action_note=f"falha no teste failover: {_compact_failure(exc)}")
        self._ensure_selected_worker()
        self._rebuild_layout()
        await self._edit_panel_after_response(interaction)

    def _worker_name_by_id(self, worker_id: str) -> str:
        for worker in self._registry_workers():
            if str(worker.get("worker_id") or "") == str(worker_id or ""):
                return str(worker.get("name") or worker_id)
        return str(worker_id or "")


    async def _queue_named_job(
        self,
        interaction: discord.Interaction,
        *,
        job_type: str,
        payload: dict[str, Any] | None = None,
        summary: str = "",
    ):
        await safe_defer_interaction(interaction, thinking=False, log=logger, label="workers.queue_job")
        target_worker_id = self._job_target_worker_id()
        task = _task_name(job_type)
        readable = summary or task
        target_label = _shorten(target_worker_id or "melhor worker compatível", limit=40)
        flow = await self._open_flow_message(
            interaction,
            f"## ⏳ {_shorten(readable, limit=80)}\n"
            f"Status: preparando payload\n"
            f"Worker: `{target_label}`\n"
            "-# Esta mensagem será editada durante o fluxo. O painel também será atualizado.",
        )
        final_note = ""
        try:
            if task == "worker_update":
                payload = await self.cog._build_worker_update_payload(scripts_only=bool((payload or {}).get("scripts_only")))

            await self._edit_flow_message(
                flow,
                f"## 📨 {_shorten(readable, limit=80)}\n"
                f"Status: enviando job `{task}`\n"
                f"Worker: `{target_label}`",
            )

            if self._selected_is_legacy():
                result = await self.cog._run_legacy_worker_action(job_type=job_type, payload=payload or {})
                result_ok = bool((result or {}).get("ok", True))
                note = _shorten((result or {}).get("summary") or ("ação direta concluída" if result_ok else "ação direta falhou"), limit=160)
                icon = "✅" if result_ok else "❌"
                final_note = f"{icon} `{task}` direto {'concluído' if result_ok else 'falhou'}: {note}"
                self.snapshot = await self.cog._collect_workers_snapshot(action_note=final_note)
                pseudo_job = {
                    "type": task,
                    "status": "succeeded" if result_ok else "failed",
                    "worker_id": str((result or {}).get("worker_id") or "phone-worker-direto"),
                    "summary": note,
                    "result": result or {},
                    "error": "" if result_ok else note,
                    "finished_at": time.time(),
                }
                await self._edit_flow_message(flow, _job_detail_text(pseudo_job) + "\n\n-# Resultado direto salvo no estado do phone-worker.")
            else:
                result = await self.cog._queue_core_worker_job(
                    interaction.user,
                    job_type=job_type,
                    payload=payload or {},
                    summary=summary or job_type,
                    target_worker_id=target_worker_id,
                )
                job = result.get("job") if isinstance(result, dict) else {}
                job_id = str((job or {}).get("job_id") or "")
                self.snapshot = await self.cog._collect_workers_snapshot(action_note=f"⏳ `{task}` enviado para {target_label}; aguardando resultado")
                self._ensure_selected_worker()
                self._rebuild_layout()
                await self._edit_panel_after_response(interaction)
                await self._edit_flow_message(
                    flow,
                    f"## ⚙️ {_shorten(readable, limit=80)}\n"
                    f"Status: job criado e aguardando execução\n"
                    f"Job: `{job_id or 'sem id'}`\n"
                    f"Worker: `{target_label}`",
                )
                final_job = await self.cog._wait_core_worker_job(job_id, timeout=_env_float("WORKERS_PANEL_ACTION_WAIT_SECONDS", 12.0)) if job_id else None
                final_note = _job_result_note(job_type, final_job)
                self.snapshot = await self.cog._collect_workers_snapshot(action_note=final_note)
                detail = _job_detail_text(final_job) if isinstance(final_job, dict) else final_note
                await self._edit_flow_message(
                    flow,
                    f"{detail}\n\n-# Resultado salvo em Ver último resultado."
                )
        except Exception as exc:
            final_note = f"❌ falha em `{task}`: {_compact_failure(exc)}"
            self.snapshot = await self.cog._collect_workers_snapshot(action_note=final_note)
            await self._edit_flow_message(
                flow,
                f"## ❌ {_shorten(readable, limit=80)}\n"
                f"Status: falhou\nMotivo: `{_shorten(_compact_failure(exc), limit=260)}`",
            )
        self._ensure_selected_worker()
        self._rebuild_layout()
        await self._edit_panel_after_response(interaction)


    async def _show_worker_details(self, interaction: discord.Interaction):
        worker = self._selected_worker()
        if not worker:
            await interaction.response.send_message("Selecione um celular registrado para ver detalhes.", ephemeral=True)
            return
        await interaction.response.send_message(_worker_detail_text(worker), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    async def _show_connection_details(self, interaction: discord.Interaction):
        worker = self._selected_worker() or _configured_ssh_worker(self.snapshot)
        await interaction.response.send_message(
            _connection_detail_text(worker), ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _show_last_result(self, interaction: discord.Interaction):
        try:
            if self._selected_is_legacy():
                job = await self.cog._latest_legacy_worker_result()
            else:
                worker_id = self._job_target_worker_id()
                # Modo automático/multi-worker: sem alvo fixo, mostrar o job mais recente
                # do registry. Isso evita exigir um worker específico quando a VPS escolhe
                # um celular compatível.
                job = await self.cog._latest_core_worker_job(worker_id)
            view = LastJobResultView(owner_id=self.owner_id, job=job)
            await interaction.response.send_message(view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        except Exception as exc:
            await interaction.response.send_message(f"Não consegui buscar o resultado: {_compact_failure(exc)}", ephemeral=True)

    async def _open_rename_modal(self, interaction: discord.Interaction):
        worker = self._selected_worker()
        if not worker:
            await interaction.response.send_message("Selecione um worker registrado para renomear.", ephemeral=True)
            return
        view = self
        current_name = _shorten(worker.get("name") or worker.get("worker_id") or "Core Worker", limit=64)
        worker_id = str(worker.get("worker_id") or "")

        class RenameWorkerModal(discord.ui.Modal, title="Renomear Core Worker"):
            new_name = discord.ui.TextInput(
                label="Novo nome",
                placeholder="Ex.: Redmi Worker",
                default=current_name[:100],
                min_length=2,
                max_length=64,
                required=True,
            )

            async def on_submit(self, modal_interaction: discord.Interaction) -> None:
                await safe_defer_interaction(modal_interaction, thinking=False, log=logger, label="workers.rename_modal")
                try:
                    await view.cog._rename_core_worker(worker_id, str(self.new_name.value or ""))
                    view.snapshot = await view.cog._collect_workers_snapshot(action_note=f"worker renomeado para {_shorten(self.new_name.value, limit=40)}")
                except Exception as exc:
                    view.snapshot = await view.cog._collect_workers_snapshot(action_note=f"falha ao renomear: {_compact_failure(exc)}")
                view._ensure_selected_worker()
                view._rebuild_layout()
                if view.message is not None:
                    await view.message.edit(view=view, allowed_mentions=discord.AllowedMentions.none())
                with contextlib.suppress(Exception):
                    await modal_interaction.followup.send("Nome do worker atualizado.", ephemeral=True)

        await interaction.response.send_modal(RenameWorkerModal())

    async def _open_roles_modal(self, interaction: discord.Interaction):
        worker = self._selected_worker()
        if not worker:
            await interaction.response.send_message("Selecione um celular registrado para editar funções.", ephemeral=True)
            return
        await interaction.response.send_message(
            view=WorkerRolesEditorView(self, worker=worker),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _set_selected_worker_enabled(self, interaction: discord.Interaction, *, enabled: bool):
        worker = self._selected_worker()
        if not worker:
            await interaction.response.send_message("Selecione um worker registrado.", ephemeral=True)
            return
        await safe_defer_interaction(interaction, thinking=False, log=logger, label="workers.set_enabled")
        worker_id = str(worker.get("worker_id") or "")
        try:
            await self.cog._set_core_worker_enabled(worker_id, enabled=enabled)
            note = "worker ativado" if enabled else "worker pausado"
            self.snapshot = await self.cog._collect_workers_snapshot(action_note=note)
        except Exception as exc:
            self.snapshot = await self.cog._collect_workers_snapshot(action_note=f"falha alterando worker: {_compact_failure(exc)}")
        self._ensure_selected_worker()
        self._rebuild_layout()
        await self._edit_panel_after_response(interaction)
        await self._send_ephemeral(interaction, self.snapshot.action_note or "Estado do worker atualizado.")

    async def _delete_selected_worker(self, interaction: discord.Interaction):
        worker = self._selected_worker()
        if not worker:
            await interaction.response.send_message("Selecione um worker offline para remover.", ephemeral=True)
            return
        await safe_defer_interaction(interaction, thinking=False, log=logger, label="workers.delete")
        worker_id = str(worker.get("worker_id") or "")
        try:
            await self.cog._delete_core_worker(worker_id)
            self.selected_worker_id = ""
            self.snapshot = await self.cog._collect_workers_snapshot(action_note="worker offline removido")
        except Exception as exc:
            self.snapshot = await self.cog._collect_workers_snapshot(action_note=f"falha removendo worker: {_compact_failure(exc)}")
        self._ensure_selected_worker()
        self._rebuild_layout()
        await self._edit_panel_after_response(interaction)
        await self._send_ephemeral(interaction, self.snapshot.action_note or "Worker removido/atualizado.")

    async def _cleanup_jobs(self, interaction: discord.Interaction):
        await safe_defer_interaction(interaction, thinking=False, log=logger, label="workers.cleanup")
        try:
            result = await self.cog._cleanup_core_worker_jobs()
            self.snapshot = await self.cog._collect_workers_snapshot(action_note=f"limpeza de jobs: {result}")
        except Exception as exc:
            self.snapshot = await self.cog._collect_workers_snapshot(action_note=f"falha limpando jobs: {_compact_failure(exc)}")
        self._ensure_selected_worker()
        self._rebuild_layout()
        await self._edit_panel_after_response(interaction)
        await self._send_ephemeral(interaction, self.snapshot.action_note or "Jobs limpos/atualizados.")


class WorkersCommandMixin:
    """Comando prefixado `workers`/`worker`/`w` da cog Utility.

    Painel único em Components V2 para o Core Worker. O comando é privado do
    dono do bot e limitado à guild configurada; não é mais slash command.
    """

    async def _can_use_workers_author(self, user: discord.abc.User) -> bool:
        with contextlib.suppress(Exception):
            return bool(await self.bot.is_owner(user))
        return False

    def _worker_base_config(self) -> tuple[bool, bool, str, str, str, str]:
        host = str(os.getenv("PHONE_WORKER_HOST") or "").strip()
        implicit_enabled = bool(_ssh_transport_enabled() and host and str(os.getenv("PHONE_WORKER_TOKEN") or "").strip())
        enabled = _env_bool("PHONE_WORKER_ENABLED", implicit_enabled)
        port = str(os.getenv("PHONE_WORKER_PORT") or "8766").strip() or "8766"
        scheme = str(os.getenv("PHONE_WORKER_SCHEME") or "http").strip() or "http"
        name = str(os.getenv("PHONE_WORKER_NAME") or os.getenv("CORE_WORKER_NAME") or "Core Phone Worker").strip() or "Core Phone Worker"
        configured = bool(host)
        return enabled, configured, host, port, scheme, name

    def _request_worker_status_sync(self, *, timeout: float, full: bool = False) -> dict[str, Any]:
        enabled, configured, host, port, scheme, _name = self._worker_base_config()
        if not enabled:
            raise RuntimeError("PHONE_WORKER_ENABLED=false")
        if not configured:
            raise RuntimeError("PHONE_WORKER_HOST não configurado")
        ssh = _ssh_transport_enabled()
        expected_id = str(os.getenv("PHONE_WORKER_ID") or os.getenv("CORE_WORKER_ID") or "").strip()
        if ssh and (host not in {"127.0.0.1", "localhost"} or scheme != "http"):
            raise RuntimeError("o transporte SSH exige o endpoint HTTP privado configurado na VPS")
        if ssh and not expected_id:
            raise RuntimeError("PHONE_WORKER_ID não configurado para validar a identidade SSH")
        token = str(os.getenv("PHONE_WORKER_TOKEN") or "").strip()
        cache_key = (host, port, scheme, expected_id, hashlib.sha256(token.encode()).hexdigest())
        cached = getattr(self, "_ssh_panel_status_cache", None)
        if ssh and not full and isinstance(cached, tuple) and len(cached) == 3:
            if cached[0] == cache_key and 0.0 <= time.monotonic() - cached[1] < 5.0:
                return copy.deepcopy(cached[2])
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        path = "/tts-agent/health" if ssh and not full else "/status"
        req = urllib.request.Request(f"{scheme}://{host}:{port}{path}", headers=headers, method="GET")
        try:
            with _open_worker_http_request(req, timeout=max(0.5, timeout)) as resp:
                raw = resp.read(2 * 1024 * 1024 + 1)
                if len(raw) > 2 * 1024 * 1024:
                    raise RuntimeError("status do worker excedeu o limite de 2 MiB")
        except urllib.error.HTTPError as exc:
            body = exc.read(4096).decode("utf-8", errors="replace")[:240]
            exc.close()
            raise RuntimeError(f"HTTP {exc.code}: {_redact(body)}") from exc
        parsed = json.loads(raw.decode("utf-8", errors="replace"))
        if not isinstance(parsed, dict):
            raise RuntimeError("resposta não é JSON object")
        if ssh:
            if str(parsed.get("worker_id") or "") != expected_id:
                raise RuntimeError("identidade do worker SSH diverge do celular configurado")
            if str(parsed.get("runtime_kind") or "").lower() != "termux":
                raise RuntimeError("o endpoint SSH não confirmou o runtime Termux")
            parsed["_panel_http_verified_at"] = time.time()
            parsed["_panel_http_verified_worker_id"] = expected_id
            if not full:
                self._ssh_panel_status_cache = (cache_key, time.monotonic(), copy.deepcopy(parsed))
        return parsed

    def _request_worker_task_sync(self, task: str, payload: dict[str, Any] | None = None, *, timeout: float) -> dict[str, Any]:
        enabled, configured, host, port, scheme, _name = self._worker_base_config()
        if not enabled:
            raise RuntimeError("PHONE_WORKER_ENABLED=false")
        if not configured:
            raise RuntimeError("PHONE_WORKER_HOST não configurado")
        token = str(os.getenv("PHONE_WORKER_TOKEN") or "").strip()
        body = dict(payload or {})
        body["task"] = str(task or "").strip()
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(f"{scheme}://{host}:{port}/task", data=data, headers=headers, method="POST")
        try:
            with _open_worker_http_request(req, timeout=max(0.8, timeout)) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            body_text = exc.read().decode("utf-8", errors="replace")[:1024]
            try:
                parsed_error = json.loads(body_text or "{}")
            except Exception:
                parsed_error = {}
            error_text = str((parsed_error or {}).get("error") or body_text or "erro HTTP").strip()
            if "task não suportada" in error_text.lower() or "task nao suportada" in error_text.lower():
                raise RuntimeError(f"HTTP {exc.code}: worker legado/desatualizado não suporta `{task}`") from exc
            raise RuntimeError(f"HTTP {exc.code}: {_shorten(_redact(error_text), limit=120)}") from exc
        parsed = json.loads(raw.decode("utf-8", errors="replace"))
        if not isinstance(parsed, dict):
            raise RuntimeError("resposta não é JSON object")
        if parsed.get("ok") is False:
            parsed.setdefault("summary", _shorten(_redact(parsed.get("error") or "worker retornou erro"), limit=160))
        return parsed

    def _build_worker_update_payload_sync(self, *, scripts_only: bool = False) -> dict[str, Any]:
        automation = _load_worker_update_automation()
        payload = automation._build_worker_update_payload(scripts_only=scripts_only)
        payload.update(auto=False, source="workers-panel")
        if scripts_only:
            return payload
        return automation._build_worker_update_artifact_payload(payload)

    async def _build_worker_update_payload(self, *, scripts_only: bool = False) -> dict[str, Any]:
        return await asyncio.to_thread(self._build_worker_update_payload_sync, scripts_only=scripts_only)

    async def _run_legacy_worker_action(self, *, job_type: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        kind = str(job_type or "").strip().lower().replace("-", "_")
        if kind in {"ping", "status", "diagnostic_basic", "worker_self_check"}:
            timeout = max(1.0, _env_float("WORKERS_PANEL_STATUS_TIMEOUT_SECONDS", 3.0))
            full = kind in {"status", "diagnostic_basic", "worker_self_check"}
            if full and _ssh_transport_enabled():
                timeout = max(timeout, _env_float("WORKERS_PANEL_FULL_STATUS_TIMEOUT_SECONDS", 6.0))
            result = await asyncio.to_thread(self._request_worker_status_sync, timeout=timeout, full=full)
            result.setdefault("summary", "status direto coletado")
            return result
        timeout = max(3.0, _env_float("WORKERS_PANEL_DIRECT_TASK_TIMEOUT_SECONDS", 18.0))
        direct_tasks = {
            "ssh_connection_diagnostic",
            "network_probe",
            "tailscale_status",
            "worker_logs",
            "worker_update",
            "boot_status",
            "boot_repair",
            "service_status",
            "service_start",
            "service_stop",
            "service_restart",
            "ffmpeg_check",
            "ffprobe_check",
        }
        if kind not in direct_tasks:
            raise RuntimeError("ação direta não suportada pelo phone-worker legado")
        return await asyncio.to_thread(self._request_worker_task_sync, kind, payload or {}, timeout=timeout)

    async def _collect_registry_snapshot(self) -> tuple[dict[str, Any], str]:
        try:
            registry = get_core_workers_registry()
            lock_timeout = max(0.05, _env_float("WORKERS_REGISTRY_SNAPSHOT_LOCK_TIMEOUT_SECONDS", 0.35))
            total_timeout = max(0.2, _env_float("WORKERS_REGISTRY_SNAPSHOT_TOTAL_TIMEOUT_SECONDS", 1.2))
            snapshot = await asyncio.wait_for(
                asyncio.to_thread(registry.snapshot, lock_timeout_seconds=lock_timeout),
                timeout=total_timeout,
            )
            error = str(snapshot.get("error") or "") if isinstance(snapshot, dict) else ""
            return snapshot if isinstance(snapshot, dict) else {}, error
        except asyncio.TimeoutError:
            return {}, "registry_snapshot_timeout"
        except Exception as exc:
            return {}, f"{type(exc).__name__}: {exc}"

    async def _collect_workers_snapshot(self, *, action_note: str = "", watch_output: str = "") -> WorkerSnapshot:
        enabled, configured, host, port, scheme, name = self._worker_base_config()
        timeout = max(0.8, _env_float("WORKERS_PANEL_STATUS_TIMEOUT_SECONDS", _env_float("PHONE_WORKER_QUICK_STATUS_TIMEOUT_SECONDS", 1.6)))
        status: dict[str, Any] = {}
        error = ""
        online = False
        if enabled and configured:
            try:
                status = await asyncio.to_thread(self._request_worker_status_sync, timeout=timeout)
                online = bool(status.get("_panel_http_verified_worker_id")) if _ssh_transport_enabled() else bool(status.get("ok", True))
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
        registry_snapshot, registry_error = await self._collect_registry_snapshot()
        if _ssh_transport_enabled() and status.get("_panel_http_verified_worker_id"):
            # Keep inventory from the heartbeat; a lightweight HTTP check only
            # refreshes the sections it actually observed and its own proof.
            registry_snapshot = copy.deepcopy(registry_snapshot)
            for worker in registry_snapshot.get("workers") or []:
                if not isinstance(worker, dict) or str(worker.get("worker_id") or "") != status["_panel_http_verified_worker_id"]:
                    continue
                cached_status = worker.get("status") if isinstance(worker.get("status"), dict) else {}
                worker["status"] = {**cached_status, **{k: status[k] for k in ("tts_agent", "connection", "runtime_kind", "pid") if k in status}}
                worker["_panel_http_verified_at"] = status["_panel_http_verified_at"]
                worker["_panel_http_verified_worker_id"] = status["_panel_http_verified_worker_id"]
        roles = _parse_roles(os.getenv("PHONE_WORKER_ROLES") or os.getenv("CORE_WORKER_ROLES"), status=status)
        return WorkerSnapshot(
            enabled=enabled,
            configured=configured,
            online=online,
            host=host,
            port=port,
            scheme=scheme,
            name=name,
            roles=roles,
            status=status,
            error=error,
            action_note=action_note,
            watch_output=watch_output,
            registry_snapshot=registry_snapshot,
            registry_error=registry_error,
        )

    async def _create_core_worker_pairing(self, owner: discord.abc.User) -> dict[str, Any]:
        registry = get_core_workers_registry()
        return await asyncio.to_thread(
            registry.create_pairing,
            created_by_id=int(getattr(owner, "id", 0) or 0),
            created_by_name=str(getattr(owner, "display_name", None) or getattr(owner, "name", "") or ""),
        )

    async def _queue_core_worker_job(
        self,
        owner: discord.abc.User,
        *,
        job_type: str,
        payload: dict[str, Any] | None = None,
        summary: str = "",
        target_worker_id: str = "",
    ) -> dict[str, Any]:
        registry = get_core_workers_registry()
        task = _task_name(job_type)
        long_job = task in {"media_probe", "audio_convert", "log_summary"}
        return await asyncio.to_thread(
            registry.create_job,
            job_type=job_type,
            payload=payload or {},
            created_by_id=int(getattr(owner, "id", 0) or 0),
            created_by_name=str(getattr(owner, "display_name", None) or getattr(owner, "name", "") or ""),
            target_worker_id=target_worker_id,
            ttl_seconds=1200 if long_job else 900,
            lease_seconds=240 if long_job else 120,
            max_attempts=2,
            summary=summary or job_type,
        )

    async def _get_core_worker_job(self, job_id: str) -> dict[str, Any] | None:
        if not job_id:
            return None
        registry = get_core_workers_registry()
        try:
            result = await asyncio.to_thread(registry.get_job, job_id)
        except Exception:
            return None
        job = result.get("job") if isinstance(result, dict) else None
        return job if isinstance(job, dict) else None

    async def _wait_core_worker_job(self, job_id: str, *, timeout: float = 7.0) -> dict[str, Any] | None:
        deadline = time.monotonic() + max(0.5, float(timeout or 0))
        last: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            job = await self._get_core_worker_job(job_id)
            if isinstance(job, dict):
                last = job
                if str(job.get("status") or "").lower() in {"succeeded", "failed", "expired"}:
                    return job
            await asyncio.sleep(0.8)
        return last

    async def _latest_core_worker_job(self, worker_id: str) -> dict[str, Any] | None:
        registry = get_core_workers_registry()
        result = await asyncio.to_thread(registry.latest_job_for_worker, worker_id)
        job = result.get("job") if isinstance(result, dict) else None
        return job if isinstance(job, dict) else None

    async def _latest_legacy_worker_result(self) -> dict[str, Any] | None:
        status = await asyncio.to_thread(
            self._request_worker_status_sync,
            timeout=max(1.0, _env_float("WORKERS_PANEL_STATUS_TIMEOUT_SECONDS", 3.0)),
        )
        queue = status.get("core_worker_jobs") if isinstance(status.get("core_worker_jobs"), dict) else {}
        job_id = str(queue.get("last_result_job_id") or "")
        kind = str(queue.get("last_result_type") or "phone_worker_direct")
        raw_status = str(queue.get("last_result_status") or "succeeded").lower()
        summary = str(queue.get("last_result_summary") or status.get("summary") or "resultado direto do phone-worker")
        if not job_id and not summary:
            return None
        return {
            "job_id": job_id or "direct-last-result",
            "type": kind,
            "status": raw_status if raw_status in {"succeeded", "failed"} else "succeeded",
            "worker_id": str(status.get("worker_id") or status.get("id") or "phone-worker-direto"),
            "summary": summary,
            "finished_at": queue.get("last_result_at") or time.time(),
            "result": {
                "ok": raw_status != "failed",
                "summary": summary,
                "sent_ok": bool(queue.get("last_result_sent")),
                "pending_results": queue.get("pending_results"),
                "source": "phone-worker-direct-status",
            },
        }

    async def _rename_core_worker(self, worker_id: str, name: str) -> dict[str, Any]:
        registry = get_core_workers_registry()
        return await asyncio.to_thread(registry.rename_worker, worker_id, name)

    async def _update_core_worker_roles(self, worker_id: str, roles: str, capabilities: str = "", supported_tasks: str = "") -> dict[str, Any]:
        registry = get_core_workers_registry()
        return await asyncio.to_thread(registry.update_worker_roles, worker_id, roles, capabilities or None, supported_tasks or None)

    async def _set_core_worker_enabled(self, worker_id: str, *, enabled: bool) -> dict[str, Any]:
        registry = get_core_workers_registry()
        return await asyncio.to_thread(registry.set_worker_enabled, worker_id, enabled)

    async def _delete_core_worker(self, worker_id: str) -> dict[str, Any]:
        registry = get_core_workers_registry()
        return await asyncio.to_thread(registry.delete_worker, worker_id, only_offline=True)

    async def _cleanup_core_worker_jobs(self) -> dict[str, Any]:
        registry = get_core_workers_registry()
        return await asyncio.to_thread(registry.cleanup_jobs, clear_active=True)

    def _get_core_worker_wake_lock(self) -> asyncio.Lock:
        lock = getattr(self, "_core_worker_wake_lock", None)
        if not isinstance(lock, asyncio.Lock):
            lock = asyncio.Lock()
            setattr(self, "_core_worker_wake_lock", lock)
        return lock

    async def _run_phone_worker_watch_script(self, *, force: bool = False, reason: str = "manual") -> dict[str, Any]:
        if _ssh_transport_enabled():
            return {"ok": False, "ssh_managed": True,
                    "output": "O watchdog local recupera o SSH. Abra o Termux no telefone se o aplicativo foi encerrado."}
        script = _repo_root() / "scripts" / "phone-worker-watch.sh"
        if not script.exists():
            return {"ok": False, "missing": True, "output": "watchdog não encontrado em scripts/phone-worker-watch.sh"}

        timeout = max(5.0, _env_float("WORKERS_PANEL_WAKE_TIMEOUT_SECONDS", 28.0))
        started = time.perf_counter()
        proc: asyncio.subprocess.Process | None = None
        env = dict(os.environ)
        env["PHONE_WORKER_WATCH_REASON"] = str(reason or "manual")[:32]
        if force:
            env["PHONE_WORKER_FORCE_WAKE"] = "1"
            # Botão manual não pode ficar preso no cooldown do timer.
            env["PHONE_WORKER_KICK_COOLDOWN_SECONDS"] = "0"
        try:
            proc = await asyncio.create_subprocess_exec(
                "bash",
                str(script),
                cwd=str(_repo_root()),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            elapsed = time.perf_counter() - started
            output_text = (stdout or b"").decode("utf-8", errors="replace").strip()
            error_text = (stderr or b"").decode("utf-8", errors="replace").strip()
            merged = " | ".join(part for part in [output_text, error_text] if part)
            return {
                "ok": proc.returncode == 0,
                "returncode": proc.returncode,
                "elapsed_seconds": elapsed,
                "output": merged or "sem saída",
                "timeout": False,
            }
        except asyncio.TimeoutError:
            if proc is not None:
                with contextlib.suppress(Exception):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await proc.communicate()
            return {"ok": False, "timeout": True, "elapsed_seconds": time.perf_counter() - started, "output": f"watchdog excedeu {timeout:.0f}s"}
        except Exception as exc:
            return {"ok": False, "elapsed_seconds": time.perf_counter() - started, "output": f"watchdog falhou: {_compact_failure(exc)}"}

    async def _wake_phone_worker(self, *, force: bool = False, reason: str = "manual") -> WorkerSnapshot:
        if _ssh_transport_enabled():
            return await self._collect_workers_snapshot(action_note="SSH supervisionado no telefone; se estiver offline, abra o Termux para retomar a conexão")
        lock = self._get_core_worker_wake_lock()
        if lock.locked() and not force:
            return await self._collect_workers_snapshot(action_note="auto-wake ignorado: já existe tentativa de wake em andamento")
        async with lock:
            before = await self._collect_workers_snapshot()
            if _snapshot_has_online_worker(before):
                return await self._collect_workers_snapshot(action_note=_wake_attempt_note(before=before, after=before, attempt={}, reason=reason))
            attempt = await self._run_phone_worker_watch_script(force=force, reason=reason)
            confirm_deadline = time.monotonic() + max(0.0, _env_float("CORE_WORKER_WAKE_CONFIRM_SECONDS", 8.0))
            after = await self._collect_workers_snapshot(watch_output=str(attempt.get("output") or ""))
            while not _snapshot_has_online_worker(after) and time.monotonic() < confirm_deadline:
                await asyncio.sleep(1.5)
                after = await self._collect_workers_snapshot(watch_output=str(attempt.get("output") or ""))
            note = _wake_attempt_note(before=before, after=after, attempt=attempt, reason=reason)
            return await self._collect_workers_snapshot(action_note=note, watch_output=str(attempt.get("output") or ""))

    async def _sync_phone_worker(self) -> WorkerSnapshot:
        script = _repo_root() / "scripts" / "sync-phone-worker.sh"
        if not script.exists():
            return await self._collect_workers_snapshot(action_note="sync não encontrado em scripts/sync-phone-worker.sh")

        timeout = max(15.0, _env_float("WORKERS_PANEL_SYNC_TIMEOUT_SECONDS", 75.0))
        started = time.perf_counter()
        note = "sync executado"
        output = ""
        proc: asyncio.subprocess.Process | None = None
        try:
            proc = await asyncio.create_subprocess_exec(
                "bash",
                str(script),
                cwd=str(_repo_root()),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            elapsed = time.perf_counter() - started
            out = (stdout or b"").decode("utf-8", errors="replace").strip()
            err = (stderr or b"").decode("utf-8", errors="replace").strip()
            merged = " | ".join(part for part in [out, err] if part)
            output = merged or "sem saída"
            if proc.returncode == 0:
                note = f"phone-worker atualizado em {elapsed:.1f}s"
            else:
                note = f"sync retornou código {proc.returncode} em {elapsed:.1f}s"
        except asyncio.TimeoutError:
            note = f"sync excedeu {timeout:.0f}s"
            if proc is not None:
                with contextlib.suppress(Exception):
                    proc.kill()
        except Exception as exc:
            note = f"sync falhou: {_compact_failure(exc)}"
        return await self._collect_workers_snapshot(action_note=note, watch_output=output)

    def _snapshot_needs_auto_wake(self, snapshot: WorkerSnapshot) -> bool:
        if _ssh_transport_enabled():
            return False
        if not _env_bool("CORE_WORKER_AUTO_WAKE_ENABLED", True):
            return False
        if not snapshot.enabled or not snapshot.configured:
            return False
        if _snapshot_has_online_worker(snapshot):
            return False
        offline_important = _offline_important_worker_labels(snapshot)
        if offline_important:
            return True
        registry = snapshot.registry_snapshot if isinstance(snapshot.registry_snapshot, dict) else {}
        workers = registry.get("workers") if isinstance(registry.get("workers"), list) else []
        # Sem registry pareado ainda, o worker legado configurado também merece tentativa.
        return not workers

    async def _core_worker_auto_wake_loop(self) -> None:
        with contextlib.suppress(Exception):
            await self.bot.wait_until_ready()
        while not getattr(self.bot, "is_closed", lambda: False)():
            interval = max(30.0, _env_float("CORE_WORKER_AUTO_WAKE_INTERVAL_SECONDS", CORE_WORKER_AUTO_WAKE_DEFAULT_INTERVAL_SECONDS))
            try:
                snapshot = await self._collect_workers_snapshot()
                if self._snapshot_needs_auto_wake(snapshot):
                    labels = _offline_important_worker_labels(snapshot)
                    label = ", ".join(labels[:3]) if labels else "phone-worker configurado"
                    print(f"[core-worker-auto-wake] tentando acordar: {label}", flush=True)
                    await self._wake_phone_worker(force=False, reason="auto")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"[core-worker-auto-wake] falha: {_compact_failure(exc)}", flush=True)
            await asyncio.sleep(interval)

    def _start_core_worker_auto_wake_task(self) -> None:
        if _ssh_transport_enabled():
            return
        if not _env_bool("CORE_WORKER_AUTO_WAKE_ENABLED", True):
            return
        task = getattr(self, "_core_worker_auto_wake_task", None)
        if task is not None and not task.done():
            return
        self._core_worker_wake_lock = asyncio.Lock()
        try:
            self._core_worker_auto_wake_task = asyncio.create_task(self._core_worker_auto_wake_loop())
        except RuntimeError:
            # Em testes/imports sem loop rodando, não derruba a cog.
            # Ao carregar pelo discord.py normalmente já existe loop ativo.
            self._core_worker_auto_wake_task = None

    def _stop_core_worker_auto_wake_task(self) -> None:
        task = getattr(self, "_core_worker_auto_wake_task", None)
        if task is not None:
            task.cancel()
        self._core_worker_auto_wake_task = None

    async def _send_workers_panel_from_context(self, ctx: commands.Context) -> None:
        if ctx.guild is None or int(getattr(ctx.guild, "id", 0) or 0) != WORKERS_COMMAND_GUILD_ID:
            with contextlib.suppress(Exception):
                await ctx.message.delete()
            return
        if not await self._can_use_workers_author(ctx.author):
            with contextlib.suppress(Exception):
                await ctx.message.delete()
            return

        with contextlib.suppress(Exception):
            await ctx.message.delete()

        snapshot = await self._collect_workers_snapshot()
        view = WorkersPanelView(self, owner_id=int(ctx.author.id), snapshot=snapshot)
        message = await ctx.send(view=view, allowed_mentions=discord.AllowedMentions.none())
        view.message = message

    @commands.command(name="workers", aliases=["worker", "w"], hidden=True)
    async def workers(self, ctx: commands.Context):
        await self._send_workers_panel_from_context(ctx)
