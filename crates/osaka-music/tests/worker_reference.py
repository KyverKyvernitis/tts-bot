"""Feed synthetic tracks through the phone mixer in a single uninterrupted session."""

import asyncio
import json
import runpy
import sys
from pathlib import Path


# Reuse the isolated loader and sources from the DSP comparison. No bot login.
reference = runpy.run_path(str(Path(__file__).with_name("mixer_reference.py")))
Frames, stereo, pcm = (reference[key] for key in ("Frames", "stereo", "pcm"))


async def render(native, plan):
    music = Frames(stereo(3001 + 12 * i, -10003 - 8 * i) for i in range(plan["frames"]))
    mixer = pcm.AgentMixedAudioSource(
        loop=asyncio.get_running_loop(), music_source=music,
        music_volume=1.0, duck_factor=plan["duck"],
    )
    if not native:
        mixer._audioop_module = None
    elif mixer._audioop() is None:
        raise SystemExit(77)
    volumes = dict(plan["volumes"])
    voice = None
    for tick in range(plan["frames"]):
        if tick in volumes:
            mixer.set_music_volume(volumes[tick] / 100)
        for start, stop, cancel, level in plan["speech"]:
            if tick == start:
                assert voice is None
                # Leave one unread frame at each cancellation.
                voice = Frames(
                    stereo(21001 + 127 * j, -19001 + 97 * j)
                    for j in range(stop - start + int(cancel))
                )
                done = mixer.add_tts(voice, volume=level)
            if tick == stop and cancel:
                mixer.cancel_tts(done)
                assert done.cancelled() and voice.closed
                voice = None
        out = mixer.read()
        assert len(out) == pcm.PCM_FRAME_BYTES
        if voice is not None and voice.closed:
            await asyncio.sleep(0)
            assert done.done() and done.result() is None
            voice = None
        # Inputs repeat one stereo pair for this tick. Keep all output bytes
        # because the reference can change gain four times within a frame.
        sys.stdout.buffer.write(music.last[:4])
        sys.stdout.buffer.write(voice.last[:4] if voice else bytes(4))
        sys.stdout.buffer.write(out)
    assert voice is None and mixer.read() == b"" and music.closed
    limited = mixer.audio_telemetry()["mix_limited_frames"]
    sys.stdout.buffer.write(limited.to_bytes(8, "little"))


if __name__ == "__main__":
    asyncio.run(render(sys.argv[1] == "audioop", json.loads(sys.argv[2])))
