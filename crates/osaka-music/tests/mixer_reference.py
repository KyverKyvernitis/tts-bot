"""Emit synthetic inputs and the actual AgentMixedAudioSource.read() outputs for Rust."""

import asyncio
import importlib.util
import json
import struct
import sys
import types
from pathlib import Path


AGENT = Path(__file__).resolve().parents[3] / "cogs/musica/runtime_telefone/agente"


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, AGENT / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# Load only the two reference files, without initializing the bot or Discord.
sys.modules["discord"] = types.SimpleNamespace(AudioSource=type("AudioSource", (), {}))
load("cogs.musica.runtime_telefone.agente.efeitos", "efeitos.py")
pcm = load("mixer_pcm", "mixer_pcm.py")
assert sys.byteorder == "little" and pcm.SAMPLE_RATE == 48000 and pcm.PCM_FRAME_BYTES == 3840


class Frames:
    def __init__(self, frames):
        self.frames = iter(frames)
        self.last = b""
        self.closed = False

    def read(self):
        assert not self.closed
        self.last = next(self.frames, b"")
        return self.last

    def cleanup(self):
        self.closed = True


def stereo(left, right):
    return struct.pack("<hh", left, right) * 960


async def traces(native):
    cases = []

    # Speech entries are (first tick, volume, frames). Keep the real sources
    # alive across reads so the EOF tick and gain recovery are observable.
    async def trace(name, music, speech=(), volume=1.0, duck=0.08, changes=None, cancel=None):
        source = Frames(music)
        mixer = pcm.AgentMixedAudioSource(
            loop=asyncio.get_running_loop(), music_source=source,
            music_volume=volume, duck_factor=duck,
        )
        if native:
            assert mixer._audioop() is not None
        else:
            mixer._audioop_module = None
        active, steps = [], []
        for tick in range(100):
            for start, level, frames in speech:
                if tick == start:
                    voice = Frames(frames)
                    active.append((voice, level, mixer.add_tts(voice, volume=level)))
            if tick == cancel:
                mixer.cancel_tts(active[0][2])
                assert active[0][0].closed and active[0][2].cancelled()
                active.pop(0)
            change = (changes or {}).get(tick)
            if change:
                mixer.set_music_volume(change[0])
                mixer.set_duck_factor(change[1])
            out = mixer.read()
            steps.append(dict(
                music=list(source.last), change=change,
                speech=[(level, list(voice.last)) for voice, level, _ in active],
                expected=list(out), limited=mixer.audio_telemetry()["mix_limited_frames"],
            ))
            await asyncio.sleep(0)
            for voice, _, done in active:
                if voice.closed:
                    assert done.done() and done.result() is None
            active = [entry for entry in active if not entry[0].closed]
            if not out:
                assert source.closed and not active
                break
        else:
            raise AssertionError(f"{name} never reached EOF")
        cases.append(dict(name=name, volume=volume, duck=duck, steps=steps))

    quiet = stereo(1000, -3000)
    loud = stereo(30000, -30000)
    ramp = b"".join(struct.pack("<hh", i * 61 - 31111, 32767 - i * 67) for i in range(960))
    peaks = stereo(32767, -32768)
    # The first two inputs reproduce the gain and sum tests in test_mixer_dsp.py.
    await trace("tts-200", [pcm.PCM_SILENCE], [(0, 2.0, [quiet])], volume=0.0)
    await trace("sum", [loud] + [quiet] * 60, [(0, 2.0, [loud])], duck=1.0)
    await trace("silence", [pcm.PCM_SILENCE] * 2)
    await trace("signed", [stereo(-3, 3), ramp, peaks, ramp[:1920]], volume=0.5)
    await trace("boost", [peaks, loud, ramp, quiet], volume=1.75)
    await trace("speech-only", [], [(0, 0.75, [ramp, quiet[:1920]])])
    await trace("music-ends-first", [quiet], [(0, 1.0, [quiet, ramp, peaks])])
    # Interrupt at 480 stereo pairs. Discard the queued loud frame, then let
    # the music recover without reading the cancelled speech source again.
    await trace("interrupt", [quiet] * 48, [(1, 1.0, [quiet[:1920], loud])], cancel=2)
    await trace("overlap", [ramp] * 9,
                [(0, 0.5, [quiet] * 3), (1, 2.5, [peaks, ramp]), (3, -1.0, [loud])],
                changes={1: (0.25, 0.5), 3: (1.25, -0.1), 5: (-0.5, 1.2)})
    await trace("trim", [quiet + peaks, quiet[:1921]], [(0, 1.0, [ramp + peaks, ramp[:1919]])])
    return cases


async def main():
    results = {"truncate": await traces(False)}
    if importlib.util.find_spec("audioop") is not None:
        results["audioop"] = await traces(True)
    print(json.dumps(results, separators=(",", ":")))


if __name__ == "__main__":
    asyncio.run(main())
