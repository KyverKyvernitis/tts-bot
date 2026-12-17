import asyncio
import logging
import subprocess
import time
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from random import choice
from typing import BinaryIO

import discord
from discord.oggparse import OggStream

from cogs.musica.integracoes.tts import (
    cliente_voz_pertence_musica,
    deve_bloquear_voz_tts_local,
    musica_ativa,
)
from config import GUILD_IDS, MUTE_TOGGLE_WORD, OFF_COLOR, TRIGGER_WORD

from ..constants import (
    _ALVO_WORD_RE,
    _ATIRAR_WORD_RE,
    _BUCKSHOT_WORD_RE,
    _DJ_DURATION_SECONDS,
    _DJ_TOGGLE_WORD_RE,
    _PICA_DURATION_SECONDS,
    _POKER_WORD_RE,
    _ROLETA_WORD_RE,
    _ROLE_TOGGLE_WORD_RE,
    ALVO_STAKE,
    BUCKSHOT_STAKE,
    ROLETA_COST,
    ROLETA_JACKPOT_CHIPS,
)


log = logging.getLogger(__name__)
BUCKSHOT_SHOT_VARIANTS = (
    "buckshot-disparo-distante-20.ogg",
    "buckshot-disparo-distante-4.ogg",
    "buckshot-disparo-espingarda-3.ogg",
    "buckshot-disparo-espingarda-4.ogg",
    "buckshot-disparo-sniper.ogg",
)
BUCKSHOT_ARCADE_OPUS = "buckshot-arcade.ogg"


def _opus_packets(stream: BinaryIO) -> tuple[bytes, ...]:
    packets = tuple(OggStream(stream).iter_packets())
    if len(packets) < 3 or not packets[0].startswith(b"OpusHead") or not packets[1].startswith(b"OpusTags"):
        raise ValueError("Som Opus inválido")
    return packets[2:]


def _read_opus_file(path: Path) -> tuple[bytes, ...]:
    with path.open("rb") as stream:
        return _opus_packets(stream)


class _OpusSound(discord.AudioSource):
    def __init__(self, packets: tuple[bytes, ...]):
        self._packets = iter(packets)
        self.started = False

    def read(self) -> bytes:
        packet = next(self._packets, b"")
        if packet:
            self.started = True
        return packet

    def is_opus(self) -> bool:
        return True


class _BuckshotLobbySound(_OpusSound):
    """Som de abertura ou recarga que pode ceder ao disparo."""

    def __init__(self, path: Path):
        super().__init__(_read_opus_file(path))


@dataclass(frozen=True)
class _BuckshotShotClip:
    name: str
    packets: tuple[bytes, ...]
    impact_packet: int


def _prepare_buckshot_shot(path: Path) -> _BuckshotShotClip | None:
    if not path.is_file():
        return None
    try:
        if path.suffix == ".ogg":
            packets = _read_opus_file(path)
        else:
            encoded = subprocess.run(
                [
                    "ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-vn",
                    "-af", "silenceremove=start_periods=1:start_threshold=-50dB:window=0.005",
                    "-c:a", "libopus", "-application", "lowdelay", "-frame_duration", "20",
                    "-ar", "48000", "-ac", "1", "-b:a", "48k", "-map_metadata", "-1",
                    "-f", "ogg", "pipe:1",
                ],
                check=True, capture_output=True, timeout=4.0,
            ).stdout
            packets = _opus_packets(BytesIO(encoded))
    except (OSError, ValueError, subprocess.SubprocessError, discord.DiscordException) as error:
        log.warning("Buckshot: som %s indisponível (%s)", path.name, type(error).__name__)
        return None
    # Nessa variante o ataque atravessa o limite dos primeiros 20 ms do Opus.
    impact_packet = min(int(path.name == "buckshot-disparo-distante-4.ogg"), len(packets) - 1)
    return _BuckshotShotClip(path.name, packets, impact_packet)


class _BuckshotShotSound(_OpusSound):
    def __init__(self, clip: _BuckshotShotClip):
        super().__init__(clip.packets)
        self.name = clip.name
        self.play_at = time.monotonic()
        self._impact_packet = clip.impact_packet
        self._loop = asyncio.get_running_loop()
        self.impact_at: asyncio.Future[float] = self._loop.create_future()

    def read(self) -> bytes:
        packet = super().read()
        if packet and self._impact_packet >= 0:
            if self._impact_packet == 0:
                self._loop.call_soon_threadsafe(self._mark_impact, time.monotonic())
            self._impact_packet -= 1
        return packet

    def _mark_impact(self, when: float) -> None:
        if not self.impact_at.done():
            self.impact_at.set_result(when)


@dataclass
class _BuckshotLobbyVoice:
    client: discord.VoiceClient
    channel: discord.VoiceChannel
    spin: _BuckshotLobbySound


class GincanaAudioMixin:
        def _sfx_path(self, filename: str) -> Path:
            return Path(__file__).resolve().parents[3] / "assets" / "sfx" / filename

        def _buckshot_sfx_path(self) -> Path:
            for name in ("buckshot.mp3", BUCKSHOT_ARCADE_OPUS):
                path = self._sfx_path(name)
                if path.is_file():
                    return path
            return self._sfx_path("buckshot-arcade.wav")

        def _load_buckshot_shot_clips(self) -> tuple[_BuckshotShotClip, ...]:
            original = self._buckshot_sfx_path()
            packaged = self._sfx_path(BUCKSHOT_ARCADE_OPUS)
            first = _prepare_buckshot_shot(original)
            if first is None and original != packaged:
                first = _prepare_buckshot_shot(packaged)
            variants = (_prepare_buckshot_shot(self._sfx_path(name)) for name in BUCKSHOT_SHOT_VARIANTS)
            return tuple(clip for clip in (first, *variants) if clip is not None)

        def _pinto_sfx_path(self) -> Path:
            return self._sfx_path("pinto.mp3")
        def _mass_disconnect_sfx_path(self) -> Path:
            preferred = self._sfx_path("metralhadora.mp3")
            if preferred.exists():
                return preferred
            return self._sfx_path("machine_gun.mp3")
        def _roleta_sfx_path(self) -> Path:
            return self._sfx_path("roleta777.mp3")
        async def _play_sfx_file(
            self,
            guild: discord.Guild,
            voice_channel: discord.VoiceChannel,
            sfx_path: Path,
            *,
            only_if_idle: bool = False,
            keep_connected: bool = False,
        ) -> bool:
            if not sfx_path.exists():
                return False

            voice_client = guild.voice_client
            connected_here = False

            try:
                bot_voice = getattr(getattr(guild, "me", None), "voice", None)
                if only_if_idle and voice_client is None and getattr(bot_voice, "channel", None):
                    return False
                if only_if_idle and voice_client is not None:
                    if (not voice_client.is_connected() or voice_client.channel != voice_channel
                            or voice_client.is_playing() or voice_client.is_paused()):
                        return False
                if voice_client is None or not getattr(voice_client, "is_connected", lambda: False)():
                    options = {"timeout": 2.0, "reconnect": False} if only_if_idle else {}
                    voice_client = await voice_channel.connect(self_deaf=True, **options)
                    connected_here = True
                elif getattr(voice_client, "channel", None) != voice_channel:
                    await voice_client.move_to(voice_channel)

                if voice_client is None:
                    return False

                try:
                    if voice_client.is_playing() or voice_client.is_paused():
                        if only_if_idle:
                            return False
                        voice_client.stop()
                except Exception:
                    pass

                source = (
                    _OpusSound(_read_opus_file(sfx_path)) if sfx_path.suffix == ".ogg"
                    else discord.FFmpegPCMAudio(str(sfx_path))
                )
                voice_client.play(source)
                return True
            except Exception:
                return False
            finally:
                if connected_here and voice_client is not None and not keep_connected:
                    async def _delayed_disconnect(vc: discord.VoiceClient):
                        await asyncio.sleep(2.0)
                        try:
                            if vc.is_connected() and not vc.is_playing() and not vc.is_paused() and vc.channel == voice_channel:
                                await vc.disconnect(force=False)
                        except Exception:
                            pass

                    asyncio.create_task(_delayed_disconnect(voice_client))
        def _clear_buckshot_lobby_voice(self, guild_id: int) -> None:
            previous = self._buckshot_lobby_voice.pop(guild_id, None)
            if previous is not None and isinstance(previous.client.source, _BuckshotLobbySound):
                previous.client.stop()

        async def _play_buckshot_lobby_sfx(self, game, guild: discord.Guild, host: discord.Member) -> None:
            channel = getattr(getattr(host, "voice", None), "channel", None)
            if channel is None or not self._admitting(game):
                return

            try:
                voice = guild.voice_client
                bot_channel = getattr(getattr(getattr(guild, "me", None), "voice", None), "channel", None)
                previous = self._buckshot_lobby_voice.get(guild.id)
                if previous is not None and (
                    voice is not previous.client or voice.channel != previous.channel or not voice.is_connected()
                    or (bot_channel is not None and bot_channel != previous.channel)
                ):
                    self._clear_buckshot_lobby_voice(guild.id)
                    previous = None

                if bot_channel is not None and (voice is None or bot_channel != channel):
                    return
                if (cliente_voz_pertence_musica(voice) or musica_ativa(self.bot, guild.id)
                        or deve_bloquear_voz_tts_local(self.bot, guild.id)):
                    return

                # A recarga só vale após o player ler o primeiro pacote do giro nesta conexão.
                is_reload = previous is not None and previous.spin.started
                filename = "buckshot-reload.ogg" if is_reload else "buckshot-spin.ogg"
                sound = _BuckshotLobbySound(self._sfx_path(filename))
                if voice is None:
                    tts = self.bot.get_cog("TTSVoice")
                    if tts is None:
                        return
                    voice = await tts._ensure_connected(guild, channel, only_if_disconnected=True, defer_post_connect=True)

                if (voice is None or not voice.is_connected() or voice.channel != channel
                    or voice.is_playing() or voice.is_paused() or not self._admitting(game)
                    or getattr(getattr(host, "voice", None), "channel", None) != channel):
                    return
                voice.play(sound)
                if not is_reload:
                    self._buckshot_lobby_voice[guild.id] = _BuckshotLobbyVoice(voice, channel, sound)
            except Exception:
                log.debug("Buckshot %s: som de abertura indisponível", game.round_id, exc_info=True)

        def _play_buckshot_sfx(
            self, guild: discord.Guild, voice_channel: discord.VoiceChannel,
        ) -> _BuckshotShotSound | None:
            voice = guild.voice_client
            if (not self._buckshot_shot_clips or voice is None
                    or voice.channel != voice_channel or not voice.is_connected()):
                return None
            if isinstance(getattr(voice, "source", None), _BuckshotLobbySound):
                voice.stop()
            if voice.is_playing() or voice.is_paused():
                return None
            sound = _BuckshotShotSound(choice(self._buckshot_shot_clips))
            voice.play(sound)
            return sound

        async def _play_pinto_sfx(self, guild: discord.Guild, voice_channel: discord.VoiceChannel) -> bool:
            return await self._play_sfx_file(guild, voice_channel, self._pinto_sfx_path())
        async def _play_disconnect_trigger_sfx(self, guild: discord.Guild, voice_channel: discord.VoiceChannel, *, target_count: int = 1) -> bool:
            sfx_path = self._mass_disconnect_sfx_path() if int(target_count or 0) >= 3 else self._pinto_sfx_path()
            if int(target_count or 0) >= 3 and not sfx_path.exists():
                sfx_path = self._pinto_sfx_path()
            return await self._play_sfx_file(guild, voice_channel, sfx_path)
        async def _play_roleta_sfx(self, guild: discord.Guild, voice_channel: discord.VoiceChannel) -> bool:
            return await self._play_sfx_file(guild, voice_channel, self._roleta_sfx_path())
        async def _react_with_emoji(self, message: discord.Message, emoji: str, *, keep: bool, delay: float = 3.0):
            reaction_emoji = emoji
            try:
                if isinstance(emoji, str) and emoji.startswith("<") and emoji.endswith(">"):
                    reaction_emoji = discord.PartialEmoji.from_str(emoji)
                await message.add_reaction(reaction_emoji)
            except Exception:
                return

            if keep:
                return

            async def _cleanup():
                await asyncio.sleep(max(0.0, delay))
                try:
                    await message.remove_reaction(reaction_emoji, self.bot.user)
                except Exception:
                    pass

            asyncio.create_task(_cleanup())
