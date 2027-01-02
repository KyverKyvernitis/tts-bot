"""Transporte de voz do hybrid-gateway. Use os binários hybrid-gateway e control_peer."""
from contextlib import contextmanager
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from supervised import ACCESS, HELLO, READY, Lab, check

BASE = dict(bot_id=41, guild_id=42, generation=7, worker_id="w1", tts_request_id="speech",
            deadline_ms=90000)
PLAY = dict(BASE, action="tts", audio_format="pcm", command_id="play", engine="test",
            group="f", part=1, text="synthetic", voice="pt")
QUERY = dict(BASE, action="query", command_id="query", target_command_id="play")
CUT = dict(BASE, action="cancel_tts", command_id="cut")

# Pares publicados para as issues 57 e 58. Antes da barreira de confirmação
# do cancelamento, nem consulta nem cancelamento certificam áudio tocado.
PAIRS = (
    (PLAY, "pending", True, "ac86de441adcbfd91430c52dced1639e5312344e9ef1ff896e1ad89e440a31b7"),
    (QUERY, "pending", False, "98ca8c8403a0b2097ed597e9bab68ad9a27a03b7f1bedbeaaa28c9273bf654cf"),
    (CUT, "idle", True, "0dbaf97e9f44e2146f644881c1ac4ed5b4068132fb0e622d961e263203a13d6b"),
    (QUERY, "unknown", False, "2adc2d5d5bf47493b394d94e356c08e13602250491fbb5f47b58a06b642a33fb"),
    (QUERY, "ended", False, "c7173b03fc1fcc5bead1db60362f54ccd73adec004c4b5c62cf4ef7c385d39f6"),
)


@contextmanager
def session(binary, *peer):
    args = [binary, "--fixture", "--scripted"]
    if peer:
        args.extend(["--worker-lab", *peer])
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, bufsize=0, env={}) as proc:
        try:
            yield Lab(proc)
            proc.stdin.close()
            check.assertEqual(proc.wait(timeout=5), 0)
            check.assertFalse(proc.stdout.read() or proc.stderr.read())
        finally:
            if proc.poll() is None:
                proc.kill()


def run(binary, peer):
    with session(binary) as lab:
        check.assertEqual(lab.ask(dict(worker=PLAY)), {"error": "worker_disabled"})
    with session(binary, peer) as lab:
        check.assertEqual(lab.ask(dict(worker=dict(PLAY, pcm_data="x"))), {"error": "invalid_command"})
        check.assertEqual(lab.ask(dict(worker=PLAY, frame={})), {"error": "invalid_control"})
        for i, (command, status, fresh, digest) in enumerate(PAIRS):
            if i:
                check.assertEqual(lab.ask(dict(advance_ms=20)), {"now_ms": 20*i})
            reply = lab.ask(dict(worker=command))["worker"]
            check.assertEqual(reply["request_hash"], digest)
            check.assertEqual(reply["status"], status)
            check.assertIs(reply["fresh"], fresh)
            if status in ("ended", "unknown"):
                check.assertEqual(reply["receipt"]["command_id"], "play")
                check.assertEqual(reply["receipt"]["outcome"],
                                  "cancelled" if status == "ended" else "unknown")
                check.assertIsNone(reply["receipt"]["first_frame_observed"])
            else:
                check.assertIsNone(reply.get("receipt"))
            check.assertEqual(reply["local_command_id"], command["command_id"])
        check.assertEqual(lab.ask(dict(worker=dict(PLAY, deadline_ms=60)))["worker"]["error"], "expired")
    for mode in ("wrong", "drop", "duplicate", "large", "hang"):
        with session(binary, peer, mode) as lab:
            if mode == "hang":
                check.assertEqual(lab.ask(HELLO)["gateway"]["op"], 2)
                check.assertTrue(lab.ask(READY)["ready"])
                check.assertTrue(lab.ask(ACCESS)["cached"])
            lab.send(dict(worker=PLAY))
            if mode == "hang":
                start = time.monotonic()
                for _ in range(8):
                    lab.send(dict(worker=QUERY))
                check.assertEqual(lab.read(), {"error": "worker_busy"})
                lab.ping(309)
                check.assertLess(time.monotonic() - start, 1)
            check.assertEqual(lab.read(), dict(worker=dict(local_command_id="play", error="unknown")))
            if mode == "hang":
                for _ in range(7):
                    check.assertEqual(lab.read()["worker"]["error"], "offline")
            check.assertEqual(lab.ask(dict(worker=PLAY))["worker"]["error"], "offline")
    print("5 correlated commands, disabled/expired, 5 faults, backpressure and concurrent ping OK")


if __name__ == "__main__":
    run(*(Path(p).resolve(strict=True) for p in sys.argv[1:]))
