import asyncio
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from random import choice

import discord
from discord.oggparse import OggStream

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


class _OpusSound(discord.AudioSource):
    def __init__(self, path: Path):
        with path.open("rb") as stream:
            packets = list(OggStream(stream).iter_packets())
        if len(packets) < 3 or not packets[0].startswith(b"OpusHead") or not packets[1].startswith(b"OpusTags"):
            raise ValueError(f"Som Opus inválido: {path.name}")
        self._packets = iter(packets[2:])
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


@dataclass
class _BuckshotLobbyVoice:
    client: discord.VoiceClient
    channel: discord.VoiceChannel
    spin: _BuckshotLobbySound


class GincanaAudioMixin:
        def _sfx_path(self, filename: str) -> Path:
            return Path(__file__).resolve().parents[3] / "assets" / "sfx" / filename
        def _buckshot_sfx_path(self) -> Path:
            original = self._sfx_path("buckshot.mp3")
            return original if original.is_file() else self._sfx_path("buckshot-arcade.wav")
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

                source = _OpusSound(sfx_path) if sfx_path.suffix == ".ogg" else discord.FFmpegPCMAudio(str(sfx_path))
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

                if previous is not None:
                    if channel != previous.channel or not previous.spin.started:
                        return
                    sound = _BuckshotLobbySound(self._sfx_path("buckshot-reload.ogg"))
                else:
                    if voice is not None or bot_channel is not None:
                        return
                    tts = self.bot.get_cog("TTSVoice")
                    if tts is None:
                        return
                    sound = _BuckshotLobbySound(self._sfx_path("buckshot-spin.ogg"))
                    voice = await tts._ensure_connected(guild, channel, only_if_disconnected=True, defer_post_connect=True)

                if (voice is None or not voice.is_connected() or voice.channel != channel
                    or voice.is_playing() or voice.is_paused() or not self._admitting(game)
                    or getattr(getattr(host, "voice", None), "channel", None) != channel):
                    return
                voice.play(sound)
                if previous is None:
                    self._buckshot_lobby_voice[guild.id] = _BuckshotLobbyVoice(voice, channel, sound)
            except Exception:
                log.debug("Buckshot %s: som de abertura indisponível", game.round_id, exc_info=True)

        async def _play_buckshot_sfx(self, guild: discord.Guild, voice_channel: discord.VoiceChannel) -> bool:
            sounds = [self._buckshot_sfx_path()]
            sounds.extend(self._sfx_path(name) for name in BUCKSHOT_SHOT_VARIANTS)
            available = [path for path in sounds if path.is_file()]
            if not available:
                return False
            voice = guild.voice_client
            if (voice is not None and voice.channel == voice_channel
                and isinstance(getattr(voice, "source", None), _BuckshotLobbySound)):
                voice.stop()
            return await self._play_sfx_file(
                guild, voice_channel, choice(available), only_if_idle=True, keep_connected=True,
            )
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
