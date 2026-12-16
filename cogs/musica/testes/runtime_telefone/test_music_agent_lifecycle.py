import asyncio
import importlib.util
import shlex
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[4]
MUSIC = ROOT / "cogs/musica/runtime_telefone/agente/servidor.py"


def _load_music_agent(monkeypatch):
    discord = types.ModuleType("discord")
    class AudioSource: pass
    class VoiceClient: pass
    class FFmpegPCMAudio: pass
    class PCMVolumeTransformer:
        def __init__(self, source, volume=1.0): self.source, self.volume = source, volume
    class Intents:
        @classmethod
        def none(cls):
            obj = cls(); obj.guilds = False; obj.voice_states = False; return obj
    class Client:
        def __init__(self, *, intents=None): self.intents=intents; self.user=None
        def event(self, fn): setattr(self, fn.__name__, fn); return fn
        def get_guild(self, _): return None
        def get_channel(self, _): return None
        def is_ready(self): return False
    discord.AudioSource=AudioSource; discord.VoiceClient=VoiceClient; discord.FFmpegPCMAudio=FFmpegPCMAudio
    discord.PCMVolumeTransformer=PCMVolumeTransformer; discord.Intents=Intents; discord.Client=Client


    aiohttp = types.ModuleType("aiohttp")
    web = types.ModuleType("aiohttp.web")
    class Application:
        def __init__(self): self.routes=[]
        def add_routes(self, routes): self.routes.extend(routes)
    class Request: pass
    class Response: pass
    class AppRunner: pass
    class TCPSite: pass
    web.Application=Application; web.Request=Request; web.Response=Response; web.AppRunner=AppRunner; web.TCPSite=TCPSite
    web.get=lambda *a, **k: ("get", a, k); web.post=lambda *a, **k: ("post", a, k)
    web.json_response=lambda data, status=200, headers=None: (data, status)
    aiohttp.web=web

    monkeypatch.syspath_prepend(str(ROOT))
    monkeypatch.setitem(sys.modules, "discord", discord)
    monkeypatch.setitem(sys.modules, "aiohttp", aiohttp)
    monkeypatch.setitem(sys.modules, "aiohttp.web", web)
    # O runtime musical é modular; remova os módulos carregados com o stub de
    # Discord do teste anterior antes de importar o entrypoint novamente.
    for loaded_name in list(sys.modules):
        if loaded_name.startswith("cogs.musica.runtime_telefone.agente"):
            sys.modules.pop(loaded_name, None)
    name = "music_agent_lifecycle_test"
    sys.modules.pop(name, None)
    spec = importlib.util.spec_from_file_location(name, MUSIC)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def music(monkeypatch):
    return _load_music_agent(monkeypatch)


def run(coro):
    return asyncio.run(coro)


def test_broken_stdout_does_not_interrupt_play_commands_or_packet_telemetry(music, monkeypatch):
    calls = []
    def broken_print(line, **kwargs):
        if kwargs.get("file") is not sys.stderr:
            raise BrokenPipeError(32, "Broken pipe")
        calls.append(line)
    monkeypatch.setattr("builtins.print", broken_print)
    agent = music.MusicAgent()
    agent.log("play_received", guild_id=1, action="play")
    agent.log("music_first_packet_sent", guild_id=1, trace_id="trace",
              controller_timing_ms={"metadata_ms": 1}, agent_timing_ms={"agent_to_first_packet_ms": 2})
    assert len(calls) == 2
    assert "play_received" in calls[0] and "[music-start]" in calls[1]


def test_voice_preparation_cancellation_owns_only_its_lease(music):
    from types import SimpleNamespace
    async def scenario():
        agent = music.MusicAgent()
        gid = 19901
        calls = []
        voice = SimpleNamespace(is_connected=lambda: True)
        async def disconnect(force=False): calls.append("disconnect")
        voice.disconnect = disconnect
        async def connect(guild_id, **kwargs):
            assert kwargs["speculative_lease"].prepare_id == "owned"
            return voice, True
        agent._ensure_direct_voice_client = connect
        agent._registered_voice_client_for_guild = lambda *args: None
        result = await agent.cmd_prepare_voice({"guild_id": gid, "voice_channel_id": 19, "prepare_id": "owned"})
        assert result["prepared"]
        assert not (await agent.cmd_cancel_prepare_voice({"guild_id": gid, "prepare_id": "unrelated"}))["cancelled"]
        assert calls == []
        assert (await agent.cmd_cancel_prepare_voice({"guild_id": gid, "prepare_id": "owned"}))["cancelled"]
        assert calls == ["disconnect"]
        assert agent.states[gid].voice_channel_id == 0
        assert not agent._voice_prepare_leases
        await asyncio.sleep(0)
    run(scenario())


def test_voice_preparation_adopted_during_handshake_survives_cancel(music):
    from types import SimpleNamespace
    async def scenario():
        agent = music.MusicAgent()
        gid = 19902
        entered, release = asyncio.Event(), asyncio.Event()
        voice = SimpleNamespace(is_connected=lambda: True)
        async def forbidden(*args, **kwargs): raise AssertionError("adopted voice disconnected")
        voice.disconnect = forbidden
        async def connect(guild_id, **kwargs):
            entered.set()
            await release.wait()
            assert agent._voice_prepare_allowed(guild_id, kwargs["speculative_lease"])
            return voice, True
        agent._ensure_direct_voice_client = connect
        agent._registered_voice_client_for_guild = lambda *args: None
        body = {"guild_id": gid, "voice_channel_id": 19, "prepare_id": "adopt"}
        prepare = asyncio.create_task(agent.cmd_prepare_voice(body))
        await entered.wait()
        await agent._adopt_voice_preparation(gid, body)
        agent.states[gid].current = music.AgentTrack(query="song")
        agent.states[gid].last_action = "play"
        assert not await agent._cancel_voice_preparation(gid, prepare_id="adopt")
        release.set()
        assert (await prepare)["prepared"]
        assert not agent._voice_prepare_leases
        await asyncio.sleep(0)
    run(scenario())


def test_voice_preparation_never_moves_tts_or_existing_session(music):
    from types import SimpleNamespace
    async def scenario():
        agent = music.MusicAgent()
        gid = 19903
        st = music.GuildMusicState(guild_id=gid, status="tts_direct")
        agent.states[gid] = st
        body = {"guild_id": gid, "voice_channel_id": 19, "prepare_id": "prepare"}
        assert (await agent.cmd_prepare_voice(body))["reason"] == "active_session"
        st.status = "idle"
        voice = SimpleNamespace(is_connected=lambda: True, channel=SimpleNamespace(id=20))
        agent._registered_voice_client_for_guild = lambda *args: voice
        assert not (await agent.cmd_prepare_voice(body))["prepared"]
        assert not agent._voice_prepare_leases and st.voice_channel_id == 0
    run(scenario())


def test_first_packet_trace_requires_successful_music_send_and_current_token(music):
    from types import SimpleNamespace
    agent = music.MusicAgent()
    gid = 19904
    track = music.AgentTrack(query="song", trace_id="trace", agent_received_monotonic=1)
    st = music.GuildMusicState(guild_id=gid, current=track, playback_token=7)
    agent.states[gid] = st
    events = []
    agent.log = lambda event, **data: events.append((event, data))
    pcm = object()
    source = SimpleNamespace(last_read_had_music=False, last_read_music_source=None)
    class Connection:
        failed = False
        def send_packet(self, data):
            if self.failed:
                raise OSError("dropped")
    class Voice:
        def __init__(self): self.source, self._connection = source, Connection()
        def send_audio_packet(self, data, **kwargs):
            try: self._connection.send_packet(data)
            except OSError: pass  # discord.py suppresses dropped UDP packets.
    voice = Voice()
    agent._arm_music_packet_trace(voice, source, guild_id=gid, track=track, token=7, pcm_source=pcm)
    voice.send_audio_packet(b"tts")
    source.last_read_had_music = True
    source.last_read_music_source = object()
    voice.send_audio_packet(b"previous source")
    assert not events
    source.last_read_music_source = pcm
    voice._connection.failed = True
    voice.send_audio_packet(b"dropped music")
    assert not events
    voice._connection.failed = False
    voice.send_audio_packet(b"music")
    voice.send_audio_packet(b"music again")
    assert [event for event, _ in events] == ["music_first_packet_sent"]
    assert "agent_to_first_packet_ms" in track.agent_timing_ms
    agent._arm_music_packet_trace(voice, source, guild_id=gid, track=track, token=7, pcm_source=pcm)
    st.playback_token = 8
    voice.send_audio_packet(b"stale")
    assert len(events) == 1
    assert voice._music_packet_thread_local.music_packet_context is None


def test_segmented_initial_audio_warms_only_current_part_and_shares_quota(music):
    from cogs.musica.runtime_telefone.agente.audio_segmentado import ArchiveSegmentedPCMSource
    from cogs.musica.runtime_telefone.agente.buffer_pcm import BufferedPCMSource
    async def scenario():
        agent = music.MusicAgent()
        agent._loop = asyncio.get_running_loop()
        segments = [{"duration": .1, "offset_seconds": 0}, {"duration": .1, "offset_seconds": .1}]
        track = music.AgentTrack(stream_url="https://cdn.example/current", audio_stream_index=0,
                                 archive_segments=segments, duration=.2)
        st = music.GuildMusicState(guild_id=19905, voice_channel_id=19, current=track)
        other = music.GuildMusicState(guild_id=19906, voice_channel_id=20, current=track)
        agent.states.update({19905: st, 19906: other})
        created = []
        class Frames:
            def __init__(self): self.count = 0
            def read(self):
                self.count += 1
                return b"\1" * 3840 if self.count <= 5 else b""
            def cleanup(self): pass
        async def create(index, offset):
            created.append(index)
            return BufferedPCMSource(Frames(), max_frames=25)
        def source_for(track, **kwargs):
            return ArchiveSegmentedPCMSource(segments=segments, start_index=0, start_offset=0,
                create_segment=create, loop=agent._loop, max_frames=kwargs["buffer_max_frames"],
                preparing=kwargs["preparing"], claim_prepare=agent._claim_audio_prepare_slot,
                release_prepare=agent._release_audio_prepare_slot)
        agent._create_pcm_source = source_for
        assert agent._begin_initial_audio(19905, track)
        assert not agent._begin_initial_audio(19906, track)
        entry = agent._initial_audio[19905]
        await entry.source.wait_ready(timeout=1)
        assert created == [0]  # Even short files must not prefetch before adoption.
        st.playback_token += 1
        adopted = agent._take_initial_audio(19905, track, st.playback_token)
        assert adopted is entry.source
        assert not agent._audio_extra_owners  # Initial decoder is now playback.
        for _ in range(20):
            if 1 in created: break
            await asyncio.sleep(.005)
        assert created == [0, 1]
        adopted.cleanup()
        await asyncio.sleep(.01)
        assert not agent._audio_extra_owners
    run(scenario())


def test_discord_video_is_verified_before_queue_and_retries_do_not_duplicate(music, monkeypatch):
    async def scenario():
        agent = music.MusicAgent()
        agent.prefetch_enabled = False
        agent.next_audio_prepare_enabled = False
        st = agent.states.setdefault(123, music.GuildMusicState(guild_id=123))
        st.current = music.AgentTrack(title="tocando", query="https://youtu.be/abcdefghijk", duration=240)
        st.status = "playing"
        reference = {"guild_id": 123, "channel_id": 456, "message_id": 789, "attachment_id": 10}
        body = {
            "action": "enqueue_discord_attachment", "guild_id": 123, "voice_channel_id": 9,
            "command_id": "discord-video:123:1000:10", "requester_id": 7,
            "track": {"title": "Vídeo enviado", "source": "Discord", "attachment_ref": reference},
        }
        playback = sys.modules["cogs.musica.runtime_telefone.agente.reproducao"]
        resolution = sys.modules["cogs.musica.runtime_telefone.agente.resolucao"]

        async def fetch(_client, ref):
            assert ref == reference
            return {"url": "https://cdn.discordapp.com/attachments/456/10/video.mp4?ex=ffffffff&hm=signed"}

        async def probe(_url, **_kwargs):
            return {"duration": 87.25, "audio_stream_index": 1, "audio_codec": "aac",
                    "audio_abr": 160, "audio_sample_rate": 48000, "audio_channels": 2}

        monkeypatch.setattr(playback, "fetch_discord_attachment", fetch)
        monkeypatch.setattr(playback, "probe_discord_audio", probe)
        monkeypatch.setattr(resolution, "fetch_discord_attachment", fetch)
        first = await agent.dispatch(body)
        assert first["ok"] and first["queued"] and first["track"]["duration"] == 87.25
        assert len(st.queue) == 1 and st.queue[0].stream_url == ""
        assert st.queue[0].queue_item_id == body["command_id"]
        # Mesmo que o Discord assine a URL por horas, a aceleração do primeiro
        # play deve expirar logo: itens que esperam na fila renovam o link.
        assert 0 < agent._discord_verified_urls[body["command_id"]][1] - playback.time.monotonic() <= 30.0
        second = await agent.dispatch(body)
        assert second["deduplicated"] and len(st.queue) == 1
        resolved = await agent.resolve_track(st.queue[0].query, track_meta=st.queue[0].public(), body={"guild_id": 123})
        assert resolved.audio_stream_index == 1 and resolved.duration == 87.25
        assert resolved.stream_url.startswith("https://cdn.discordapp.com/attachments/")

        async def no_audio(_url, **_kwargs):
            raise playback.DiscordAttachmentError("Este vídeo não contém áudio")

        monkeypatch.setattr(playback, "probe_discord_audio", no_audio)
        with pytest.raises(playback.DiscordAttachmentError):
            await agent.dispatch({**body, "command_id": "discord-video:123:1001:10"})
        assert len(st.queue) == 1

        waiting = asyncio.Event()
        release = asyncio.Event()

        async def slow_probe(_url, **_kwargs):
            waiting.set()
            await release.wait()
            return await probe(_url)

        monkeypatch.setattr(playback, "probe_discord_audio", slow_probe)
        task = asyncio.create_task(agent.dispatch({**body, "command_id": "discord-video:123:1002:10"}))
        await waiting.wait()
        # O fim natural ou skip muda o token da faixa, mas não limpa a fila.
        st.playback_token += 1
        st.current = music.AgentTrack(title="tocando agora", query="outra faixa", duration=120)
        st.last_action = "direct_after"
        release.set()
        accepted = await task
        assert accepted["ok"] and accepted["queued"] and len(st.queue) == 2

        waiting.clear()
        release.clear()
        task = asyncio.create_task(agent.dispatch({**body, "command_id": "discord-video:123:1003:10"}))
        await waiting.wait()
        await agent.cmd_stop({"guild_id": 123})
        release.set()
        cancelled = await task
        assert cancelled["cancelled"] and len(st.queue) == 0

        waiting.clear()
        release.clear()
        st.current = music.AgentTrack(title="tocando", query="outra faixa")
        st.status = "playing"
        task = asyncio.create_task(agent.dispatch({**body, "command_id": "discord-video:123:1004:10"}))
        await waiting.wait()
        await agent.cmd_queue_clear({"guild_id": 123})
        release.set()
        assert (await task)["cancelled"] and len(st.queue) == 0

    run(scenario())


def test_discord_voice_audio_fast_start_reuses_verified_url(music, monkeypatch):
    async def scenario():
        agent = music.MusicAgent()
        agent.prefetch_enabled = False
        ref = {"guild_id": 123, "channel_id": 456, "message_id": 789, "attachment_id": 10}
        url = "https://cdn.discordapp.com/attachments/456/10/voice-message.ogg?ex=ffffffff&hm=signed"
        calls = []

        async def fetch(_client, reference):
            assert reference == ref
            calls.append("rest")
            return {"url": url, "filename": "voice-message.ogg", "content_type": "audio/ogg"}

        async def probe(value, **_kwargs):
            assert value == url
            calls.append("probe")
            return {"duration": 5.1, "audio_stream_index": 0, "audio_codec": "opus",
                    "audio_abr": 32, "audio_sample_rate": 48000, "audio_channels": 1}

        async def start(body):
            meta = body["track"]
            assert meta["stream_url"] == "" and meta["duration"] == 5.1
            resolved = await agent.resolve_track(meta["webpage_url"], track_meta=meta, body=body)
            assert resolved.stream_url == url and resolved.audio_stream_index == 0
            st = agent.states[123]
            st.current = resolved
            st.status = "playing"
            return {"ok": True, "queued": False, "state": st.public()}

        playback = sys.modules["cogs.musica.runtime_telefone.agente.reproducao"]
        resolution = sys.modules["cogs.musica.runtime_telefone.agente.resolucao"]
        monkeypatch.setattr(playback, "fetch_discord_attachment", fetch)
        monkeypatch.setattr(resolution, "fetch_discord_attachment", fetch)
        monkeypatch.setattr(playback, "probe_discord_audio", probe)
        agent.cmd_play = start
        result = await agent.cmd_enqueue_discord_attachment({
            "guild_id": 123, "voice_channel_id": 9, "command_id": "discord-media:123:1000:10",
            "track": {"title": "Mensagem de voz", "source": "Discord", "attachment_ref": ref},
        })
        assert result["ok"] and result["track"]["duration"] == 5.1
        assert result["track"]["source"] == "Discord"
        assert calls == ["rest", "probe"]  # O primeiro play não exige um segundo GET.
        assert not agent._discord_verified_urls

    run(scenario())


def test_discord_voice_message_uses_duration_without_ffprobe(music, monkeypatch):
    async def scenario():
        agent = music.MusicAgent()
        st = agent.states.setdefault(123, music.GuildMusicState(guild_id=123))
        st.current = music.AgentTrack(title="tocando", query="x", duration=20)
        st.status = "playing"
        ref = {"guild_id": 123, "channel_id": 456, "message_id": 789, "attachment_id": 10}
        url = "https://cdn.discordapp.com/attachments/456/10/voice.ogg?ex=ffffffff&hm=signed"
        playback = sys.modules["cogs.musica.runtime_telefone.agente.reproducao"]

        async def unexpected_probe(*_args, **_kwargs):
            raise AssertionError("a duração da mensagem de voz já veio do Discord")

        async def unexpected_rest(*_args):
            raise AssertionError("a URL assinada já veio da mensagem")

        monkeypatch.setattr(playback, "probe_discord_audio", unexpected_probe)
        monkeypatch.setattr(playback, "fetch_discord_attachment", unexpected_rest)
        result = await agent.cmd_enqueue_discord_attachment({
            "guild_id": 123, "voice_channel_id": 9, "command_id": "discord-media:123:1000:10",
            "attachment_url_hint": url,
            "track": {"title": "Mensagem de voz", "attachment_ref": ref,
                      "attachment_filename": "voice.ogg", "attachment_content_type": "audio/ogg",
                      "attachment_is_voice_message": True, "attachment_duration_hint": 5.1},
        })
        assert result["ok"] and result["queued"]
        assert result["track"]["duration"] == 5.1
        assert result["track"]["audio_stream_index"] == 0
        assert st.queue[0].stream_url == ""
        assert url not in str(result["state"])

    run(scenario())


def test_discord_voice_metadata_without_corrob_rest_uses_ffprobe(music, monkeypatch):
    async def scenario():
        agent = music.MusicAgent()
        st = agent.states.setdefault(123, music.GuildMusicState(guild_id=123))
        st.current = music.AgentTrack(title="tocando", query="x", duration=20)
        st.status = "playing"
        ref = {"guild_id": 123, "channel_id": 456, "message_id": 789, "attachment_id": 10}
        url = "https://cdn.discordapp.com/attachments/456/10/voice.ogg?ex=ffffffff&hm=signed"
        playback = sys.modules["cogs.musica.runtime_telefone.agente.reproducao"]
        probes = []

        async def fetch(_client, _ref):
            return {"url": url, "filename": "voice.ogg", "content_type": "audio/ogg"}

        async def probe(value, **_kwargs):
            probes.append(value)
            return {"duration": 5.4, "audio_stream_index": 0, "audio_codec": "opus"}

        monkeypatch.setattr(playback, "fetch_discord_attachment", fetch)
        monkeypatch.setattr(playback, "probe_discord_audio", probe)
        result = await agent.cmd_enqueue_discord_attachment({
            "guild_id": 123, "voice_channel_id": 9, "command_id": "discord-media:123:1000:10",
            "track": {"title": "Mensagem de voz", "attachment_ref": ref,
                      "attachment_filename": "voice.ogg", "attachment_content_type": "audio/ogg",
                      "attachment_is_voice_message": True, "attachment_duration_hint": 5.1},
        })
        assert result["ok"] and result["queued"]
        assert result["track"]["duration"] == 5.4 and probes == [url]

    run(scenario())


def test_discord_signed_hint_skips_rest_and_overlaps_voice_probe(music, monkeypatch):
    async def scenario():
        agent = music.MusicAgent()
        agent.client.is_ready = lambda: True
        ref = {"guild_id": 123, "channel_id": 456, "message_id": 789, "attachment_id": 10}
        url = "https://cdn.discordapp.com/attachments/456/10/audio.ogg?ex=ffffffff&hm=signed"
        playback = sys.modules["cogs.musica.runtime_telefone.agente.reproducao"]
        probe_entered, voice_entered, release_probe, release_voice = (asyncio.Event() for _ in range(4))

        async def unexpected_rest(*_args):
            raise AssertionError("a URL válida já veio da mensagem")

        async def probe(value, **_kwargs):
            assert value == url
            probe_entered.set()
            await release_probe.wait()
            return {"duration": 5.0, "audio_stream_index": 0, "audio_codec": "opus"}

        async def prepare_voice(_guild_id):
            voice_entered.set()
            await release_voice.wait()
            return types.SimpleNamespace(is_connected=lambda: True), False

        async def start(body):
            assert release_probe.is_set() and release_voice.is_set()
            assert body["track"]["stream_url"] == ""
            st = agent.states[123]
            st.current = agent._agent_track_from_metadata(body["track"], body=body)
            st.status = "playing"
            return {"ok": True, "queued": False, "state": st.public()}

        monkeypatch.setattr(playback, "fetch_discord_attachment", unexpected_rest)
        monkeypatch.setattr(playback, "probe_discord_audio", probe)
        agent._ensure_direct_voice_client = prepare_voice
        agent.cmd_play = start
        task = asyncio.create_task(agent.cmd_enqueue_discord_attachment({
            "guild_id": 123, "voice_channel_id": 9, "command_id": "discord-media:123:1000:10",
            "attachment_url_hint": url, "track": {"title": "Áudio", "attachment_ref": ref},
        }))
        await asyncio.wait_for(asyncio.gather(probe_entered.wait(), voice_entered.wait()), 1.0)
        assert not task.done()  # FFprobe e handshake de voz estão em andamento juntos.
        release_probe.set()
        await asyncio.sleep(0)
        assert not task.done()  # A confirmação espera a conexão de voz.
        release_voice.set()
        result = await asyncio.wait_for(task, 1.0)
        assert result["ok"] and result["track"]["duration"] == 5.0
        assert "stream_url" not in result["track"] and url not in str(result["state"])

    run(scenario())


@pytest.mark.parametrize("selected_index,sample_rate,expected_sources", [
    (1, 48000, 1),  # Vídeo com stream 0 de vídeo e stream 1 de áudio.
    (2, 48000, 2),  # O áudio default não é a primeira faixa de áudio.
    (1, 44100, 2),  # O filtro de qualidade depende da taxa aferida.
])
def test_discord_initial_pcm_overlaps_probe_and_preserves_selected_stream(
    music, monkeypatch, selected_index, sample_rate, expected_sources,
):
    async def scenario():
        agent = music.MusicAgent()
        agent.client.is_ready = lambda: True
        ref = {"guild_id": 123, "channel_id": 456, "message_id": 789, "attachment_id": 10}
        url = "https://cdn.discordapp.com/attachments/456/10/video.mp4?ex=ffffffff&hm=signed"
        playback = sys.modules["cogs.musica.runtime_telefone.agente.reproducao"]
        buffer = sys.modules["cogs.musica.runtime_telefone.agente.buffer_pcm"]
        probe_entered, voice_entered, release = (asyncio.Event() for _ in range(3))
        sources = []

        class PCM:
            cleaned = False
            def read(self): return b"\x01" * 3840
            def cleanup(self): self.cleaned = True

        def create(track, **options):
            raw = PCM()
            source = buffer.BufferedPCMSource(raw, max_frames=25)
            sources.append((track, options, raw, source))
            return source

        async def probe(value, **_kwargs):
            assert value == url
            probe_entered.set()
            await release.wait()
            return {"duration": 5.0, "first_audio_stream_index": 1,
                    "audio_stream_index": selected_index, "audio_codec": "aac",
                    "audio_sample_rate": sample_rate}

        async def connect(_guild_id):
            voice_entered.set()
            await release.wait()
            return types.SimpleNamespace(is_connected=lambda: True), False

        async def start(body):
            track = await agent.resolve_track(body["query"], track_meta=body["track"], body=body)
            st = agent.states[123]
            st.current = track
            st.playback_token += 1
            played = await agent._prepare_current_pcm(123, track, st.playback_token)
            assert played is sources[-1][3]
            assert played.max_frames == agent.pcm_buffer_max_frames
            played.cleanup()
            st.status = "playing"
            return {"ok": True, "queued": False, "state": st.public()}

        monkeypatch.setattr(playback, "probe_discord_audio", probe)
        agent._create_pcm_source = create
        agent._ensure_direct_voice_client = connect
        agent.cmd_play = start
        task = asyncio.create_task(agent.cmd_enqueue_discord_attachment({
            "guild_id": 123, "voice_channel_id": 9,
            "command_id": "discord-media:123:1000:10", "attachment_url_hint": url,
            "track": {"title": "Vídeo", "attachment_ref": ref},
        }))
        await asyncio.wait_for(asyncio.gather(probe_entered.wait(), voice_entered.wait()), 1)
        assert len(sources) == 1 and sources[0][1]["first_audio_stream"] is True
        assert not task.done()
        release.set()
        result = await asyncio.wait_for(task, 2)
        assert result["ok"] and result["track"]["audio_stream_index"] == selected_index
        assert len(sources) == expected_sources and not agent._initial_audio
        assert sources[0][2].cleaned
        if expected_sources == 2:
            assert sources[1][0].audio_stream_index == selected_index
            assert sources[1][1]["first_audio_stream"] is False

    run(scenario())


def test_discord_initial_pcm_cancelled_while_probe_pending(music, monkeypatch):
    async def scenario():
        agent = music.MusicAgent()
        agent.client.is_ready = lambda: True
        ref = {"guild_id": 123, "channel_id": 456, "message_id": 789, "attachment_id": 10}
        url = "https://cdn.discordapp.com/attachments/456/10/video.mp4?ex=ffffffff&hm=signed"
        playback = sys.modules["cogs.musica.runtime_telefone.agente.reproducao"]
        buffer = sys.modules["cogs.musica.runtime_telefone.agente.buffer_pcm"]
        probe_entered, release = asyncio.Event(), asyncio.Event()
        sources = []

        class PCM:
            cleaned = False
            def read(self): return b"\x01" * 3840
            def cleanup(self): self.cleaned = True

        def create(_track, **_kw):
            raw = PCM()
            sources.append(raw)
            return buffer.BufferedPCMSource(raw, max_frames=25)

        async def probe(_url, **_kwargs):
            probe_entered.set()
            await release.wait()
            return {"duration": 5.0, "first_audio_stream_index": 1,
                    "audio_stream_index": 1, "audio_sample_rate": 48000}

        async def connect(_guild_id):
            await release.wait()
            return types.SimpleNamespace(is_connected=lambda: True), False

        monkeypatch.setattr(playback, "probe_discord_audio", probe)
        agent._create_pcm_source = create
        agent._ensure_direct_voice_client = connect
        task = asyncio.create_task(agent.cmd_enqueue_discord_attachment({
            "guild_id": 123, "voice_channel_id": 9,
            "command_id": "discord-media:123:1000:10", "attachment_url_hint": url,
            "track": {"title": "Vídeo", "attachment_ref": ref},
        }))
        await asyncio.wait_for(probe_entered.wait(), 1)
        assert len(sources) == 1 and not sources[0].cleaned
        await agent.cmd_stop({"guild_id": 123})
        assert sources[0].cleaned and not agent._initial_audio
        release.set()
        assert (await asyncio.wait_for(task, 2))["cancelled"]

    run(scenario())


def test_resolved_stream_warms_pcm_during_voice_connect(music):
    async def scenario():
        agent = music.MusicAgent()
        buffer = sys.modules["cogs.musica.runtime_telefone.agente.buffer_pcm"]
        track = music.AgentTrack(title="URL pronta", stream_url="https://example.org/audio", audio_sample_rate=48000)
        st = agent.states.setdefault(123, music.GuildMusicState(guild_id=123, voice_channel_id=9, queue=[track]))
        connecting, release = asyncio.Event(), asyncio.Event()
        created = []

        class PCM:
            def read(self): return b"\x01" * 3840
            def cleanup(self): pass

        def create(*_args, **_kw):
            source = buffer.BufferedPCMSource(PCM(), max_frames=25)
            created.append(source)
            return source

        async def connect(_guild_id):
            connecting.set()
            await release.wait()
            return types.SimpleNamespace(is_connected=lambda: True), False

        async def play(guild_id, selected, *, prepared_voice=None):
            assert prepared_voice is not None
            st.playback_token += 1
            source = await agent._prepare_current_pcm(guild_id, selected, st.playback_token)
            assert source is created[0]
            assert source.max_frames == agent.pcm_buffer_max_frames
            source.cleanup()
            st.status = "playing"

        agent._create_pcm_source = create
        agent._ensure_direct_voice_client = connect
        agent._play_direct_voice = play
        task = asyncio.create_task(agent._play_next(123))
        await asyncio.wait_for(connecting.wait(), 1)
        assert len(created) == 1 and 123 in agent._initial_audio and not task.done()
        release.set()
        await asyncio.wait_for(task, 2)
        assert st.status == "playing" and not agent._initial_audio

    run(scenario())


def test_initial_pcm_failure_retries_confirmed_track_and_limits_decoders(music):
    async def scenario():
        agent = music.MusicAgent()
        buffer = sys.modules["cogs.musica.runtime_telefone.agente.buffer_pcm"]
        track = music.AgentTrack(stream_url="https://example.org/audio", audio_sample_rate=48000)
        other = music.AgentTrack(stream_url="https://example.org/other", audio_sample_rate=48000)
        st = agent.states.setdefault(123, music.GuildMusicState(guild_id=123, voice_channel_id=9, current=track))
        agent.states[124] = music.GuildMusicState(guild_id=124, voice_channel_id=10, current=other)
        created = []

        class PCM:
            def __init__(self, fails): self.fails, self.cleaned = fails, False
            def read(self): return b"" if self.fails else b"\x01" * 3840
            def cleanup(self): self.cleaned = True

        def create(*_args, **_kw):
            raw = PCM(fails=not created)
            created.append(raw)
            return buffer.BufferedPCMSource(raw, max_frames=25)

        agent._create_pcm_source = create
        assert agent._begin_initial_audio(123, track)
        assert not agent._begin_initial_audio(124, other)
        st.playback_token += 1
        source = await agent._prepare_current_pcm(123, track, st.playback_token)
        assert len(created) == 2 and created[0].cleaned
        source.cleanup()
        assert created[1].cleaned and not agent._initial_audio

    run(scenario())


def test_discord_hint_probe_failure_refreshes_once(music, monkeypatch):
    async def scenario():
        agent = music.MusicAgent()
        st = agent.states.setdefault(123, music.GuildMusicState(guild_id=123))
        st.current = music.AgentTrack(title="tocando", query="x", duration=20)
        st.status = "playing"
        ref = {"guild_id": 123, "channel_id": 456, "message_id": 789, "attachment_id": 10}
        stale = "https://cdn.discordapp.com/attachments/456/10/audio.ogg?ex=ffffffff&hm=old"
        fresh = stale.replace("hm=old", "hm=new")
        playback = sys.modules["cogs.musica.runtime_telefone.agente.reproducao"]
        calls = []

        async def fetch(_client, reference):
            assert reference == ref
            calls.append("rest")
            return {"url": fresh}

        async def probe(value, **_kwargs):
            calls.append(value)
            if value == stale:
                raise playback.DiscordAttachmentError("URL antiga")
            return {"duration": 5.0, "audio_stream_index": 0, "audio_codec": "opus"}

        monkeypatch.setattr(playback, "fetch_discord_attachment", fetch)
        monkeypatch.setattr(playback, "probe_discord_audio", probe)
        result = await agent.cmd_enqueue_discord_attachment({
            "guild_id": 123, "voice_channel_id": 9, "command_id": "discord-media:123:1000:10",
            "attachment_url_hint": stale, "track": {"title": "Áudio", "attachment_ref": ref},
        })
        assert result["ok"] and result["queued"]
        assert calls == [stale, "rest", fresh]
        assert st.queue[0].stream_url == ""
        assert agent._discord_verified_urls["discord-media:123:1000:10"][0] == fresh

    run(scenario())


def test_discord_rest_fetch_overlaps_voice_connect(music, monkeypatch):
    async def scenario():
        agent = music.MusicAgent()
        agent.client.is_ready = lambda: True
        ref = {"guild_id": 123, "channel_id": 456, "message_id": 789, "attachment_id": 10}
        url = "https://cdn.discordapp.com/attachments/456/10/audio.ogg?ex=ffffffff&hm=signed"
        playback = sys.modules["cogs.musica.runtime_telefone.agente.reproducao"]
        fetching, connecting, release = (asyncio.Event() for _ in range(3))

        async def fetch(_client, _reference):
            fetching.set()
            await release.wait()
            return {"url": url}

        async def prepare_voice(_guild_id):
            connecting.set()
            await release.wait()
            return types.SimpleNamespace(is_connected=lambda: True), False

        async def probe(_url, **_kwargs):
            return {"duration": 5.0, "audio_stream_index": 0, "audio_codec": "opus"}

        async def start(body):
            st = agent.states[123]
            st.current = agent._agent_track_from_metadata(body["track"], body=body)
            st.status = "playing"
            return {"ok": True, "queued": False, "state": st.public()}

        monkeypatch.setattr(playback, "fetch_discord_attachment", fetch)
        monkeypatch.setattr(playback, "probe_discord_audio", probe)
        agent._ensure_direct_voice_client = prepare_voice
        agent.cmd_play = start
        task = asyncio.create_task(agent.cmd_enqueue_discord_attachment({
            "guild_id": 123, "voice_channel_id": 9, "command_id": "discord-media:123:1000:10",
            "attachment_url_hint": url.replace("ex=ffffffff", "ex=1"),
            "track": {"title": "Áudio", "attachment_ref": ref},
        }))
        await asyncio.wait_for(asyncio.gather(fetching.wait(), connecting.wait()), 1.0)
        assert not task.done()
        release.set()
        assert (await asyncio.wait_for(task, 1.0))["ok"]

    run(scenario())


def test_discord_stop_during_probe_discards_speculative_voice(music, monkeypatch):
    async def scenario():
        agent = music.MusicAgent()
        agent.client.is_ready = lambda: True
        ref = {"guild_id": 123, "channel_id": 456, "message_id": 789, "attachment_id": 10}
        url = "https://cdn.discordapp.com/attachments/456/10/audio.ogg?ex=ffffffff&hm=signed"
        playback = sys.modules["cogs.musica.runtime_telefone.agente.reproducao"]
        probing, release_probe, connected = (asyncio.Event() for _ in range(3))

        class Voice:
            disconnected = False
            def is_connected(self):
                return not self.disconnected
            async def disconnect(self, force=False):
                self.disconnected = True

        voice = Voice()

        async def prepare_voice(_guild_id):
            connected.set()
            return voice, True

        async def probe(_url, **_kwargs):
            probing.set()
            await release_probe.wait()
            return {"duration": 5.0, "audio_stream_index": 0, "audio_codec": "opus"}

        monkeypatch.setattr(playback, "probe_discord_audio", probe)
        agent._ensure_direct_voice_client = prepare_voice
        task = asyncio.create_task(agent.cmd_enqueue_discord_attachment({
            "guild_id": 123, "voice_channel_id": 9, "command_id": "discord-media:123:1000:10",
            "attachment_url_hint": url, "track": {"title": "Áudio", "attachment_ref": ref},
        }))
        await asyncio.wait_for(asyncio.gather(probing.wait(), connected.wait()), 1.0)
        await agent.cmd_stop({"guild_id": 123})
        release_probe.set()
        result = await asyncio.wait_for(task, 1.0)
        assert result["cancelled"] and not result["ok"]
        assert voice.disconnected and not agent.states[123].queue
        assert not agent._discord_verified_urls

    run(scenario())


def test_discord_media_ack_is_cancelled_if_stopped_during_start(music, monkeypatch):
    async def scenario():
        agent = music.MusicAgent()
        ref = {"guild_id": 123, "channel_id": 456, "message_id": 789, "attachment_id": 10}
        playback = sys.modules["cogs.musica.runtime_telefone.agente.reproducao"]

        async def fetch(_client, _ref):
            return {"url": "https://cdn.discordapp.com/attachments/456/10/a.ogg?ex=ffffffff&hm=signed"}

        async def probe(_url, **_kwargs):
            return {"duration": 5.0, "audio_stream_index": 0, "audio_codec": "opus"}

        async def stop_while_starting(_body):
            await agent.cmd_stop({"guild_id": 123})
            # Reprodução antiga pode responder sucesso depois de um stop;
            # o enqueue precisa conferir a geração da fila novamente.
            return {"ok": True, "queued": False, "state": agent.states[123].public()}

        monkeypatch.setattr(playback, "fetch_discord_attachment", fetch)
        monkeypatch.setattr(playback, "probe_discord_audio", probe)
        agent.cmd_play = stop_while_starting
        result = await agent.cmd_enqueue_discord_attachment({
            "guild_id": 123, "voice_channel_id": 9, "command_id": "discord-media:123:1000:10",
            "track": {"title": "Áudio", "attachment_ref": ref},
        })
        assert result["cancelled"] and not result["ok"]
        assert not agent._discord_verified_urls and not agent.states[123].queue

    run(scenario())


def test_clearing_queue_during_start_keeps_now_playing_ack(music, monkeypatch):
    async def scenario():
        agent = music.MusicAgent()
        ref = {"guild_id": 123, "channel_id": 456, "message_id": 789, "attachment_id": 10}
        playback = sys.modules["cogs.musica.runtime_telefone.agente.reproducao"]

        async def fetch(_client, _ref):
            return {"url": "https://cdn.discordapp.com/attachments/456/10/a.ogg?ex=ffffffff&hm=signed"}

        async def probe(_url, **_kwargs):
            return {"duration": 5.0, "audio_stream_index": 0, "audio_codec": "opus"}

        async def start_then_clear(body):
            st = agent.states[123]
            st.current = agent._agent_track_from_metadata(body["track"], body=body)
            st.status = "playing"
            await agent.cmd_queue_clear({"guild_id": 123})
            return {"ok": True, "queued": False, "state": st.public()}

        monkeypatch.setattr(playback, "fetch_discord_attachment", fetch)
        monkeypatch.setattr(playback, "probe_discord_audio", probe)
        agent.cmd_play = start_then_clear
        result = await agent.cmd_enqueue_discord_attachment({
            "guild_id": 123, "voice_channel_id": 9, "command_id": "discord-media:123:1000:10",
            "track": {"title": "Áudio", "attachment_ref": ref},
        })
        assert result["ok"] and not result.get("cancelled")
        assert result["track"]["queue_item_id"] == "discord-media:123:1000:10"

    run(scenario())


def test_discord_video_seek_cancelled_if_stopped_during_url_refresh(music):
    async def scenario():
        agent = music.MusicAgent()
        gid = 123
        st = agent.states.setdefault(gid, music.GuildMusicState(guild_id=gid))
        track = music.AgentTrack(
            title="Vídeo", duration=80, query="https://discord.com/channels/123/456/789",
            attachment_ref={"guild_id": gid, "channel_id": 456, "message_id": 789, "attachment_id": 10},
            audio_stream_index=1,
        )
        st.current = track
        st.status = "playing"
        entered = asyncio.Event()
        resume = asyncio.Event()

        async def resolve(_query, **_kwargs):
            entered.set()
            await resume.wait()
            return track

        agent.resolve_track = resolve
        seek = asyncio.create_task(agent.cmd_seek({"guild_id": gid, "position_seconds": 20}))
        await entered.wait()
        st.current = None
        st.playback_token += 1
        resume.set()
        result = await seek
        assert result["cancelled"] is True and st.current is None

    run(scenario())


def test_discord_video_effects_map_only_verified_audio_stream(music, monkeypatch):
    agent = music.MusicAgent()
    agent.pcm_buffer_enabled = False
    created = []
    monkeypatch.setattr(music.discord, "FFmpegPCMAudio", lambda url, **kwargs: created.append((url, kwargs)) or object())
    track = music.AgentTrack(
        title="Vídeo", stream_url="https://cdn.discordapp.com/attachments/456/10/video.mp4",
        attachment_ref={"guild_id": 123, "channel_id": 456, "message_id": 789, "attachment_id": 10},
        audio_stream_index=1, audio_sample_rate=44100,
    )
    agent._create_pcm_source(track, effects=(True, True, False))
    _, options = created[-1]
    assert "-map 0:1" in options["options"]
    assert "-vn" in options["options"]
    assert "-af" in options["options"]
    agent._create_pcm_source(track, effects=(True, False, True))
    assert "-map 0:1" in created[-1][1]["options"]
    assert "-af" in created[-1][1]["options"]


def test_idle_cancelled_task_cannot_remove_replacement(music, monkeypatch):
    async def scenario():
        agent = music.MusicAgent(); gate = asyncio.Event(); gid = 10
        real_sleep = asyncio.sleep
        async def fake_sleep(_): await gate.wait()
        monkeypatch.setattr(music.asyncio, "sleep", fake_sleep)
        old = asyncio.create_task(agent._idle_disconnect_later(gid, 99))
        agent._idle_disconnect_tasks[gid] = old
        await real_sleep(0)
        old.cancel()
        replacement = asyncio.create_task(real_sleep(999))
        agent._idle_disconnect_tasks[gid] = replacement
        await old
        assert agent._idle_disconnect_tasks.get(gid) is replacement
        replacement.cancel()
    run(scenario())


def test_prefetch_cancelled_task_cannot_remove_replacement(music, monkeypatch):
    async def scenario():
        agent = music.MusicAgent(); gid=11; key="song"; task_key=agent._guild_prefetch_key(gid,key)
        gate=asyncio.Event()
        async def resolve(*a, **k): await gate.wait()
        agent.resolve_track=resolve
        old=asyncio.create_task(agent._prefetch_track({"guild_id":gid},{"title":"x"},"x",key))
        agent._prefetch_tasks[task_key]=old
        await asyncio.sleep(0)
        old.cancel()
        replacement=asyncio.create_task(asyncio.sleep(999))
        agent._prefetch_tasks[task_key]=replacement
        await old
        assert agent._prefetch_tasks.get(task_key) is replacement
        replacement.cancel()
    run(scenario())


def test_stop_failure_still_attempts_disconnect_direct(music):
    class Player:
        def __init__(self): self.disconnected=False
        def is_playing(self): return True
        def is_paused(self): return False
        def stop(self): raise RuntimeError("stop")
        async def disconnect(self, force=False): self.disconnected=True
    async def scenario():
        agent=music.MusicAgent(); p=Player(); await agent._stop_player_instance(p, disconnect=True); assert p.disconnected
    run(scenario())


def test_music_agent_source_has_no_wavelink_or_lavalink_runtime_dependency():
    source = MUSIC.read_text(encoding="utf-8")
    for marker in (
        "import wavelink",
        "ensure_lavalink_pool",
        "_play_lavalink",
        "MUSIC_AGENT_LAVALINK",
        "LAVALINK_URI",
        "wavelink.Player",
    ):
        assert marker not in source



def test_cmd_stop_clears_player_before_disconnect_await(music):
    async def scenario():
        agent=music.MusicAgent(); gid=12; st=music.GuildMusicState(guild_id=gid)
        st.current=music.AgentTrack(title="Current", query="Current"); st.status="playing"
        seen=[]
        class Player:
            def is_playing(self): return False
            def is_paused(self): return False
            async def disconnect(self, force=False): seen.append(st.player)
        st.player=Player(); agent.states[gid]=st
        await agent.cmd_stop({"guild_id":gid})
        assert seen == [None]
        assert st.player is None
    run(scenario())


def test_repeated_direct_callback_does_not_advance_preparing_next_track(music):
    async def scenario():
        agent=music.MusicAgent(); gid=13; st=music.GuildMusicState(guild_id=gid)
        st.current=music.AgentTrack(title="one", query="one"); st.queue=[music.AgentTrack(title="two", query="two"), music.AgentTrack(title="three", query="three")]
        st.playback_token=7; st.started_monotonic=music.time.monotonic()-10; agent.states[gid]=st
        entered=asyncio.Event(); release=asyncio.Event()
        async def resolve(query, **kwargs): entered.set(); await release.wait(); return music.AgentTrack(title="two", query="two", stream_url="https://x")
        async def play_direct(gid, track): return None
        agent.resolve_track=resolve; agent._play_direct_voice=play_direct; agent._should_use_direct_voice=lambda track: True
        first=asyncio.create_task(agent._direct_after(gid, None, 7))
        await entered.wait()
        await agent._direct_after(gid, None, 7)
        assert st.current.title == "two"
        assert [t.title for t in st.queue] == ["three"]
        release.set(); await first
    run(scenario())


def test_cancel_prefetch_only_targets_requested_guild(music):
    async def scenario():
        agent=music.MusicAgent(); a=asyncio.create_task(asyncio.sleep(999)); b=asyncio.create_task(asyncio.sleep(999))
        agent._prefetch_tasks={"1:a":a,"2:b":b}; assert agent._cancel_prefetch_tasks(1)==1; assert "2:b" in agent._prefetch_tasks
        b.cancel(); await asyncio.gather(a,b,return_exceptions=True)
    run(scenario())


def test_cancel_prefetch_can_preserve_selected_candidate(music):
    async def scenario():
        agent=music.MusicAgent()
        selected=asyncio.create_task(asyncio.sleep(999))
        other=asyncio.create_task(asyncio.sleep(999))
        agent._prefetch_tasks={"1:selected":selected,"1:other":other}
        assert agent._cancel_prefetch_tasks(1, keep_task_keys={"1:selected"}) == 1
        await asyncio.sleep(0)
        assert agent._prefetch_tasks.get("1:selected") is selected
        assert "1:other" not in agent._prefetch_tasks and other.cancelled()
        selected.cancel()
        await asyncio.gather(selected, other, return_exceptions=True)
    run(scenario())


def test_cmd_play_prunes_unselected_search_prefetch(music):
    async def scenario():
        agent=music.MusicAgent(); gid=21
        selected_meta={"title":"selected","webpage_url":"https://youtu.be/selected"}
        selected_key=agent._guild_prefetch_key(gid, agent._resolve_cache_key("https://youtu.be/selected", selected_meta))
        other_key=agent._guild_prefetch_key(gid, "https://youtu.be/other")
        selected=asyncio.create_task(asyncio.sleep(999))
        other=asyncio.create_task(asyncio.sleep(999))
        agent._prefetch_tasks={selected_key:selected, other_key:other}
        st=music.GuildMusicState(guild_id=gid, status="playing", current=music.AgentTrack(title="current", query="current"))
        agent.states[gid]=st
        async def resolve(query, **kwargs):
            return music.AgentTrack(title="selected", query=query, webpage_url=query, stream_url="https://media.example/audio")
        agent.resolve_track=resolve
        agent._schedule_next_queue_prefetch=lambda *a, **kw: None
        result=await agent.cmd_play({
            "guild_id":gid, "voice_channel_id":99, "text_channel_id":100,
            "query":"https://youtu.be/selected", "track":selected_meta,
        })
        await asyncio.sleep(0)
        assert result["queued"] is True
        assert agent._prefetch_tasks.get(selected_key) is selected
        assert other_key not in agent._prefetch_tasks and other.cancelled()
        selected.cancel()
        await asyncio.gather(selected, other, return_exceptions=True)
    run(scenario())


def test_bump_generation_increments_and_cancels_prefetch(music):
    agent=music.MusicAgent(); st=music.GuildMusicState(guild_id=1); calls=[]; agent._cancel_prefetch_tasks=lambda gid: calls.append(gid) or 0
    assert agent._bump_playback_generation(st, reason="test") == 1; assert calls == [1]


def test_finish_empty_queue_schedules_idle_disconnect(music):
    async def scenario():
        agent=music.MusicAgent(); gid=14; st=music.GuildMusicState(guild_id=gid); st.current=music.AgentTrack(title="one", query="one"); agent.states[gid]=st
        called=[]; agent._schedule_idle_disconnect=lambda x: called.append(x)
        await agent._finish_current(gid,error=None,event="done"); assert st.status=="idle" and called==[gid]
    run(scenario())


def test_cmd_stop_clears_queue_history_and_current(music):
    async def scenario():
        agent=music.MusicAgent(); gid=15; st=music.GuildMusicState(guild_id=gid); st.current=music.AgentTrack(title="one",query="one"); st.queue=[music.AgentTrack(title="two",query="two")]; st.history=[music.AgentTrack(title="old",query="old")]; agent.states[gid]=st
        await agent.cmd_stop({"guild_id":gid}); assert st.current is None and st.queue==[] and st.history==[] and st.status=="idle"
    run(scenario())


def test_stop_without_player_is_idempotent(music):
    async def scenario():
        agent=music.MusicAgent(); result=await agent.cmd_stop({"guild_id":16}); assert result["ok"] is True; result2=await agent.cmd_stop({"guild_id":16}); assert result2["ok"] is True
    run(scenario())


def test_lifecycle_module_remove_requires_same_owner():
    import importlib.util
    path = ROOT / "cogs/musica/runtime_telefone/agente/ciclo_vida.py"
    spec = importlib.util.spec_from_file_location("musica_runtime_ciclo_vida_unit", path)
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    first, replacement = object(), object(); registry={"key": replacement}
    assert mod.remove_owned_task(registry, "key", first) is False
    assert registry["key"] is replacement
    assert mod.remove_owned_task(registry, "key", replacement) is True
    assert "key" not in registry


def test_phone_worker_music_dependencies_do_not_require_wavelink():
    source = (ROOT / "cogs/musica/runtime_telefone/ponte_worker/telemetria.py").read_text(encoding="utf-8")
    block = source.split("def music_voice_dependency_specs()", 1)[1].split("\n\ndef ", 1)[0]
    assert '"wavelink"' not in block
    assert '"yt-dlp"' in block


def test_phone_worker_music_health_treats_tts_providers_as_optional():
    source = (ROOT / "cogs/musica/runtime_telefone/ponte_worker/telemetria.py").read_text(encoding="utf-8")
    block = source.split("def music_voice_dependency_specs()", 1)[1].split("\n\ndef ", 1)[0]
    assert '"gTTS": {"module": "gtts", "pip": "gTTS==2.5.4", "optional": True}' in block
    assert '"edge-tts": {"module": "edge_tts", "pip": "edge-tts==7.3.1", "optional": True}' in block


def test_music_agent_safe_installer_uses_lightweight_ytdlp_package():
    source = (ROOT / "cogs/musica/runtime_telefone/termux/iniciar-agente-musica.sh").read_text(encoding="utf-8")
    assert 'safe_pip_install_module "yt-dlp" "yt_dlp" "yt-dlp" light' in source
    assert 'yt-dlp[default]' not in source


def test_music_agent_autostart_is_not_turbo_only():
    source = (ROOT / "deploy/termux/phone-worker/start-phone-worker.sh").read_text(encoding="utf-8")
    integration = (ROOT / "cogs/musica/runtime_telefone/termux/integracao-worker.sh").read_text(encoding="utf-8")
    assert "ensure_music_agent_for_turbo_if_needed" not in source + integration
    assert "musica_ensure_agent_if_needed()" in integration
    companions = source.split("ensure_runtime_companions()", 1)[1].split("\n}\n", 1)[0]
    assert "musica_ensure_agent_if_needed" in companions
    assert "is_turbo_profile || return 0" not in integration.split("musica_ensure_agent_if_needed()", 1)[1].split("\n}\n", 1)[0]


def test_phone_worker_healthy_paths_supervise_music_agent_before_success():
    source = (ROOT / "deploy/termux/phone-worker/start-phone-worker.sh").read_text(encoding="utf-8")
    already_online = source.split('log "worker Termux já saudável; pid=$existing_pid"', 1)[0].rsplit("else", 1)[1]
    assert "ensure_runtime_companions" in already_online
    assert already_online.index("ensure_runtime_companions") < already_online.index("run_post_start_maintenance_async")

    just_started = source.split('if worker_healthy_for_pid "$child_pid"; then', 1)[1].split("\nfi", 1)[0]
    assert "ensure_runtime_companions" in just_started
    assert just_started.index("ensure_runtime_companions") < just_started.index("run_post_start_maintenance_async")


def test_phone_worker_maintenance_lock_recovers_orphaned_directory():
    source = (ROOT / "deploy/termux/phone-worker/start-phone-worker.sh").read_text(encoding="utf-8")
    acquire = source.split("acquire_maintenance_lock()", 1)[1].split("\n}\n", 1)[0]
    release = source.split("release_maintenance_lock()", 1)[1].split("\n}\n", 1)[0]
    assert 'owner_file="$MAINT_LOCK_DIR/owner.pid"' in acquire
    assert "printf '%s\\n' \"$BASHPID\"" in acquire
    assert 'maintenance_lock_owner_alive "$old_pid"' in acquire
    assert 'rm -rf "$MAINT_LOCK_DIR"' in acquire
    assert '"$owner" == "$BASHPID"' in release

def test_music_agent_supervisor_runs_agent_from_active_release():
    source = (ROOT / "cogs/musica/runtime_telefone/termux/iniciar-agente-musica.sh").read_text(encoding="utf-8")
    assert 'RUNTIME_DIR="${PHONE_WORKER_RELEASE_DIR:-$WORKER_DIR}"' in source
    assert 'AGENT_FILE="$RUNTIME_DIR/$AGENT_RELATIVE"' in source
    assert 'cd "$RUNTIME_DIR" || exit 1' in source
    assert 'exec "$PYTHON_BIN" -m "$AGENT_MODULE"' in source


def test_music_agent_supervisor_detects_old_release_with_same_version(tmp_path):
    source = (ROOT / "cogs/musica/runtime_telefone/termux/iniciar-agente-musica.sh").read_text(encoding="utf-8")
    function = "running_release_mismatch() {" + source.split("running_release_mismatch() {", 1)[1].split("\n}", 1)[0] + "\n}"
    old = tmp_path / "old"
    current = tmp_path / "current"
    old.mkdir()
    current.mkdir()
    proc_root = tmp_path / "proc"
    proc = proc_root / "123"
    proc.mkdir(parents=True)
    (proc / "cmdline").write_bytes(b"python\0-m\0cogs.musica.runtime_telefone.agente.servidor\0")
    (proc / "cwd").symlink_to(old)
    pid_file = tmp_path / "agent.pid"
    pid_file.write_text("123")
    common = (f"PID_FILE={shlex.quote(str(pid_file))}\n"
              f"MUSIC_AGENT_PROC_ROOT={shlex.quote(str(proc_root))}\n"
              "AGENT_MODULE=cogs.musica.runtime_telefone.agente.servidor\n")
    for release, should_restart in ((old, False), (current, True)):
        shell = common + f"RUNTIME_DIR={shlex.quote(str(release))}\n" + function + "\nrunning_release_mismatch\n"
        actual = subprocess.run(["bash", "-c", shell], check=False, capture_output=True)
        assert actual.returncode == (0 if should_restart else 1), actual.stderr


def test_phone_worker_autostart_prefers_active_release_music_supervisor():
    source = (ROOT / "deploy/termux/phone-worker/start-phone-worker.sh").read_text(encoding="utf-8")
    integration = (ROOT / "cogs/musica/runtime_telefone/termux/integracao-worker.sh").read_text(encoding="utf-8")
    assert "load_music_runtime_hooks()" in source
    assert "musica_active_agent_start_command()" in integration
    assert '$release/cogs/musica/runtime_telefone/termux/iniciar-agente-musica.sh' in integration
    assert 'PHONE_WORKER_RELEASE_DIR="$release"' in integration
    assert 'MUSIC_AGENT_ENV="$MUSIC_AGENT_ENV_FILE"' in integration


def test_phone_worker_music_autostart_keeps_supervisor_output_for_audit():
    integration = (ROOT / "cogs/musica/runtime_telefone/termux/integracao-worker.sh").read_text(encoding="utf-8")
    block = integration.split("musica_ensure_agent_if_needed()", 1)[1].split("\n}\n", 1)[0]
    assert '"$start_command" || rc=$?' in block
    assert '"$start_command" >/dev/null 2>&1' not in block
    assert 'rc=$rc' in block
    assert "return 0" in block


def test_phone_worker_music_dependency_bootstrap_is_profile_independent_and_lightweight():
    source = (ROOT / "cogs/musica/runtime_telefone/termux/integracao-worker.sh").read_text(encoding="utf-8")
    ytdlp = source.split("musica_ensure_ytdlp_deps_if_needed()", 1)[1].split("\n}\n", 1)[0]
    music_deps = source.split("musica_ensure_agent_deps_if_needed()", 1)[1].split("\n}\n", 1)[0]
    assert "is_turbo_profile || return 0" not in ytdlp
    assert "is_turbo_profile || return 0" not in music_deps
    assert '"yt-dlp" "yt_dlp" "yt-dlp" light' in ytdlp
    assert 'yt-dlp[default]' not in ytdlp + music_deps

def test_phone_worker_duplicate_detection_has_proc_cwd_fallback():
    source = (ROOT / "deploy/termux/phone-worker/start-phone-worker.sh").read_text(encoding="utf-8")
    block = source.split("pid_is_official_worker()", 1)[1].split("\n}\n", 1)[0]
    assert 'if [[ -n "$cwd" ]]' in block
    assert 'phone_worker.py --host' in block
    assert '/proc/<pid>/cwd' in block


def test_music_agent_tts_missing_provider_fails_before_ffmpeg_pipe():
    source = (ROOT / "cogs/musica/runtime_telefone/agente/tts.py").read_text(encoding="utf-8")
    block = source.split("async def _prepare_tts_source", 1)[1].split("\n    async def cmd_tts", 1)[0]
    assert "provider_module = {'gtts': 'gtts', 'edge': 'edge_tts'}.get(engine)" in block
    assert "provider TTS {engine} indisponível no Music Agent; envie áudio pré-sintetizado" in block
    assert block.index("importlib.import_module(provider_module)") < block.index("discord.FFmpegPCMAudio(reader, pipe=True")


def test_phone_worker_music_status_forwards_compact_guild_query():
    source = (ROOT / "cogs/musica/runtime_telefone/ponte_worker/proxy.py").read_text(encoding="utf-8")
    block = source.split("def proxy_music_agent", 1)[1]
    assert 'guild_id = int(body.get("guild_id") or 0)' in block
    assert '"compact": "1" if compact else "0"' in block
    assert 'known_revision = str(body.get("known_revision") or "").strip()' in block
    assert 'params["known_revision"] = known_revision' in block
    assert 'urllib.parse.urlencode' in block
    worker_source = (ROOT / "deploy/termux/phone-worker/phone_worker.py").read_text(encoding="utf-8")
    assert '_phone_worker_music_bridge_module("proxy").proxy_music_agent' in worker_source



def test_direct_seek_offset_is_not_counted_twice_in_reported_position(music, monkeypatch):
    async def scenario():
        agent = music.MusicAgent()
        gid = 31
        channel_id = 901
        track = music.AgentTrack(
            title="seeked",
            query="seeked",
            stream_url="https://media.example/audio",
            duration=195.0,
            start_offset_seconds=60.0,
        )
        st = music.GuildMusicState(
            guild_id=gid,
            voice_channel_id=channel_id,
            current=track,
            status="starting",
        )
        agent.states[gid] = st

        class VoiceClient:
            def __init__(self):
                self.channel = types.SimpleNamespace(id=channel_id)
                self.playing = False
                self.source = None
            def is_connected(self): return True
            def is_playing(self): return self.playing
            def is_paused(self): return False
            def play(self, source, after=None):
                self.source = source
                self.playing = True
            def stop(self): self.playing = False
            async def move_to(self, channel): self.channel = channel

        voice = VoiceClient()
        guild = types.SimpleNamespace(voice_client=voice)
        channel = types.SimpleNamespace(id=channel_id)

        async def resolve_channel(*args, **kwargs):
            return guild, channel
        async def no_sleep(_seconds):
            return None

        agent._loop = asyncio.get_running_loop()
        agent._resolve_guild_and_channel = resolve_channel
        agent._build_ffmpeg_source = lambda *args, **kwargs: object()
        async def prepared_pcm(*args): return object()
        agent._prepare_current_pcm = prepared_pcm
        agent._schedule_next_queue_prefetch = lambda *args, **kwargs: None
        monkeypatch.setattr(music.asyncio, "sleep", no_sleep)

        await agent._play_direct_voice(gid, track)
        position = st.public()["position_ms"]
        assert 59_000 <= position <= 61_500

    run(scenario())


def test_pause_freezes_position_and_resume_restarts_prefetch_clock(music, monkeypatch):
    async def scenario():
        agent = music.MusicAgent()
        gid = 32
        now = [110.0]
        monkeypatch.setattr(music.time, "monotonic", lambda: now[0])

        class Player:
            def __init__(self): self.paused = False
            def pause(self): self.paused = True
            def resume(self): self.paused = False

        st = music.GuildMusicState(
            guild_id=gid,
            current=music.AgentTrack(title="clock", query="clock", start_offset_seconds=10.0),
            status="playing",
            player=Player(),
            started_monotonic=100.0,
        )
        agent.states[gid] = st
        cancelled = []
        scheduled = []
        agent._cancel_prefetch_tasks = lambda value: cancelled.append(value) or 0
        agent._schedule_next_queue_prefetch = lambda value, **kwargs: scheduled.append((value, kwargs.get("reason")))

        await agent.cmd_pause({"guild_id": gid})
        assert st.public()["position_ms"] == 20_000
        now[0] = 210.0
        assert st.public()["position_ms"] == 20_000

        await agent.cmd_resume({"guild_id": gid})
        assert st.started_monotonic == 200.0
        assert st.public()["position_ms"] == 20_000
        now[0] = 215.0
        assert st.public()["position_ms"] == 25_000
        assert cancelled == [gid]
        assert scheduled == [(gid, "resume")]

    run(scenario())


def test_paused_music_keeps_tts_audible_without_resuming_track(music):
    async def scenario():
        agent = music.MusicAgent()
        gid = 320

        class MusicSource:
            reads = 0
            def read(self):
                self.reads += 1
                return b"\x01\x00" * 1920
            def cleanup(self): pass

        class Speech:
            def __init__(self): self.frames = [b"\x02\x00" * 1920, b""]
            def read(self): return self.frames.pop(0)
            def cleanup(self): pass

        music_source = MusicSource()
        mixer = music.AgentMixedAudioSource(
            loop=asyncio.get_running_loop(), music_source=music_source,
            music_volume=1.0, persistent=True,
        )

        class Voice:
            source = mixer
            def is_playing(self): return True
            def is_connected(self): return True
            def pause(self): raise AssertionError("a pausa não deve parar a thread de voz")
            def resume(self): raise AssertionError("o resume deve liberar apenas o ramo musical")

        st = music.GuildMusicState(
            guild_id=gid, current=music.AgentTrack(title="music", query="music"),
            status="playing", player=Voice(), started_monotonic=music.time.monotonic(),
        )
        agent.states[gid] = st
        await agent.cmd_pause({"guild_id": gid})
        assert mixer.music_paused and mixer.read() == bytes(3840)
        assert music_source.reads == 0

        done = mixer.add_tts(Speech())
        assert mixer.read() == b"\x02\x00" * 1920
        mixer.read()
        await asyncio.sleep(0)
        assert done.done() and done.exception() is None
        assert music_source.reads == 0 and st.paused

        await agent.cmd_resume({"guild_id": gid})
        assert not mixer.music_paused and mixer.read() == b"\x01\x00" * 1920
        assert music_source.reads == 1 and not st.paused
        mixer.cleanup()

    run(scenario())


def test_idle_mixer_waits_for_preparing_tts_and_reports_real_interruptions(music):
    async def scenario():
        class FinishedMusic:
            def read(self): return b""
            def cleanup(self): pass

        class Speech:
            def __init__(self, frames): self.frames = list(frames)
            def read(self): return self.frames.pop(0)
            def cleanup(self): pass

        mixer = music.AgentMixedAudioSource(
            loop=asyncio.get_running_loop(), music_source=FinishedMusic(),
            music_volume=0.55, persistent=True,
        )
        mixer.reserve_tts()
        mixer.finish_when_idle()
        assert mixer.read() == bytes(3840)  # faixa terminou durante a síntese
        done = mixer.add_tts(Speech([b"\x03\x00" * 1920, b""]))
        mixer.release_tts()
        assert mixer.read() == b"\x03\x00" * 1920
        mixer.read()
        await asyncio.sleep(0)
        assert done.done() and done.exception() is None
        assert mixer.read() == b""  # só encerra depois da fala

        interrupted = music.AgentMixedAudioSource(
            loop=asyncio.get_running_loop(), music_source=FinishedMusic(),
            music_volume=0.55, persistent=True,
        )
        incomplete = interrupted.add_tts(Speech([b"\x04\x00" * 1920, b""]))
        interrupted.cleanup()
        await asyncio.sleep(0)
        assert incomplete.done()
        assert "TTS interrompido" in str(incomplete.exception())

    run(scenario())


def test_seek_invalidates_prefetch_generation_before_restarting_player(music):
    async def scenario():
        agent = music.MusicAgent()
        gid = 33
        stopped = []
        cancelled = []

        class Player:
            def is_playing(self): return True
            def is_paused(self): return False
            def stop(self): stopped.append(True)

        track = music.AgentTrack(
            title="seek",
            query="seek",
            stream_url="https://media.example/audio",
            duration=180.0,
        )
        st = music.GuildMusicState(guild_id=gid, current=track, player=Player(), status="playing", playback_token=5)
        agent.states[gid] = st
        agent._cancel_prefetch_tasks = lambda value: cancelled.append(value) or 0
        async def fake_play(_gid, _track):
            return None
        agent._play_direct_voice = fake_play

        result = await agent.cmd_seek({"guild_id": gid, "position_seconds": 42})
        assert result["ok"] is True
        assert st.playback_token == 6
        assert st.current.start_offset_seconds == 42
        assert cancelled == [gid]
        assert stopped == [True]

    run(scenario())


def test_short_expected_track_end_is_not_misclassified_as_failure(music, monkeypatch):
    async def scenario():
        agent = music.MusicAgent()
        gid = 34
        st = music.GuildMusicState(
            guild_id=gid,
            current=music.AgentTrack(title="short", query="short", duration=1.0),
            status="playing",
            playback_token=9,
            started_monotonic=music.time.monotonic() - 1.0,
        )
        agent.states[gid] = st
        scheduled = []
        agent._schedule_idle_disconnect = lambda value: scheduled.append(value)

        await agent._direct_after(gid, None, 9)
        assert st.status == "idle"
        assert st.last_error == ""
        assert st.current is None
        assert scheduled == [gid]

    run(scenario())


def test_cmd_play_queues_metadata_without_resolving_when_already_playing(music):
    async def scenario():
        agent = music.MusicAgent()
        gid = 31
        st = music.GuildMusicState(
            guild_id=gid,
            status="playing",
            current=music.AgentTrack(title="current", query="current", stream_url="https://media.example/current"),
        )
        agent.states[gid] = st
        calls = []

        async def forbidden_resolve(*args, **kwargs):
            calls.append((args, kwargs))
            raise AssertionError("faixa enfileirada não deve resolver yt-dlp imediatamente")

        agent.resolve_track = forbidden_resolve
        agent._schedule_next_queue_prefetch = lambda *args, **kwargs: None
        result = await agent.cmd_play(
            {
                "guild_id": gid,
                "voice_channel_id": 900,
                "text_channel_id": 901,
                "query": "https://youtu.be/next",
                "track": {
                    "title": "next",
                    "webpage_url": "https://youtu.be/next",
                    "duration": 123,
                },
            }
        )

        assert result["ok"] is True
        assert result["queued"] is True
        assert calls == []
        assert len(st.queue) == 1
        assert st.queue[0].title == "next"
        assert st.queue[0].stream_url == ""
        assert result["track"]["title"] == "next"

    run(scenario())


def test_lazy_play_overlaps_voice_preconnect_with_stream_resolution(music):
    async def scenario():
        agent = music.MusicAgent()
        gid = 32
        st = music.GuildMusicState(guild_id=gid, voice_channel_id=902)
        st.queue = [music.AgentTrack(title="next", query="next")]
        agent.states[gid] = st
        voice_started = asyncio.Event()
        resolve_started = asyncio.Event()
        release = asyncio.Event()
        voice_client = object()
        seen_prepared = []

        async def ensure_voice(_guild_id):
            voice_started.set()
            await resolve_started.wait()
            await release.wait()
            return voice_client, False

        async def resolve(query, **kwargs):
            resolve_started.set()
            await voice_started.wait()
            await release.wait()
            return music.AgentTrack(title="next", query=query, stream_url="https://media.example/next")

        async def play_direct(_guild_id, track, *, prepared_voice=None):
            seen_prepared.append((track.stream_url, prepared_voice))

        agent._ensure_direct_voice_client = ensure_voice
        agent.resolve_track = resolve
        agent._play_direct_voice = play_direct

        task = asyncio.create_task(agent._play_next(gid))
        await asyncio.wait_for(voice_started.wait(), timeout=1.0)
        await asyncio.wait_for(resolve_started.wait(), timeout=1.0)
        assert not task.done()
        release.set()
        await task

        assert seen_prepared == [("https://media.example/next", (voice_client, False))]
        assert st.current is not None
        assert st.current.stream_url == "https://media.example/next"

    run(scenario())


def test_failed_lazy_resolve_discards_new_preconnected_voice(music):
    class VoiceClient:
        def __init__(self):
            self.disconnected = False
        def is_connected(self):
            return not self.disconnected
        async def disconnect(self, force=False):
            self.disconnected = True

    async def scenario():
        agent = music.MusicAgent()
        gid = 33
        st = music.GuildMusicState(guild_id=gid, voice_channel_id=903)
        st.queue = [music.AgentTrack(title="broken", query="broken")]
        agent.states[gid] = st
        voice_client = VoiceClient()
        voice_ready = asyncio.Event()

        async def ensure_voice(_guild_id):
            voice_ready.set()
            return voice_client, True

        async def resolve(*args, **kwargs):
            await voice_ready.wait()
            await asyncio.sleep(0)
            raise RuntimeError("resolve failed")

        agent._ensure_direct_voice_client = ensure_voice
        agent.resolve_track = resolve
        await agent._play_next(gid)

        assert st.status == "failed"
        assert voice_client.disconnected is True
        assert st.player is None

    run(scenario())


def test_stop_cancels_active_lazy_resolution_without_marking_failure(music):
    async def scenario():
        agent = music.MusicAgent()
        gid = 34
        st = music.GuildMusicState(guild_id=gid)
        st.queue = [music.AgentTrack(title="pending", query="pending")]
        agent.states[gid] = st
        entered = asyncio.Event()
        cancelled = asyncio.Event()

        async def resolve(*args, **kwargs):
            entered.set()
            try:
                await asyncio.sleep(999)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        agent.resolve_track = resolve
        play_task = asyncio.create_task(agent._play_next(gid))
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        assert gid in agent._active_resolve_tasks

        result = await agent.cmd_stop({"guild_id": gid})
        await play_task

        assert result["ok"] is True
        assert cancelled.is_set()
        assert gid not in agent._active_resolve_tasks
        assert st.status == "idle"
        assert st.current is None
        assert st.queue == []

    run(scenario())


def test_mixer_records_first_frame_timestamp(music):
    class Source:
        def __init__(self):
            self.frames = [b"\x01\x00" * 1920, b""]
        def read(self):
            return self.frames.pop(0)
        def cleanup(self):
            return None

    async def scenario():
        mixer = music.AgentMixedAudioSource(
            loop=asyncio.get_running_loop(),
            music_source=Source(),
            music_volume=1.0,
        )
        assert mixer.first_frame_ms is None
        assert mixer.first_frame_monotonic is None
        frame = mixer.read()
        assert frame
        assert mixer.first_frame_ms is not None
        assert mixer.first_frame_ms >= 0.0
        assert mixer.first_frame_monotonic is not None

    run(scenario())


def test_direct_confirmation_returns_immediately_after_first_frame(music, monkeypatch):
    class VoiceClient:
        def is_connected(self): return True
        def is_playing(self): return True
        def is_paused(self): return False

    class Source:
        first_frame_ms = 4.0

    async def scenario():
        agent = music.MusicAgent()
        sleeps = []

        async def fake_sleep(delay):
            sleeps.append(delay)

        monkeypatch.setattr(music.asyncio, "sleep", fake_sleep)
        elapsed = await agent._confirm_direct_playback(VoiceClient(), Source(), max_delay=0.35)
        assert elapsed >= 0.0
        assert sleeps == []

    run(scenario())


def test_stream_recovery_reresolves_and_resumes_near_last_position(music):
    async def scenario():
        agent = music.MusicAgent()
        gid = 41
        agent.stream_recovery_enabled = True
        agent.stream_recovery_max_attempts = 1
        agent.stream_recovery_backtrack_seconds = 0.35
        original = music.AgentTrack(
            title="recover",
            query="https://youtu.be/recover",
            webpage_url="https://youtu.be/recover",
            stream_url="https://expired.example/audio",
            duration=180.0,
            start_offset_seconds=30.0,
        )
        st = music.GuildMusicState(
            guild_id=gid,
            voice_channel_id=900,
            text_channel_id=901,
            current=original,
            status="playing",
        )
        agent.states[gid] = st
        resolved = []
        played = []

        async def fake_resolve(query, *, track_meta, body, priority=0):
            resolved.append((query, body["position_seconds"], priority))
            return music.AgentTrack(
                title="recover",
                query=query,
                webpage_url="https://youtu.be/recover",
                stream_url="https://fresh.example/audio",
                duration=180.0,
            )

        async def fake_play(value, track, **kwargs):
            played.append((value, track.stream_url, track.start_offset_seconds, track.stream_recovery_attempts))

        agent.resolve_track = fake_resolve
        agent._play_direct_voice = fake_play
        assert await agent._recover_current_stream(gid, played_for=10.0, reason="test") is True
        assert resolved == [("https://youtu.be/recover", pytest.approx(39.65), -20)]
        assert played == [(gid, "https://fresh.example/audio", pytest.approx(39.65), 1)]
        assert st.current is not None
        assert st.current.stream_recovery_attempts == 1
        assert st.current.start_offset_seconds == pytest.approx(39.65)

        # Uma segunda falha na mesma execução não pode criar retry infinito.
        assert await agent._recover_current_stream(gid, played_for=5.0, reason="again") is False
        assert len(resolved) == 1

    run(scenario())


def test_direct_after_error_recovers_before_advancing_queue(music):
    async def scenario():
        agent = music.MusicAgent()
        gid = 42
        token = 7
        st = music.GuildMusicState(
            guild_id=gid,
            current=music.AgentTrack(title="current", query="current", duration=200.0),
            queue=[music.AgentTrack(title="next", query="next")],
            status="playing",
            playback_token=token,
            started_monotonic=music.time.monotonic() - 12.0,
        )
        agent.states[gid] = st
        recovered = []
        advanced = []

        async def fake_recover(value, *, played_for, reason):
            recovered.append((value, played_for, reason))
            return True

        async def forbidden_next(value, **kwargs):
            advanced.append(value)

        agent._recover_current_stream = fake_recover
        agent._play_next = forbidden_next
        await agent._direct_after(gid, RuntimeError("ffmpeg died"), token)
        assert len(recovered) == 1
        assert recovered[0][0] == gid
        assert recovered[0][1] >= 11.0
        assert recovered[0][2] == "direct_after_error"
        assert advanced == []
        assert st.current.title == "current"
        assert [item.title for item in st.queue] == ["next"]

    run(scenario())


def test_direct_early_end_recovers_before_marking_failed(music):
    async def scenario():
        agent = music.MusicAgent()
        gid = 43
        token = 9
        st = music.GuildMusicState(
            guild_id=gid,
            current=music.AgentTrack(title="current", query="current", duration=180.0),
            status="playing",
            playback_token=token,
            started_monotonic=music.time.monotonic() - 0.8,
        )
        agent.states[gid] = st
        reasons = []

        async def fake_recover(value, *, played_for, reason):
            reasons.append(reason)
            return True

        agent._recover_current_stream = fake_recover
        await agent._direct_after(gid, None, token)
        assert reasons == ["direct_after_early_end"]
        assert st.status != "failed"
        assert st.current is not None

    run(scenario())


def test_stream_recovery_counter_is_internal_not_public_contract(music):
    track = music.AgentTrack(title="x", query="x", stream_recovery_attempts=1)
    assert "stream_recovery_attempts" not in track.public()


def test_stale_prefetched_stream_is_reresolved_before_play(music, monkeypatch):
    async def scenario():
        agent = music.MusicAgent()
        gid = 44
        now = [300.0]
        monkeypatch.setattr(music.time, "monotonic", lambda: now[0])
        agent.stream_refresh_before_play_seconds = 120.0
        stale = music.AgentTrack(
            title="stale",
            query="https://youtu.be/stale",
            webpage_url="https://youtu.be/stale",
            stream_url="https://old.example/audio",
            duration=180.0,
            stream_resolved_monotonic=100.0,
        )
        st = music.GuildMusicState(guild_id=gid, queue=[stale], status="idle")
        agent.states[gid] = st
        resolved_calls = []
        played = []

        async def fake_resolve(query, *, track_meta, body, priority=0):
            resolved_calls.append((query, track_meta.get("title")))
            return music.AgentTrack(
                title="stale",
                query=query,
                webpage_url="https://youtu.be/stale",
                stream_url="https://fresh.example/audio",
                duration=180.0,
                stream_resolved_monotonic=300.0,
            )

        async def fake_play(value, track, **kwargs):
            played.append(track.stream_url)

        agent.resolve_track = fake_resolve
        agent._play_direct_voice = fake_play
        agent._should_use_direct_voice = lambda track: True
        await agent._play_next(gid)
        assert resolved_calls == [("https://youtu.be/stale", "stale")]
        assert played == ["https://fresh.example/audio"]
        assert st.current is not None
        assert st.current.stream_url == "https://fresh.example/audio"

    run(scenario())


def test_direct_start_confirmation_cannot_overwrite_callback_transition(music):
    async def scenario():
        agent = music.MusicAgent()
        gid = 45
        channel_id = 904
        track = music.AgentTrack(title="race", query="race", stream_url="https://media.example/race")
        st = music.GuildMusicState(guild_id=gid, voice_channel_id=channel_id, current=track)
        agent.states[gid] = st

        class Voice:
            def __init__(self):
                self.channel = types.SimpleNamespace(id=channel_id)
                self.playing = False
            def is_connected(self): return True
            def is_playing(self): return self.playing
            def is_paused(self): return False
            def stop(self): self.playing = False
            def play(self, source, after=None): self.playing = True

        voice = Voice()
        agent._build_ffmpeg_source = lambda *args, **kwargs: object()
        async def prepared_pcm(*args): return object()
        agent._prepare_current_pcm = prepared_pcm

        async def superseded_confirm(*args, **kwargs):
            st.playback_token += 1
            st.status = "preparing"
            raise RuntimeError("old startup lost the race")

        agent._confirm_direct_playback = superseded_confirm
        await agent._play_direct_voice(gid, track, prepared_voice=(voice, False))
        assert st.status == "preparing"
        assert st.playback_token == 2

    run(scenario())


def test_discord_first_pcm_failure_refreshes_signed_url_once(music, monkeypatch):
    async def scenario():
        agent = music.MusicAgent()
        gid, channel_id = 123, 9
        old_url = "https://cdn.discordapp.com/attachments/456/10/voice.ogg?ex=ffffffff&hm=old"
        new_url = old_url.replace("hm=old", "hm=new")
        ref = {"guild_id": gid, "channel_id": 456, "message_id": 789, "attachment_id": 10}
        track = music.AgentTrack(title="voz", duration=5.0, stream_url=old_url, attachment_ref=ref,
                                 audio_stream_index=0, audio_codec="opus", stream_resolved_monotonic=music.time.monotonic())
        st = music.GuildMusicState(guild_id=gid, voice_channel_id=channel_id, current=track)
        agent.states[gid] = st
        attempts = []
        requests = []

        class Voice:
            channel = types.SimpleNamespace(id=channel_id)
            source = None
            def is_connected(self): return True
            def is_playing(self): return self.source is not None
            def is_paused(self): return False
            def play(self, source, after=None, **_kwargs): self.source = source
            def stop(self): self.source = None

        class Source:
            def is_opus(self): return False
            def cleanup(self): pass

        async def prepare(_guild_id, selected, _token):
            attempts.append(selected.stream_url)
            if len(attempts) == 1:
                raise RuntimeError("FFmpeg encerrou sem produzir áudio")
            return Source()

        async def fetch(_client, reference):
            requests.append(reference)
            return {"url": new_url}

        agent._prepare_current_pcm = prepare
        agent._build_ffmpeg_source = lambda *_args, **_kwargs: Source()
        async def confirm(*_args, **_kwargs): return 0.01
        async def refresh_presence(*_args, **_kwargs): return None
        agent._confirm_direct_playback = confirm
        agent._refresh_voice_presence_policy = refresh_presence
        playback = sys.modules["cogs.musica.runtime_telefone.agente.reproducao"]
        monkeypatch.setattr(playback, "fetch_discord_attachment", fetch)
        await agent._play_direct_voice(gid, track, prepared_voice=(Voice(), False))
        assert attempts == [old_url, new_url]
        assert requests == [ref]
        assert track.stream_url == new_url and st.status == "playing"

    run(scenario())


def test_maintenance_prunes_only_expired_idle_state_and_caches(music):
    agent = music.MusicAgent()
    agent.maintenance_interval_seconds = 0.0
    agent.state_idle_ttl_seconds = 10.0
    now_wall = music.time.time()
    now_mono = music.time.monotonic()

    stale = music.GuildMusicState(guild_id=101, status="idle", updated_at=now_wall - 100.0)
    active = music.GuildMusicState(
        guild_id=102,
        status="playing",
        current=music.AgentTrack(title="active", query="active"),
        updated_at=now_wall - 100.0,
    )
    agent.states = {101: stale, 102: active}
    agent.metadata_cache_ttl = 10.0
    agent.stream_cache_ttl = 10.0
    agent._metadata_cache = {"old": (now_mono - 100.0, {"title": "old"}), "new": (now_mono, {"title": "new"})}
    agent._resolve_cache = {"old": (now_mono - 100.0, {"stream_url": "old"}), "new": (now_mono, {"stream_url": "new"})}

    agent._maybe_run_maintenance()

    assert 101 not in agent.states
    assert agent.states.get(102) is active
    assert set(agent._metadata_cache) == {"new"}
    assert set(agent._resolve_cache) == {"new"}


def test_maintenance_preserves_idle_state_with_background_work(music):
    async def scenario():
        agent = music.MusicAgent()
        agent.maintenance_interval_seconds = 0.0
        agent.state_idle_ttl_seconds = 10.0
        gid = 103
        state = music.GuildMusicState(guild_id=gid, status="idle", updated_at=music.time.time() - 100.0)
        agent.states[gid] = state
        task = asyncio.create_task(asyncio.sleep(999))
        agent._prefetch_tasks[f"{gid}:candidate"] = task
        try:
            agent._maybe_run_maintenance()
            assert agent.states.get(gid) is state
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    run(scenario())


def test_mixer_linear_volume_keeps_fast_path_without_soft_limiter(music):
    class Source:
        def __init__(self):
            self.frames = [b"\x01\x00" * 1920, b""]
        def read(self):
            return self.frames.pop(0)
        def cleanup(self):
            return None

    class FastAudio:
        def __init__(self):
            self.mul_calls = []
        def mul(self, frame, width, volume):
            self.mul_calls.append((len(frame), width, volume))
            return b"z" * len(frame)

    async def scenario():
        mixer = music.AgentMixedAudioSource(
            loop=asyncio.get_running_loop(),
            music_source=Source(),
            music_volume=0.8,
        )
        fast = FastAudio()
        mixer._audioop_module = fast
        mixer._scale_boosted_frame = lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("limiter não pode entrar no caminho <=100%")
        )
        assert mixer.read() == b"z" * 3840
        assert fast.mul_calls == [(3840, 2, 0.8)]

    run(scenario())


def test_mixer_boost_soft_limits_only_peak_region(music):
    from array import array

    class Source:
        def read(self):
            return b""
        def cleanup(self):
            return None

    async def scenario():
        mixer = music.AgentMixedAudioSource(
            loop=asyncio.get_running_loop(),
            music_source=Source(),
            music_volume=1.5,
        )
        raw = array("h", [1000, -1000, 20000, -20000, 30000, -30000]).tobytes()
        out = array("h")
        out.frombytes(mixer._scale_frame(raw, 1.5))

        # Sinais com folga continuam lineares mesmo em boost.
        assert out[0] == 1500
        assert out[1] == -1500
        assert out[2] == 30000
        assert out[3] == -30000
        # Picos que clipariam em 45k são comprimidos, não achatados em 32767.
        assert 30000 < out[4] < 32767
        assert -32767 < out[5] < -30000
        assert out[4] == -out[5]

    run(scenario())


def test_music_agent_volume_is_hard_capped_at_public_150_percent(music):
    class Source:
        def __init__(self):
            self.values = []
        def set_music_volume(self, value):
            self.values.append(value)

    class Player:
        def __init__(self):
            self.source = Source()

    async def scenario():
        agent = music.MusicAgent()
        gid = 991
        st = music.GuildMusicState(guild_id=gid)
        st.player = Player()
        agent.states[gid] = st

        result = await agent.cmd_volume({"guild_id": gid, "volume": 999})

        assert result["volume"] == 150
        assert result["normal_volume"] == 150
        assert st.volume_percent == 150
        assert st.normal_volume_percent == 150
        assert st.player.source.values == [1.5]

    run(scenario())


def test_mixer_constructor_caps_direct_boost_at_150_percent(music):
    class Source:
        def read(self):
            return b""
        def cleanup(self):
            return None

    async def scenario():
        mixer = music.AgentMixedAudioSource(
            loop=asyncio.get_running_loop(),
            music_source=Source(),
            music_volume=9.0,
        )
        assert mixer.normal_music_volume == 1.5
        mixer.set_music_volume(8.0)
        assert mixer.normal_music_volume == 1.5

    run(scenario())


def test_selection_prefetch_idle_usa_prioridade_alta_e_apenas_top1(music):
    async def scenario():
        agent = music.MusicAgent()
        captured = []

        async def fake_prefetch(body, track_meta, query, cache_key):
            captured.append((dict(body), dict(track_meta), query, cache_key))

        agent._prefetch_track = fake_prefetch
        result = await agent.cmd_prefetch({
            "guild_id": 501,
            "prefetch_kind": "selection",
            "limit": 3,
            "tracks": [
                {"title": "A", "webpage_url": "https://youtube.test/a"},
                {"title": "B", "webpage_url": "https://youtube.test/b"},
                {"title": "C", "webpage_url": "https://youtube.test/c"},
            ],
        })
        await asyncio.sleep(0)
        assert result["accepted"] == 1
        assert len(captured) == 1
        body, track_meta, _, _ = captured[0]
        assert track_meta["title"] == "A"
        assert body["_prefetch_priority"] == agent.selection_prefetch_idle_priority
        assert body["prefetch_kind"] == "selection"

    run(scenario())


def test_selection_prefetch_com_musica_ativa_fica_em_background(music):
    async def scenario():
        agent = music.MusicAgent()
        gid = 502
        agent.states[gid] = music.GuildMusicState(
            guild_id=gid,
            current=music.AgentTrack(title="Atual", query="atual"),
            status="playing",
        )
        captured = []

        async def fake_prefetch(body, track_meta, query, cache_key):
            captured.append(dict(body))

        agent._prefetch_track = fake_prefetch
        result = await agent.cmd_prefetch({
            "guild_id": gid,
            "prefetch_kind": "selection",
            "limit": 3,
            "tracks": [{"title": "A", "webpage_url": "https://youtube.test/a"}],
        })
        await asyncio.sleep(0)
        assert result["accepted"] == 1
        assert captured[0]["_prefetch_priority"] == agent.selection_prefetch_active_priority
        assert agent.selection_prefetch_active_priority > agent.selection_prefetch_idle_priority

    run(scenario())


def test_resolve_guild_waits_for_gateway_cache_instead_of_failing_first_play(music, monkeypatch):
    async def scenario():
        agent = music.MusicAgent()
        guild_id = 927002914449424404
        channel_id = 1483224890398998659
        channel = types.SimpleNamespace(id=channel_id)

        class Guild:
            voice_client = None

            def get_channel(self, value):
                return channel if int(value) == channel_id else None

        guild = Guild()

        class Client:
            def __init__(self):
                self.calls = 0

            def is_ready(self):
                return True

            def get_guild(self, value):
                assert int(value) == guild_id
                self.calls += 1
                return guild if self.calls >= 3 else None

            def get_channel(self, _value):
                return None

        client = Client()
        agent.client = client

        async def fast_sleep(_seconds):
            return None

        monkeypatch.setenv("MUSIC_AGENT_GUILD_CACHE_WAIT_SECONDS", "1.0")
        monkeypatch.setenv("MUSIC_AGENT_GUILD_CACHE_POLL_SECONDS", "0.02")
        monkeypatch.setattr(music.asyncio, "sleep", fast_sleep)

        resolved_guild, resolved_channel = await agent._resolve_guild_and_channel(guild_id, channel_id)
        assert resolved_guild is guild
        assert resolved_channel is channel
        assert client.calls == 3

    run(scenario())


def test_command_id_dedup_ttl_cobre_janela_maxima_de_reenvio(music, monkeypatch):
    monkeypatch.setenv("MUSIC_AGENT_COMMAND_DEDUP_TTL_SECONDS", "10")
    agent = music.MusicAgent()
    assert agent.command_dedup_ttl_seconds >= 360.0


def test_command_id_deduplica_retry_de_playback(music):
    async def scenario():
        agent = music.MusicAgent()
        chamadas = []

        async def pause(body):
            chamadas.append(dict(body))
            return {"ok": True, "state": {"status": "paused"}}

        agent.cmd_pause = pause
        body = {"action": "pause", "guild_id": 321, "command_id": "retry-same-command"}
        first = await agent.dispatch(dict(body))
        second = await agent.dispatch(dict(body))

        assert len(chamadas) == 1
        assert first["ok"] is True
        assert second["ok"] is True
        assert second["deduplicated"] is True

    run(scenario())


def test_tts_interrompido_apos_primeiro_frame_nao_reinicia_com_o_mesmo_comando(music):
    async def scenario():
        agent = music.MusicAgent()
        track = types.SimpleNamespace(read=lambda: b"\x01\x00" * 1920, cleanup=lambda: None)
        mixer = music.AgentMixedAudioSource(
            loop=asyncio.get_running_loop(), music_source=track, music_volume=1.0, persistent=True,
        )
        agent.states[7] = music.GuildMusicState(
            guild_id=7, current=music.AgentTrack(title="música", query="música"),
            player=types.SimpleNamespace(source=mixer), status="playing",
        )
        starts = []

        async def prepare(body, target, *, started):
            starts.append(body["command_id"])
            speech = types.SimpleNamespace(read=lambda: b"\x02\x00" * 1920, cleanup=lambda: None)
            return music._TimedTTSSource(speech, started=started), "gtts"

        agent._prepare_tts_source = prepare
        body = {"action": "tts", "guild_id": 7, "command_id": "long", "tts_request_id": "utterance"}
        first = asyncio.create_task(agent.dispatch(dict(body)))
        await asyncio.sleep(0)
        assert mixer.has_tts()
        mixer.read()
        duplicate = asyncio.create_task(agent.dispatch(dict(body)))
        await asyncio.sleep(0)
        # Simula o vencimento do prazo com a segunda chamada já aguardando.
        mixer._overlays[0]["future"].set_exception(asyncio.TimeoutError())
        result, cached = await asyncio.wait_for(asyncio.gather(first, duplicate), 1)
        assert result["ok"] is False and result["partial_playback"]
        assert result["first_frame_observed"] and cached["deduplicated"]
        assert cached["ok"] is False and starts == ["long"]
        assert not mixer.has_pending_tts() and mixer.music_source is track
        assert mixer.read() and mixer.last_read_had_music
        mixer.cleanup()

    run(scenario())


def test_command_id_concorrente_espera_primeira_execucao(music):
    async def scenario():
        agent = music.MusicAgent()
        entrou = asyncio.Event()
        liberar = asyncio.Event()
        chamadas = 0

        async def pause(body):
            nonlocal chamadas
            chamadas += 1
            entrou.set()
            await liberar.wait()
            return {"ok": True, "state": {"status": "paused"}}

        agent.cmd_pause = pause
        body = {"action": "pause", "guild_id": 654, "command_id": "retry-concurrent"}
        first = asyncio.create_task(agent.dispatch(dict(body)))
        await entrou.wait()
        second = asyncio.create_task(agent.dispatch(dict(body)))
        await asyncio.sleep(0)
        assert chamadas == 1
        liberar.set()
        one, two = await asyncio.gather(first, second)
        assert chamadas == 1
        assert one["ok"] is True
        assert two["deduplicated"] is True

    run(scenario())


def _virtual_cursor(offset=25, *, exhausted=False):
    return {
        "provider": "spotify_public",
        "source_url": "https://open.spotify.com/playlist/test",
        "title": "Playlist Grande",
        "resource_type": "playlist",
        "resource_id": "test",
        "next_offset": offset,
        "total_tracks": None,
        "exhausted": exhausted,
    }


def _virtual_marker(music, agent, *, offset=25):
    cursor = _virtual_cursor(offset)
    return agent._agent_track_from_metadata(
        {
            "title": "Playlist Grande",
            "webpage_url": cursor["source_url"],
            "source": "playlist-virtual",
            "virtual_playlist_cursor": cursor,
            "requester_id": 7,
            "requester_name": "Core",
        },
        body={"requester_id": 7, "requester_name": "Core"},
        fallback_query="",
    )


def test_virtual_playlist_marker_is_not_resolved_as_audio(music):
    agent = music.MusicAgent()
    marker = _virtual_marker(music, agent)

    assert marker.is_virtual_playlist_marker is True
    assert marker.query == ""
    assert marker.transport_hint == "playlist-cursor"
    assert marker.virtual_playlist_cursor["next_offset"] == 25

    gid = 801
    st = music.GuildMusicState(guild_id=gid, queue=[marker], status="playing")
    agent.states[gid] = st
    agent.prefetch_enabled = True
    agent._query_from_track_meta = lambda *a, **k: (_ for _ in ()).throw(AssertionError("marker não pode ser resolvido"))
    agent._schedule_next_queue_prefetch(gid)
    assert agent._prefetch_tasks == {}


def test_virtual_playlist_public_state_hides_marker_and_preserves_logical_order(music):
    agent = music.MusicAgent()
    marker = _virtual_marker(music, agent)
    st = music.GuildMusicState(
        guild_id=802,
        queue=[
            music.AgentTrack(title="Antes", query="antes"),
            marker,
            music.AgentTrack(title="Manual depois", query="manual"),
        ],
    )

    public = st.public()
    assert public["queue_size"] == 2
    assert [item["title"] for item in public["queue"]] == ["Antes"]
    assert public["virtual_playlist"]["materialized_before"] == 1
    assert public["virtual_playlist"]["cursor"]["next_offset"] == 25


def test_playlist_refill_replaces_marker_atomically_and_keeps_later_queue(music):
    async def scenario():
        agent = music.MusicAgent()
        gid = 803
        marker = _virtual_marker(music, agent, offset=25)
        st = music.GuildMusicState(
            guild_id=gid,
            status="playing",
            current=music.AgentTrack(title="Atual", query="atual"),
            queue=[
                music.AgentTrack(title="Antes", query="antes"),
                marker,
                music.AgentTrack(title="Manual depois", query="manual"),
            ],
        )
        agent.states[gid] = st
        agent._schedule_next_queue_prefetch = lambda *a, **k: None

        result = await agent.cmd_playlist_refill(
            {
                "guild_id": gid,
                "expected_cursor": _virtual_cursor(25),
                "next_cursor": _virtual_cursor(27),
                "tracks": [
                    {"title": "Faixa 26", "query": "ytsearch1:faixa 26"},
                    {"title": "Faixa 27", "query": "ytsearch1:faixa 27"},
                ],
                "requester_id": 7,
                "requester_name": "Core",
            }
        )

        assert result["ok"] is True and result["ignored"] is False and result["added"] == 2
        assert [item.title for item in st.queue] == [
            "Antes",
            "Faixa 26",
            "Faixa 27",
            "Playlist Grande",
            "Manual depois",
        ]
        assert st.queue[3].is_virtual_playlist_marker is True
        assert st.queue[3].virtual_playlist_cursor["next_offset"] == 27

    run(scenario())


def test_playlist_refill_ignores_stale_cursor_without_duplicate_insertion(music):
    async def scenario():
        agent = music.MusicAgent()
        gid = 804
        marker = _virtual_marker(music, agent, offset=50)
        st = music.GuildMusicState(guild_id=gid, status="playing", queue=[marker])
        agent.states[gid] = st

        result = await agent.cmd_playlist_refill(
            {
                "guild_id": gid,
                "expected_cursor": _virtual_cursor(25),
                "next_cursor": _virtual_cursor(50),
                "tracks": [{"title": "Duplicada", "query": "ytsearch1:duplicada"}],
            }
        )

        assert result["ok"] is True and result["ignored"] is True and result["added"] == 0
        assert st.queue == [marker]

    run(scenario())


def test_play_next_waits_on_virtual_cursor_without_ending_session(music):
    async def scenario():
        agent = music.MusicAgent()
        gid = 805
        marker = _virtual_marker(music, agent)
        current = music.AgentTrack(title="Última materializada", query="ultima")
        st = music.GuildMusicState(guild_id=gid, current=current, queue=[marker], status="playing")
        agent.states[gid] = st
        idle_calls = []
        agent._schedule_idle_disconnect = lambda guild_id: idle_calls.append(guild_id)

        await agent._play_next(gid)

        assert st.current is None
        assert st.queue == [marker]
        assert st.status == "queued"
        assert st.last_event == "playlist_refill_needed"
        assert [item.title for item in st.history] == ["Última materializada"]
        assert idle_calls == []

    run(scenario())


def test_shuffle_virtual_com_um_item_pronto_nao_atravessa_marker(music):
    async def scenario():
        agent = music.MusicAgent()
        gid = 806
        marker = _virtual_marker(music, agent)
        before = music.AgentTrack(title="Antes", query="antes")
        after = music.AgentTrack(title="Depois", query="depois")
        st = music.GuildMusicState(guild_id=gid, queue=[before, marker, after])
        agent.states[gid] = st

        result = await agent.cmd_shuffle({"guild_id": gid})

        assert result["ok"] is True
        assert result["shuffled"] is True
        assert st.queue == [before, marker, after]
        assert st.virtual_shuffle_active is True

    run(scenario())


def test_failed_playlist_track_is_skipped_without_entering_history(music):
    async def scenario():
        agent = music.MusicAgent()
        gid = 1601
        st = music.GuildMusicState(guild_id=gid, voice_channel_id=0, text_channel_id=20)
        bad = music.AgentTrack(title="quebrada", query="ytsearch1:quebrada")
        good = music.AgentTrack(title="boa", query="ytsearch1:boa")
        st.queue = [bad, good]
        agent.states[gid] = st
        events = []

        async def resolve(query, **kwargs):
            if "quebrada" in query:
                raise RuntimeError("não encontrei fonte tocável")
            return music.AgentTrack(title="boa", query=query, stream_url="https://audio.example/boa.opus")

        async def play_direct(guild_id, track, **kwargs):
            events.append(("played", track.title))

        agent.resolve_track = resolve
        agent._play_direct_voice = play_direct
        agent._should_use_direct_voice = lambda track: True
        agent.log = lambda event, **fields: events.append((event, fields.get("title", "")))

        await agent._play_next(gid)

        assert st.current is not None
        assert st.current.title == "boa"
        assert st.history == []
        assert not st.queue
        assert ("track_failed_skipped", "quebrada") in events
        assert ("played", "boa") in events

    run(scenario())


def test_playlist_refill_defensively_caps_materialized_batch(music, monkeypatch):
    async def scenario():
        monkeypatch.setenv("MUSIC_AGENT_PLAYLIST_REFILL_MAX_ITEMS", "2")
        agent = music.MusicAgent()
        gid = 1602
        cursor = {
            "provider": "spotify_public",
            "source_url": "https://open.spotify.com/playlist/abc1234567890123",
            "title": "Grande",
            "resource_type": "playlist",
            "resource_id": "abc1234567890123",
            "next_offset": 25,
            "total_tracks": None,
            "exhausted": False,
        }
        marker = music.AgentTrack(
            title="Grande",
            source="playlist-virtual",
            transport_hint="playlist-cursor",
            virtual_playlist_cursor=dict(cursor),
        )
        st = music.GuildMusicState(guild_id=gid)
        st.current = music.AgentTrack(title="tocando", stream_url="https://audio.example/current")
        st.status = "playing"
        st.queue = [marker]
        agent.states[gid] = st
        agent.log = lambda *args, **kwargs: None

        tracks = [
            {"title": f"faixa {index}", "query": f"ytsearch1:faixa {index}"}
            for index in range(5)
        ]
        next_cursor = dict(cursor)
        next_cursor["next_offset"] = 30

        result = await agent.cmd_playlist_refill({
            "guild_id": gid,
            "tracks": tracks,
            "expected_cursor": cursor,
            "next_cursor": next_cursor,
        })

        assert result["added"] == 2
        assert [item.title for item in st.queue[:2]] == ["faixa 0", "faixa 1"]
        assert st.queue[2].is_virtual_playlist_marker

    run(scenario())


def test_failed_startup_track_advances_to_virtual_playlist_marker(music):
    async def scenario():
        agent = music.MusicAgent()
        gid = 1603
        cursor = {
            "provider": "spotify_public",
            "source_url": "https://open.spotify.com/playlist/abc1234567890123",
            "next_offset": 1,
            "exhausted": False,
        }
        bad = music.AgentTrack(title="quebrada", query="ytsearch1:quebrada")
        marker = music.AgentTrack(
            title="Playlist",
            source="playlist-virtual",
            transport_hint="playlist-cursor",
            virtual_playlist_cursor=cursor,
        )
        st = music.GuildMusicState(guild_id=gid, voice_channel_id=0)
        st.queue = [bad, marker]
        agent.states[gid] = st
        events = []

        async def resolve(*args, **kwargs):
            raise RuntimeError("indisponível")

        agent.resolve_track = resolve
        agent.log = lambda event, **fields: events.append(event)

        await agent._play_next(gid)

        assert st.current is None
        assert st.status == "queued"
        assert st.last_event == "playlist_refill_needed"
        assert st.queue == [marker]
        assert "track_failed_skipped" in events
        assert "playlist_refill_needed" in events

    run(scenario())


def test_playlist_track_key_prefers_query_over_shared_collection_url(music):
    agent = music.MusicAgent()
    playlist = "https://open.spotify.com/playlist/shared"
    juliet = music.AgentTrack(
        title="Cavetown - Juliet",
        query="ytsearch1:Cavetown - Juliet official audio",
        webpage_url="",
        original_url=playlist,
    )
    home = music.AgentTrack(
        title="Cavetown - Home",
        query="ytsearch1:Cavetown - Home official audio",
        webpage_url="",
        original_url=playlist,
    )
    assert agent._track_key(juliet) != agent._track_key(home)


def test_skip_rejects_prefetched_stream_reused_from_previous_playlist_item(music):
    async def scenario():
        agent = music.MusicAgent()
        gid = 2201
        playlist = "https://open.spotify.com/playlist/shared"
        previous = music.AgentTrack(
            title="Cavetown - Juliet",
            query="ytsearch1:Cavetown - Juliet official audio",
            webpage_url="https://www.youtube.com/watch?v=juliet",
            original_url=playlist,
            stream_url="https://rr.example/SAME",
        )
        nxt = music.AgentTrack(
            title="Cavetown - Home",
            query="ytsearch1:Cavetown - Home official audio",
            webpage_url="https://www.youtube.com/watch?v=home",
            original_url=playlist,
            stream_url="https://rr.example/SAME",
            transport_hint="direct-cache",
        )
        st = music.GuildMusicState(guild_id=gid, current=previous, queue=[nxt], status="playing")
        agent.states[gid] = st
        agent._cancel_prefetch_tasks = lambda *args, **kwargs: 0
        agent._cancel_active_resolve = lambda *args, **kwargs: False
        seen = []

        async def stop_player(_player, *, disconnect=False):
            return None

        async def play_next(guild_id, *, preserve_current_to_history=True):
            item = agent.states[guild_id].queue.pop(0)
            seen.append(item)
            agent.states[guild_id].current = item

        agent._stop_player_instance = stop_player
        agent._play_next = play_next
        await agent.cmd_skip({"guild_id": gid})

        assert len(seen) == 1
        assert seen[0].title == "Cavetown - Home"
        assert seen[0].stream_url == ""
        assert seen[0].transport_hint == "metadata-lazy"

    run(scenario())


def test_skip_preserva_prefetch_da_proxima_faixa_em_andamento(music):
    async def scenario():
        agent = music.MusicAgent()
        gid = 601
        next_track = music.AgentTrack(title="next", query="next")
        state = music.GuildMusicState(
            guild_id=gid,
            current=music.AgentTrack(title="current", query="current"),
            queue=[next_track],
            status="playing",
        )
        agent.states[gid] = state
        query = agent._query_from_track_meta(next_track.public(), fallback_query=next_track.query)
        key = agent._guild_prefetch_key(gid, agent._resolve_cache_key(query, next_track.public()))
        prefetch = asyncio.create_task(asyncio.sleep(60))
        discarded = asyncio.create_task(asyncio.sleep(60))
        agent._prefetch_tasks = {key: prefetch, f"{gid}:old": discarded}
        agent._prefetch_resolving.add(key)
        agent._stop_player_instance = lambda *args, **kwargs: asyncio.sleep(0)
        async def next_play(_guild_id):
            assert not prefetch.cancelled()
            assert discarded.cancelled()
        agent._play_next = next_play
        try:
            result = await agent.cmd_skip({"guild_id": gid})
            assert result["ok"] is True
            assert agent._prefetch_tasks.get(key) is prefetch
            assert not prefetch.cancelled()
        finally:
            prefetch.cancel()
            await asyncio.gather(prefetch, discarded, return_exceptions=True)

    run(scenario())


def test_eof_no_meio_de_faixa_recupera_sem_erro_ffmpeg(music):
    async def scenario():
        agent = music.MusicAgent()
        gid = 602
        state = music.GuildMusicState(
            guild_id=gid,
            current=music.AgentTrack(title="long song", query="long song", duration=180.0),
            playback_token=10,
            started_monotonic=music.time.monotonic() - 45.0,
            status="playing",
        )
        agent.states[gid] = state
        recovered = []
        async def recover(_guild_id, *, played_for, reason):
            recovered.append((played_for, reason))
            return True
        agent._recover_current_stream = recover
        await agent._direct_after(gid, None, 10)
        assert len(recovered) == 1
        assert recovered[0][0] >= 45.0
        assert recovered[0][1] == "direct_after_early_end"
        assert state.current.title == "long song"

    run(scenario())


def test_mixer_persistente_carrega_tts_na_troca_de_faixa(music, monkeypatch):
    class Encoder:
        """Codec boundary only; this test verifies queue/TTS ownership."""
        def __init__(self, **kwargs): pass
        def set_bitrate(self, value): return value
        def set_fec(self, value): pass
        def set_expected_packet_loss_percent(self, value): pass
        def set_signal_type(self, value): pass
        def set_bandwidth(self, value): pass
        def encode(self, frame, samples):
            assert len(frame) == 3840 and samples == 960
            return b"\xf8fixture-opus"

    monkeypatch.setattr(music.discord, "opus", types.SimpleNamespace(Encoder=Encoder), raising=False)

    class PCM:
        def __init__(self, url, **kwargs):
            self.frames = [b"\x04\x00" * 1920, b""]
            self.cleaned = False
        def read(self):
            return self.frames.pop(0) if self.frames else b""
        def cleanup(self):
            self.cleaned = True

    class Speech:
        def __init__(self):
            self.frames = [b"\x02\x00" * 1920] * 4 + [b""]
            self.cleaned = False
        def read(self):
            return self.frames.pop(0)
        def cleanup(self):
            self.cleaned = True

    class Voice:
        def __init__(self, channel_id):
            self.channel = types.SimpleNamespace(id=channel_id, bitrate=128_000)
            self.source = None
            self.calls = 0
            self.playing = False
        def is_connected(self): return True
        def is_playing(self): return self.playing
        def is_paused(self): return False
        def play(self, source, after=None, **kwargs):
            self.calls += 1
            self.source = source
            self.after = after
            self.playing = True
        def stop(self): self.playing = False

    async def scenario():
        monkeypatch.setattr(music.discord, "FFmpegPCMAudio", PCM)
        agent = music.MusicAgent()
        agent._loop = asyncio.get_running_loop()
        gid, channel_id = 603, 904
        voice = Voice(channel_id)
        agent._ensure_direct_voice_client = lambda _guild_id: asyncio.sleep(0, result=(voice, False))
        agent._schedule_next_queue_prefetch = lambda *args, **kwargs: None
        agent._schedule_idle_disconnect = lambda *args, **kwargs: None
        async def confirm(_voice, source, *, max_delay):
            assert source.read()
            return 0.0
        agent._confirm_direct_playback = confirm
        first = music.AgentTrack(title="one", stream_url="https://cdn/one", duration=0.1)
        second = music.AgentTrack(title="two", stream_url="https://cdn/two", duration=0.1)
        state = music.GuildMusicState(guild_id=gid, voice_channel_id=channel_id, current=first, queue=[second])
        agent.states[gid] = state

        await agent._play_direct_voice(gid, first)
        mixer = voice.source
        speech = Speech()
        done = mixer.add_tts(speech)
        assert mixer.read()  # EOF da primeira música; TTS continua
        for _ in range(20):
            if state.current is second and state.status == "playing":
                break
            await asyncio.sleep(0.01)
        assert state.current is second and state.status == "playing"
        assert voice.calls == 1
        assert voice.source is mixer
        assert mixer.has_tts() and not done.done()
        while mixer.has_tts():
            mixer.read()
            await asyncio.sleep(0)
        assert done.done() and speech.cleaned
        third = music.AgentTrack(title="three", stream_url="https://cdn/three", duration=0.1)
        state.queue.append(third)
        second_speech = Speech()
        second_done = mixer.add_tts(second_speech)
        await agent.cmd_skip({"guild_id": gid})
        assert voice.calls == 1
        assert voice.source is mixer
        assert state.current is third
        assert mixer.has_tts() and not second_done.done()
        recoveries = []
        async def recover(_guild_id, *, played_for, reason):
            recoveries.append((state.current.title, reason))
            return True
        agent._recover_current_stream = recover
        voice.after(RuntimeError("transport dropped"))
        for _ in range(20):
            if recoveries:
                break
            await asyncio.sleep(0.01)
        assert recoveries == [("three", "direct_after_error")]
        while mixer.has_tts():
            mixer.read()
            await asyncio.sleep(0)
        assert second_done.done() and second_speech.cleaned
        mixer.cleanup()

    run(scenario())


def test_queue_remote_mutations_preserve_virtual_marker(music):
    async def scenario():
        agent = music.MusicAgent(); gid = 901
        marker = music.AgentTrack(
            title="Playlist",
            source="playlist-virtual",
            transport_hint="playlist-cursor",
            virtual_playlist_cursor={"provider": "spotify_public", "source_url": "https://open.spotify.com/playlist/x", "next_offset": 25},
        )
        manual = music.AgentTrack(title="manual", query="manual")
        st = music.GuildMusicState(guild_id=gid)
        st.queue = [
            music.AgentTrack(title="a", query="a"),
            music.AgentTrack(title="b", query="b"),
            music.AgentTrack(title="c", query="c"),
            marker,
            manual,
        ]
        agent.states[gid] = st
        agent._schedule_next_queue_prefetch = lambda *a, **k: None

        moved = await agent.cmd_queue_move({"guild_id": gid, "from_position": 3, "to_position": 1})
        assert moved["ok"] is True
        assert [item.title for item in st.queue] == ["c", "a", "b", "Playlist", "manual"]

        removed = await agent.cmd_queue_remove({"guild_id": gid, "position": 2})
        assert removed["ok"] is True
        assert removed["removed"]["title"] == "a"
        assert [item.title for item in st.queue] == ["c", "b", "Playlist", "manual"]
    run(scenario())


def test_queue_play_now_is_authoritative_and_does_not_drop_cursor(music):
    async def scenario():
        agent = music.MusicAgent(); gid = 902
        marker = music.AgentTrack(
            title="Playlist",
            source="playlist-virtual",
            transport_hint="playlist-cursor",
            virtual_playlist_cursor={"provider": "spotify_public", "source_url": "https://open.spotify.com/playlist/x", "next_offset": 25},
        )
        st = music.GuildMusicState(guild_id=gid)
        st.current = music.AgentTrack(title="current", query="current")
        st.status = "playing"
        st.queue = [music.AgentTrack(title="a", query="a"), music.AgentTrack(title="b", query="b"), marker]
        agent.states[gid] = st
        agent._guard_distinct_next_stream = lambda *a, **k: False
        agent._next_resolving_prefetch_keys = lambda *a, **k: set()
        async def fake_next(_gid, preserve_current_to_history=True):
            st.current = st.queue.pop(0)
            st.status = "playing"
        agent._play_next = fake_next

        result = await agent.cmd_queue_play_now({"guild_id": gid, "position": 2})
        assert result["ok"] is True
        assert st.current.title == "b"
        assert [item.title for item in st.queue] == ["a", "Playlist"]
        assert st.queue[-1].is_virtual_playlist_marker
        assert [item.title for item in st.history][-1:] == ["current"]
    run(scenario())


def test_queue_clear_remote_keeps_current_but_removes_virtual_tail(music):
    async def scenario():
        agent = music.MusicAgent(); gid = 903
        marker = music.AgentTrack(title="Playlist", transport_hint="playlist-cursor", virtual_playlist_cursor={"next_offset": 25})
        st = music.GuildMusicState(guild_id=gid, current=music.AgentTrack(title="current", query="current"))
        st.queue = [music.AgentTrack(title="next", query="next"), marker]
        st.virtual_shuffle_active = True
        agent.states[gid] = st
        result = await agent.cmd_queue_clear({"guild_id": gid})
        assert result["ok"] is True
        assert result["removed_count"] == 1
        assert st.current.title == "current"
        assert st.queue == []
        assert st.virtual_shuffle_active is False
    run(scenario())


def test_virtual_playlist_shuffle_works_without_materializing_collection(music):
    async def scenario():
        agent = music.MusicAgent(); gid = 904
        marker = music.AgentTrack(
            title="Playlist",
            transport_hint="playlist-cursor",
            virtual_playlist_cursor={"provider": "spotify_public", "source_url": "https://open.spotify.com/playlist/x", "next_offset": 25},
        )
        st = music.GuildMusicState(guild_id=gid)
        st.queue = [music.AgentTrack(title=str(i), query=str(i)) for i in range(8)] + [marker]
        agent.states[gid] = st
        agent._schedule_next_queue_prefetch = lambda *a, **k: None
        result = await agent.cmd_shuffle({"guild_id": gid})
        assert result["ok"] is True and result["shuffled"] is True and result.get("virtual") is True
        assert st.virtual_shuffle_active is True
        assert st.queue[-1] is marker
        assert sorted(item.title for item in st.queue[:-1]) == [str(i) for i in range(8)]
    run(scenario())


def test_remote_public_queue_preview_covers_virtual_window(music):
    st = music.GuildMusicState(guild_id=905)
    st.queue = [music.AgentTrack(title=str(i), query=str(i)) for i in range(25)]
    payload = st.public()
    assert len(payload["queue"]) == 25
    assert payload["queue_size"] == 25


def test_voice_connect_singleflight_serializes_concurrent_callers(music):
    class VoiceClient:
        def __init__(self, channel):
            self.channel = channel
        def is_connected(self):
            return True

    class Guild:
        voice_client = None
        def __init__(self, channel):
            self.channel = channel
        def get_channel(self, channel_id):
            return self.channel if channel_id == self.channel.id else None

    class Channel:
        id = 1901
        def __init__(self):
            self.calls = 0
            self.entered = asyncio.Event()
            self.release = asyncio.Event()
            self.guild = None
        async def connect(self, self_deaf=True):
            self.calls += 1
            self.entered.set()
            await self.release.wait()
            voice = VoiceClient(self)
            self.guild.voice_client = voice
            return voice

    async def scenario():
        agent = music.MusicAgent()
        gid = 1900
        channel = Channel()
        guild = Guild(channel)
        channel.guild = guild
        agent.states[gid] = music.GuildMusicState(guild_id=gid, voice_channel_id=channel.id)
        agent.client.get_guild = lambda value: guild if value == gid else None
        agent.client.get_channel = lambda value: channel if value == channel.id else None
        agent.log = lambda *args, **kwargs: None

        first = asyncio.create_task(agent._ensure_direct_voice_client(gid))
        await asyncio.wait_for(channel.entered.wait(), timeout=1.0)
        second = asyncio.create_task(agent._ensure_direct_voice_client(gid))
        await asyncio.sleep(0)
        assert channel.calls == 1
        channel.release.set()
        result1, result2 = await asyncio.gather(first, second)

        assert channel.calls == 1
        assert result1[0] is result2[0]
        assert sorted([result1[1], result2[1]]) == [False, True]
        assert agent._voice_connect_locks == {}
        assert agent._voice_connect_lock_users == {}

    run(scenario())


def test_cancelled_voice_connect_cleans_partial_registration(music):
    class Voice:
        def __init__(self, guild, channel):
            self.guild, self.channel = guild, channel
            self.disconnected = False
        def is_connected(self):
            return not self.disconnected
        async def disconnect(self, force=False):
            self.disconnected = True
            self.guild.voice_client = None

    class Guild:
        id = 1905
        voice_client = None
        def __init__(self, channel):
            self.channel = channel
        def get_channel(self, channel_id):
            return self.channel if channel_id == self.channel.id else None

    class Channel:
        id = 1906
        def __init__(self):
            self.entered = asyncio.Event()
            self.guild = None
        async def connect(self, self_deaf=True):
            self.guild.voice_client = Voice(self.guild, self)
            self.entered.set()
            await asyncio.Event().wait()

    async def scenario():
        agent = music.MusicAgent()
        channel = Channel()
        guild = Guild(channel)
        channel.guild = guild
        agent.states[guild.id] = music.GuildMusicState(guild_id=guild.id, voice_channel_id=channel.id)
        agent.client.get_guild = lambda value: guild if value == guild.id else None
        agent.client.get_channel = lambda value: channel if value == channel.id else None
        task = asyncio.create_task(agent._ensure_direct_voice_client(guild.id))
        await asyncio.wait_for(channel.entered.wait(), 1.0)
        partial = guild.voice_client
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert partial.disconnected and guild.voice_client is None
        assert agent._voice_connect_locks == {}

    run(scenario())


def test_voice_connect_recovers_discord_already_connected_race(music, monkeypatch):
    monkeypatch.setenv("MUSIC_AGENT_VOICE_RECONNECT_GRACE_SECONDS", "0")

    class VoiceClient:
        def __init__(self, channel):
            self.channel = channel
        def is_connected(self):
            return True
        async def move_to(self, channel):
            self.channel = channel

    class Channel:
        id = 1903
        def __init__(self):
            self.guild = None
            self.calls = 0
        async def connect(self, self_deaf=True):
            self.calls += 1
            # Reproduz a janela em que discord.py já registrou o cliente, mas a
            # outra coroutine venceu a corrida e channel.connect() reclama.
            self.guild.voice_client = VoiceClient(self)
            raise RuntimeError("Already connected to a voice channel.")

    class Guild:
        voice_client = None
        def __init__(self, channel):
            self.channel = channel
        def get_channel(self, channel_id):
            return self.channel if channel_id == self.channel.id else None

    async def scenario():
        agent = music.MusicAgent()
        gid = 1902
        channel = Channel()
        guild = Guild(channel)
        channel.guild = guild
        agent.states[gid] = music.GuildMusicState(guild_id=gid, voice_channel_id=channel.id)
        agent.client.get_guild = lambda value: guild if value == gid else None
        agent.client.get_channel = lambda value: channel if value == channel.id else None
        events = []
        agent.log = lambda event, **fields: events.append(event)

        voice, created = await agent._ensure_direct_voice_client(gid)
        assert voice is guild.voice_client
        assert created is False
        assert channel.calls == 1
        assert "voice_connect_race_recovered" in events

    run(scenario())


def test_stale_disconnected_voice_client_is_cleaned_before_reconnect(music, monkeypatch):
    monkeypatch.setenv("MUSIC_AGENT_VOICE_RECONNECT_GRACE_SECONDS", "0")

    class StaleVoice:
        def __init__(self, guild, channel):
            self.guild = guild
            self.channel = channel
            self.disconnected = False
        def is_connected(self):
            return False
        async def disconnect(self, force=False):
            self.disconnected = True
            self.guild.voice_client = None

    class FreshVoice:
        def __init__(self, channel):
            self.channel = channel
        def is_connected(self):
            return True

    class Channel:
        id = 1905
        def __init__(self):
            self.guild = None
            self.calls = 0
        async def connect(self, self_deaf=True):
            self.calls += 1
            voice = FreshVoice(self)
            self.guild.voice_client = voice
            return voice

    class Guild:
        def __init__(self, channel):
            self.channel = channel
            self.voice_client = StaleVoice(self, channel)
        def get_channel(self, channel_id):
            return self.channel if channel_id == self.channel.id else None

    async def scenario():
        agent = music.MusicAgent()
        gid = 1904
        channel = Channel()
        guild = Guild(channel)
        stale = guild.voice_client
        channel.guild = guild
        agent.states[gid] = music.GuildMusicState(guild_id=gid, voice_channel_id=channel.id)
        agent.client.get_guild = lambda value: guild if value == gid else None
        agent.client.get_channel = lambda value: channel if value == channel.id else None
        events = []
        agent.log = lambda event, **fields: events.append(event)

        voice, created = await agent._ensure_direct_voice_client(gid)
        assert stale.disconnected is True
        assert created is True
        assert voice is guild.voice_client
        assert channel.calls == 1
        assert "voice_stale_client_cleanup" in events

    run(scenario())


def test_stale_cleanup_and_lazy_preconnect_never_start_a_second_player(music, monkeypatch):
    monkeypatch.setenv("MUSIC_AGENT_VOICE_RECONNECT_GRACE_SECONDS", "0")

    async def scenario():
        gid, channel_id, bot_id = 19040, 19050, 19060
        agent = music.MusicAgent()
        channel = types.SimpleNamespace(id=channel_id)
        member = types.SimpleNamespace(id=bot_id, guild=types.SimpleNamespace(id=gid))
        agent.client.user = types.SimpleNamespace(id=bot_id)
        before = types.SimpleNamespace(channel=channel)
        after = types.SimpleNamespace(channel=None)
        events = []
        agent.log = lambda event, **fields: events.append(event)
        recovery = []
        agent._schedule_voice_runtime_recovery = lambda *args, **kwargs: recovery.append(args) or True

        class StaleVoice:
            def __init__(self, guild): self.guild, self.channel = guild, channel
            def is_connected(self): return False
            async def disconnect(self, force=False):
                await agent.client.on_voice_state_update(member, before, after)
                self.guild.voice_client = None

        class FreshVoice:
            def __init__(self): self.channel = channel
            def is_connected(self): return True

        class Channel:
            id = channel_id
            async def connect(self, self_deaf=True):
                guild.voice_client = FreshVoice()
                return guild.voice_client

        class Guild:
            id = gid
            def __init__(self): self.voice_client = StaleVoice(self)
            def get_channel(self, value): return target if value == channel_id else None

        guild, target = Guild(), Channel()
        agent.client.get_guild = lambda value: guild if value == gid else None
        agent.client.get_channel = lambda value: target if value == channel_id else None
        st = music.GuildMusicState(
            guild_id=gid, voice_channel_id=channel_id, status="preparing",
            current=music.AgentTrack(title="lazy", query="ytsearch1:lazy"),
        )
        agent.states[gid] = st
        connected, created = await agent._ensure_direct_voice_client(gid)
        assert created and connected.is_connected()
        assert "voice_internal_cleanup_observed" in events
        assert recovery == [] and st.current is not None and st.status == "preparing"

        # Uma perda externa durante a resolução também pertence ao preconnect
        # em andamento; ele próprio tentará conectar ou falhar, sem player rival.
        await agent.client.on_voice_state_update(member, before, after)
        assert "voice_loss_during_prepare" in events
        assert recovery == [] and st.status == "preparing"
        assert not agent._voice_runtime_recovery_tasks

    run(scenario())


def test_runtime_recovery_refuses_unresolved_lazy_track(music):
    async def scenario():
        agent = music.MusicAgent()
        gid = 19041
        st = music.GuildMusicState(
            guild_id=gid, current=music.AgentTrack(title="lazy", query="ytsearch1:lazy"),
            status="preparing",
        )
        agent.states[gid] = st
        assert agent._schedule_voice_runtime_recovery(
            gid, played_for=0.0, reason="test", error="voice lost"
        ) is False
        assert not agent._voice_runtime_recovery_tasks
        assert st.current is not None and st.status == "preparing"

    run(scenario())


def test_voice_transport_failure_retries_same_track_and_preserves_queue(music):
    async def scenario():
        agent = music.MusicAgent()
        gid = 1906
        current = music.AgentTrack(title="current", query="current", stream_url="https://media.example/current")
        next_track = music.AgentTrack(title="next", query="next", stream_url="https://media.example/next")
        st = music.GuildMusicState(guild_id=gid, queue=[current, next_track])
        agent.states[gid] = st
        events = []

        async def fail_voice(*args, **kwargs):
            raise RuntimeError("Already connected to a voice channel.")

        agent._play_direct_voice = fail_voice
        agent.log = lambda event, **fields: events.append((event, fields))

        await agent._play_next(gid)

        assert st.status == "failed"
        assert st.current is current
        assert st.queue == [next_track]
        assert st.last_error_category == "voice_transport"
        assert st.last_error_phase == "playback_start"
        assert st.play_attempt_sequence == 2
        assert current.voice_recovery_attempts == 1
        assert not any(event == "track_failed_skipped" for event, _ in events)
        assert any(event == "voice_transport_retry" for event, _ in events)
        assert any(event == "voice_transport_queue_preserved" for event, _ in events)

    run(scenario())


def test_consecutive_start_failure_circuit_preserves_remaining_queue(music, monkeypatch):
    monkeypatch.setenv("MUSIC_AGENT_MAX_CONSECUTIVE_START_FAILURES", "2")

    async def scenario():
        agent = music.MusicAgent()
        gid = 1907
        tracks = [music.AgentTrack(title=f"bad-{n}", query=f"bad-{n}") for n in range(3)]
        st = music.GuildMusicState(guild_id=gid, queue=list(tracks))
        agent.states[gid] = st
        events = []

        async def fail_resolve(*args, **kwargs):
            raise RuntimeError("fonte indisponível")

        agent.resolve_track = fail_resolve
        agent.log = lambda event, **fields: events.append((event, fields))

        await agent._play_next(gid)

        assert st.status == "failed"
        assert st.current is tracks[1]
        assert st.queue == [tracks[2]]
        assert st.consecutive_start_failures == 2
        assert st.last_error_category == "resolution"
        assert sum(1 for event, _ in events if event == "track_failed_skipped") == 1
        assert sum(1 for event, _ in events if event == "track_failure_circuit_open") == 1

    run(scenario())


def test_direct_after_voice_loss_preserves_current_and_queue(music):
    async def scenario():
        agent = music.MusicAgent()
        gid = 2110
        current = music.AgentTrack(title="current", query="current", stream_url="https://media/current", duration=180)
        next_track = music.AgentTrack(title="next", query="next", stream_url="https://media/next")
        st = music.GuildMusicState(guild_id=gid, current=current, queue=[next_track], status="playing")
        st.started_monotonic = music.time.monotonic() - 12.0

        class Voice:
            def is_connected(self): return False

        st.player = Voice()
        agent.states[gid] = st
        agent.log = lambda *args, **kwargs: None
        agent._recover_current_stream = lambda *args, **kwargs: asyncio.sleep(0, result=False)
        scheduled = []
        agent._schedule_voice_runtime_recovery = lambda guild_id, **kwargs: scheduled.append((guild_id, kwargs)) or True

        await agent._direct_after(gid, RuntimeError("sessão de voz encerrada durante a música"), st.playback_token)

        assert st.current is current
        assert st.queue == [next_track]
        assert st.last_error_category == "voice_transport"
        assert st.last_error_phase == "runtime_playback"
        assert scheduled and scheduled[0][0] == gid
        assert scheduled[0][1]["reason"] == "direct_after_error"
        assert not any(getattr(item, "title", "") == "current" for item in st.queue)

    run(scenario())


def test_runtime_voice_recovery_retries_same_track_until_success(music, monkeypatch):
    monkeypatch.setenv("MUSIC_AGENT_VOICE_RUNTIME_RECOVERY_ATTEMPTS", "3")
    monkeypatch.setenv("MUSIC_AGENT_VOICE_RUNTIME_RECOVERY_BASE_SECONDS", "0.2")

    async def scenario():
        agent = music.MusicAgent()
        gid = 2111
        current = music.AgentTrack(title="current", query="current", stream_url="https://media/current", duration=200)
        next_track = music.AgentTrack(title="next", query="next", stream_url="https://media/next")
        st = music.GuildMusicState(guild_id=gid, current=current, queue=[next_track], status="failed")
        agent.states[gid] = st
        events = []
        calls = 0

        async def play(_gid, track, **kwargs):
            nonlocal calls
            calls += 1
            if calls < 3:
                raise music.VoiceSessionError("conexão de voz temporariamente indisponível")
            agent._set_status(st, "playing", event="test_recovered")

        agent._play_direct_voice = play
        agent.log = lambda event, **fields: events.append((event, fields))

        assert agent._schedule_voice_runtime_recovery(
            gid,
            played_for=14.0,
            reason="test",
            error="voice lost",
        ) is True
        task = agent._voice_runtime_recovery_tasks[gid]
        await task

        assert calls == 3
        assert st.current is current
        assert st.queue == [next_track]
        assert st.status == "playing"
        assert st.voice_runtime_recovery_pending is False
        assert st.voice_runtime_recovery_attempts == 3
        assert any(event == "voice_runtime_recovered" for event, _ in events)
        assert gid not in agent._voice_runtime_recovery_tasks
        assert current.start_offset_seconds > 10.0

    run(scenario())


def test_watchdog_music_health_check_is_quiet_but_keeps_transition_logs():
    integration = (ROOT / "cogs/musica/runtime_telefone/termux/integracao-worker.sh").read_text(encoding="utf-8")
    supervisor = (ROOT / "cogs/musica/runtime_telefone/termux/iniciar-agente-musica.sh").read_text(encoding="utf-8")
    block = integration.split("musica_ensure_agent_if_needed()", 1)[1].split("\n}\n", 1)[0]
    assert "MUSIC_AGENT_QUIET_HEALTHY=1" in block
    assert 'log "garantindo Music Agent do worker' not in block
    assert 'MUSIC_AGENT_QUIET_HEALTHY' in supervisor
    assert 'log "Music Agent iniciado com sucesso; pid=$pid"' in supervisor
    assert 'log "Music Agent online está desatualizado' in supervisor


def test_phone_worker_env_upsert_avoids_identical_rewrite():
    source = (ROOT / "deploy/termux/phone-worker/start-phone-worker.sh").read_text(encoding="utf-8")
    block = source.split("upsert_env_value()", 1)[1].split("\n}\n", 1)[0]
    assert 'grep -Fxq "${key}=${value}"' in block
    assert 'export "$key=$value"' in block
    assert "return 0" in block


def test_music_agent_start_rotates_log_and_marks_new_session():
    source = (ROOT / "cogs/musica/runtime_telefone/termux/iniciar-agente-musica.sh").read_text(encoding="utf-8")
    assert 'MUSIC_AGENT_LOG_MAX_BYTES' in source
    assert 'rotate_agent_log_if_needed' in source
    assert '${LOG_FILE}.1' in source
    assert '[music-agent-session] start' in source
    assert 'mark_agent_session' in source


def test_runtime_voice_loss_bypasses_stream_reresolve(music):
    async def scenario():
        agent = music.MusicAgent()
        gid = 2201
        current = music.AgentTrack(title="current", query="current", stream_url="https://media/current", duration=200)
        st = music.GuildMusicState(
            guild_id=gid,
            current=current,
            queue=[music.AgentTrack(title="next", query="next", stream_url="https://media/next")],
            status="playing",
        )
        st.playback_token = 4
        st.started_monotonic = music.time.monotonic() - 12.0
        st.player = object()  # sem is_connected -> sessão perdida
        agent.states[gid] = st
        recover_calls = []
        stream_calls = []
        events = []

        async def recover_stream(*args, **kwargs):
            stream_calls.append((args, kwargs))
            raise AssertionError("queda de voz não deve re-resolver stream antes da reconexão")

        def schedule(guild_id, **kwargs):
            recover_calls.append((guild_id, kwargs))
            return True

        agent._recover_current_stream = recover_stream
        agent._schedule_voice_runtime_recovery = schedule
        agent.log = lambda event, **fields: events.append((event, fields))

        await agent._direct_after(gid, RuntimeError("voice websocket closed"), 4)

        assert stream_calls == []
        assert len(recover_calls) == 1
        assert recover_calls[0][0] == gid
        assert recover_calls[0][1]["played_for"] > 10.0
        assert st.current is current
        assert st.queue[0].title == "next"
        preserve = [fields for event, fields in events if event == "voice_transport_playback_preserved"]
        assert preserve and preserve[-1]["stream_refresh_skipped"] is True

    run(scenario())


def test_early_end_after_voice_loss_bypasses_stream_reresolve(music):
    async def scenario():
        agent = music.MusicAgent()
        gid = 2202
        current = music.AgentTrack(title="current", query="current", stream_url="https://media/current", duration=180)
        st = music.GuildMusicState(guild_id=gid, current=current, status="playing")
        st.playback_token = 9
        st.started_monotonic = music.time.monotonic() - 8.0
        st.player = object()
        agent.states[gid] = st
        stream_calls = []
        recovery = []

        async def recover_stream(*args, **kwargs):
            stream_calls.append((args, kwargs))
            return False

        agent._recover_current_stream = recover_stream
        agent._schedule_voice_runtime_recovery = lambda guild_id, **kwargs: recovery.append((guild_id, kwargs)) or True
        agent.log = lambda *args, **kwargs: None

        await agent._direct_after(gid, None, 9)

        assert stream_calls == []
        assert recovery and recovery[0][1]["reason"] == "direct_after_early_end"
        assert st.current is current

    run(scenario())


def test_failed_voice_move_cleans_client_so_next_retry_can_reconnect(music, monkeypatch):
    monkeypatch.setenv("MUSIC_AGENT_VOICE_RECONNECT_GRACE_SECONDS", "0")

    class Channel:
        def __init__(self, channel_id):
            self.id = channel_id
            self.guild = None
            self.connect_calls = 0

        async def connect(self, self_deaf=True):
            self.connect_calls += 1
            voice = FreshVoice(self.guild, self)
            self.guild.voice_client = voice
            return voice

    class BrokenVoice:
        def __init__(self, guild, channel):
            self.guild = guild
            self.channel = channel
            self.disconnected = False

        def is_connected(self):
            return True

        async def move_to(self, channel):
            raise RuntimeError("move failed")

        async def disconnect(self, force=False):
            self.disconnected = True
            self.guild.voice_client = None

    class FreshVoice:
        def __init__(self, guild, channel):
            self.guild = guild
            self.channel = channel

        def is_connected(self):
            return True

    class Guild:
        id = 2203

        def __init__(self, old_channel, target):
            self.old_channel = old_channel
            self.target = target
            self.voice_client = BrokenVoice(self, old_channel)

        def get_channel(self, channel_id):
            if channel_id == self.target.id:
                return self.target
            if channel_id == self.old_channel.id:
                return self.old_channel
            return None

    async def scenario():
        agent = music.MusicAgent()
        old = Channel(3001)
        target = Channel(3002)
        guild = Guild(old, target)
        old.guild = guild
        target.guild = guild
        broken = guild.voice_client
        agent.states[guild.id] = music.GuildMusicState(guild_id=guild.id, voice_channel_id=target.id)
        agent.client.get_guild = lambda value: guild if value == guild.id else None
        agent.client.get_channel = lambda value: target if value == target.id else None
        events = []
        agent.log = lambda event, **fields: events.append(event)

        with pytest.raises(RuntimeError, match="falha ao mover sessão de voz"):
            await agent._ensure_direct_voice_client(guild.id)
        assert broken.disconnected is True
        assert guild.voice_client is None
        assert "voice_move_failed_cleanup" in events

        voice, created = await agent._ensure_direct_voice_client(guild.id)
        assert created is True
        assert voice.channel is target
        assert target.connect_calls == 1

    run(scenario())


def test_voice_registry_fallback_reuses_client_when_guild_cache_is_temporarily_empty(music):
    class Voice:
        def __init__(self, guild, channel):
            self.guild = guild
            self.channel = channel

        def is_connected(self):
            return True

    class Channel:
        id = 3102

        def __init__(self):
            self.connect_calls = 0

        async def connect(self, self_deaf=True):
            self.connect_calls += 1
            raise AssertionError("não deve abrir segunda conexão")

    class Guild:
        id = 3101
        voice_client = None

        def __init__(self, channel):
            self.channel = channel

        def get_channel(self, channel_id):
            return self.channel if channel_id == self.channel.id else None

    async def scenario():
        agent = music.MusicAgent()
        channel = Channel()
        guild = Guild(channel)
        voice = Voice(guild, channel)
        agent.client.voice_clients = [voice]
        agent.client.get_guild = lambda value: guild if value == guild.id else None
        agent.client.get_channel = lambda value: channel if value == channel.id else None
        agent.states[guild.id] = music.GuildMusicState(guild_id=guild.id, voice_channel_id=channel.id)
        agent.log = lambda *args, **kwargs: None

        found, created = await agent._ensure_direct_voice_client(guild.id)
        assert found is voice
        assert created is False
        assert channel.connect_calls == 0

    run(scenario())


def test_queue_item_identity_survives_stream_resolution(music):
    async def scenario():
        agent = music.MusicAgent()
        meta = {
            "title": "Mesma faixa",
            "queue_item_id": "queue-entry-123",
            "stream_url": "https://cdn.example.invalid/audio.opus",
            "source": "YouTube",
        }
        direct = await agent.resolve_track(
            "https://cdn.example.invalid/audio.opus",
            track_meta=meta,
            body={"guild_id": 1},
        )
        assert direct.queue_item_id == "queue-entry-123"

        resolved = agent._agent_track_from_resolved(
            {
                "stream_url": "https://cdn.example.invalid/resolved.opus",
                "webpage_url": "https://youtube.com/watch?v=abc",
                "title": "Mesma faixa",
            },
            query="ytsearch1:Mesma faixa",
            track_meta={"title": "Mesma faixa", "queue_item_id": "queue-entry-456"},
            body={"guild_id": 1},
        )
        assert resolved.queue_item_id == "queue-entry-456"

    run(scenario())


def test_youtube_direct_resolution_replaces_placeholder_but_keeps_real_titles(music):
    agent = music.MusicAgent()
    resolved = {
        "title": "Heaven Pierce Her - Unstoppable Force",
        "uploader": "Heaven Pierce Her - Topic",
        "webpage_url": "https://www.youtube.com/watch?v=tkLVbpOlH_E",
        "stream_url": "https://media.example.invalid/opus",
        "duration": 241,
    }
    direct = agent._agent_track_from_resolved(
        resolved,
        query="https://www.youtube.com/watch?v=tkLVbpOlH_E",
        track_meta={"title": "YouTube", "source": "YouTube", "queue_item_id": "youtube-entry"},
        body={"guild_id": 7},
    )
    assert direct.title == "Heaven Pierce Her - Unstoppable Force"
    assert direct.uploader == "Heaven Pierce Her - Topic"
    assert direct.queue_item_id == "youtube-entry"
    assert direct.webpage_url == "https://www.youtube.com/watch?v=tkLVbpOlH_E"

    editorial = agent._agent_track_from_resolved(
        resolved,
        query="ytsearch1:Requested version",
        track_meta={"title": "Artist - Requested version", "source": "Spotify"},
        body={"guild_id": 7},
    )
    assert editorial.title == "Artist - Requested version"


def test_youtube_link_in_queue_resolves_title_immediately_and_updates_revision(music):
    async def scenario():
        import time

        agent = music.MusicAgent()
        agent._schedule_audio_prepare = lambda *_args, **_kwargs: None
        agent.log = lambda *_args, **_kwargs: None
        guild_id = 778
        url = "https://www.youtube.com/watch?v=tkLVbpOlH_E"
        current = music.AgentTrack(title="Current", query="current", duration=360)
        queued = music.AgentTrack(title="YouTube", query=url, webpage_url=url, source="YouTube")
        st = music.GuildMusicState(guild_id=guild_id, status="playing", current=current, queue=[queued])
        st.started_monotonic = time.monotonic()
        agent.states[guild_id] = st
        old_revision = st.state_revision()
        calls = []

        async def resolve(query, *, track_meta, body, priority):
            calls.append(query)
            return agent._agent_track_from_resolved(
                {"title": "Heaven Pierce Her - Unstoppable Force", "webpage_url": url, "stream_url": "https://media.example.invalid/opus"},
                query=query, track_meta=track_meta, body=body,
            )

        agent.resolve_track = resolve
        agent._schedule_next_queue_prefetch(guild_id)
        await asyncio.gather(*agent._prefetch_tasks.values())

        assert calls == [url]
        assert st.queue[0].title == "Heaven Pierce Her - Unstoppable Force"
        assert st.queue[0].queue_item_id == queued.queue_item_id
        assert st.state_revision() != old_revision
        assert st.public()["queue"][0]["title"] == st.queue[0].title

    run(scenario())


def test_youtube_prefetch_does_not_overwrite_moved_duplicate(music):
    async def scenario():
        agent = music.MusicAgent()
        agent._schedule_audio_prepare = lambda *_args, **_kwargs: None
        agent.log = lambda *_args, **_kwargs: None
        guild_id = 779
        url = "https://www.youtube.com/watch?v=tkLVbpOlH_E"
        first = music.AgentTrack(title="YouTube", query=url, webpage_url=url, source="YouTube")
        second = music.AgentTrack(title="YouTube", query=url, webpage_url=url, source="YouTube")
        st = music.GuildMusicState(guild_id=guild_id, status="playing", queue=[first, second])
        agent.states[guild_id] = st
        started, finish = asyncio.Event(), asyncio.Event()

        async def resolve(query, *, track_meta, body, priority):
            started.set()
            await finish.wait()
            return agent._agent_track_from_resolved(
                {"title": "Resolved first", "webpage_url": url, "stream_url": "https://media.example.invalid/opus"},
                query=query, track_meta=track_meta, body=body,
            )

        agent.resolve_track = resolve
        agent._schedule_next_queue_prefetch(guild_id)
        tasks = list(agent._prefetch_tasks.values())
        await started.wait()
        st.queue.pop(0)
        finish.set()
        await asyncio.gather(*tasks)
        assert st.queue == [second]
        assert second.title == "YouTube"

    run(scenario())


def test_youtube_quick_metadata_reads_only_oembed(music, monkeypatch):
    from cogs.musica.runtime_telefone.agente import resolucao

    urls = []

    class Response:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self, size):
            assert size <= 16384
            return b'{"title":"Unstoppable Force","author_name":"Heaven Pierce Her - Topic","thumbnail_url":"https://i.ytimg.com/vi/tkLVbpOlH_E/hqdefault.jpg"}'

    def fake_urlopen(request, timeout):
        urls.append(request.full_url)
        assert timeout <= 2.5
        return Response()

    monkeypatch.setattr(resolucao, "urlopen", fake_urlopen)
    agent = music.MusicAgent()
    data = agent._youtube_quick_metadata("https://youtu.be/tkLVbpOlH_E?si=tracking")
    assert data["title"] == "Unstoppable Force"
    assert data["uploader"] == "Heaven Pierce Her - Topic"
    assert data["webpage_url"] == "https://www.youtube.com/watch?v=tkLVbpOlH_E"
    assert len(urls) == 1 and urls[0].startswith("https://www.youtube.com/oembed?")
    assert agent._youtube_quick_metadata("https://evil-youtube.com/watch?v=tkLVbpOlH_E") == {}
    assert len(urls) == 1


def test_youtube_quick_metadata_enriches_track_behind_virtual_marker(music):
    async def scenario():
        agent = music.MusicAgent()
        agent.log = lambda *_args, **_kwargs: None
        guild_id = 990
        url = "https://www.youtube.com/watch?v=tkLVbpOlH_E"
        marker = music.AgentTrack(
            title="Playlist", query="", transport_hint="playlist-cursor",
            virtual_playlist_cursor={"provider": "spotify", "source_url": "https://open.spotify.com/playlist/abc", "next_offset": 25, "total_tracks": 50},
        )
        track = music.AgentTrack(title="YouTube", query=url, webpage_url=url, source="YouTube")
        st = music.GuildMusicState(guild_id=guild_id, queue=[marker, track])
        agent.states[guild_id] = st
        before = st.state_revision()
        urls = []

        def quick_metadata(value):
            urls.append(value)
            return {"title": "Unstoppable Force", "uploader": "Heaven Pierce Her - Topic", "thumbnail": "https://i.ytimg.com/test.jpg", "webpage_url": url}

        agent._youtube_quick_metadata = quick_metadata
        agent._schedule_youtube_queue_metadata(guild_id, track)
        await asyncio.gather(*agent._youtube_metadata_tasks.values())
        assert urls == [url]
        assert st.queue[0] is marker and st.queue[1] is track
        assert track.title == "Unstoppable Force"
        assert track.uploader == "Heaven Pierce Her - Topic"
        assert st.public()["queue_layout"][1]["track"]["title"] == "Unstoppable Force"
        assert st.state_revision() != before
        assert not agent._youtube_metadata_tasks

        cached = music.AgentTrack(title="YouTube", query=url, webpage_url=url, source="YouTube")
        st.queue.append(cached)
        agent._youtube_quick_metadata = lambda value: (_ for _ in ()).throw(AssertionError("não repetir rede"))
        agent._schedule_youtube_queue_metadata(guild_id, cached)
        await asyncio.gather(*agent._youtube_metadata_tasks.values())
        assert cached.title == "Unstoppable Force"

    run(scenario())


def test_youtube_queued_play_starts_light_metadata_without_waiting_for_audio(music):
    async def scenario():
        agent = music.MusicAgent()
        agent.log = lambda *_args, **_kwargs: None
        agent._schedule_next_queue_prefetch = lambda *_args, **_kwargs: None
        url = "https://www.youtube.com/watch?v=tkLVbpOlH_E"
        st = music.GuildMusicState(
            guild_id=991, status="playing",
            current=music.AgentTrack(title="Atual", query="https://example.com/current", duration=360),
        )
        agent.states[991] = st
        agent._youtube_quick_metadata = lambda value: {
            "title": "Unstoppable Force", "webpage_url": url, "uploader": "Heaven Pierce Her - Topic",
        }

        result = await agent.cmd_play({
            "guild_id": 991, "voice_channel_id": 99, "text_channel_id": 100,
            "query": url, "track": {"title": "YouTube", "webpage_url": url, "source": "YouTube"},
        })
        assert result["queued"] is True
        await asyncio.gather(*agent._youtube_metadata_tasks.values())
        assert len(st.queue) == 1
        assert st.queue[0].title == "Unstoppable Force"
        assert st.current.title == "Atual"
        assert st.queue[0].stream_url == ""  # O caminho leve não precisa de stream.

    run(scenario())
