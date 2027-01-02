"""Gateway, recibos, VoiceControl e mixer-worker em processos reais de laboratório."""
from argparse import ArgumentParser
from contextlib import contextmanager
from copy import deepcopy
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time

import psutil

sys.path.insert(0, str(Path(__file__).resolve().parent))
from help_supervised import card, help_event, package
from supervised import ACCESS, ACTIONS, CLICKS, HELLO, READY, Lab, check
from worker_link import PLAY, QUERY, CUT


@contextmanager
def launch(binaries, root, generation=7, supervised=False, paced=False):
    args = [binaries / "hybrid-gateway", "--fixture", "--receipts", root / "journal"]
    if supervised:
        args.extend(["--supervised-pair", root, sys.executable, "a"])
    else:
        args.append("--scripted")
    args.extend(["--voice-lab", binaries / "mixer-worker", "--state", root / "worker",
                 "--bot", "10", "--guild", "1", "--generation", str(generation)])
    if paced:
        args.extend(["--start-ms", "2000", "--capture", root / "capture"])
    else:
        args.append("--manual")
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, bufsize=0, env={}) as proc:
        try:
            lab = Lab(proc)
            if supervised:
                lab.health()
            hello = deepcopy(HELLO)
            hello["frame"]["d"]["heartbeat_interval"] = 3_600_000
            access = deepcopy(ACCESS)
            access["cache"]["until_ms"] = 3_600_000
            check.assertEqual(lab.ask(hello)["gateway"]["op"], 2)
            check.assertTrue(lab.ask(READY)["ready"])
            check.assertTrue(lab.ask(access)["cached"])
            yield lab
            proc.stdin.close()
            check.assertEqual(proc.wait(timeout=8), 0)
            check.assertFalse(proc.stdout.read() or proc.stderr.read())
        finally:
            if proc.poll() is None:
                proc.kill()


def packet(cmd, generation=7, token=2):
    target = dict(bot_id=10, guild_id=1, worker_id="w1", generation=generation,
                  token=token, command_id="play", tts_request_id="speech")
    command = dict(cmd, bot_id=10, guild_id=1, generation=generation)
    return {"voice": dict(target=target, command=command)}


def send(lab, cmd, **kw):
    row = packet(cmd, **kw)
    result = lab.ask(row)["voice"]
    for key, value in row["voice"]["target"].items():
        check.assertEqual(result[key], value)
    check.assertEqual(result["local_command_id"], cmd["command_id"])
    check.assertNotIn("text", result)
    return result


def check_startup(binaries):
    # Recusar o processo antes de aceitar entrada externa. Um marcador
    # incompleto não pode emprestar o prazo de uma operação posterior.
    for line in (b"", b'{"v":1,"op":"worker.ready","v":1}\n',
                 b'{"v":1,"op":"worker.ready","extra":1}\n',
                 b'{"v":1,"op":"worker.ready"}'):
        script = f"import sys; sys.stdout.buffer.write({line!r})"
        result = subprocess.run([binaries / "hybrid-gateway", "--fixture", "--voice-lab",
                                 sys.executable, "-I", "-B", "-c", script],
                                input=b'{"metrics":true}\n', env={}, timeout=6, capture_output=True)
        check.assertNotEqual(result.returncode, 0)
        check.assertFalse(result.stdout)
        check.assertIn(b"worker_not_ready", result.stderr)


def trace(binaries, stop):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with launch(binaries, root) as lab:
            check.assertEqual(lab.ask({"worker": PLAY}), {"error": "invalid_voice"})
            wrong = packet(PLAY)
            wrong["voice"]["target"]["guild_id"] = 2
            check.assertEqual(lab.ask(wrong), {"error": "wrong_target"})
            check.assertEqual(send(lab, dict(PLAY, engine="other"))["error"], "unsupported_source")
            first = send(lab, PLAY)
            check.assertFalse(first["terminal"])
            check.assertEqual(send(lab, PLAY), first)
            check.assertEqual(send(lab, dict(PLAY, text="conflict"))["error"], "conflict")
            check.assertEqual(send(lab, QUERY, token=9)["error"], "conflict")
            check.assertEqual(lab.ask({"advance_ms": stop*20}), {"now_ms": stop*20})
            lab.ping(53)
            if stop < 1800:
                ack = send(lab, CUT)
                check.assertTrue(ack["cancel_acknowledged"])
                check.assertFalse(ack["terminal"])
                check.assertEqual(ack["outcome"], "unknown")
                check.assertEqual(send(lab, CUT), ack)
                lab.ask({"advance_ms": 1})
            proof = send(lab, QUERY)
            check.assertTrue(proof["terminal"], proof)
            check.assertEqual(proof["outcome"], "completed" if stop == 1800 else "cancelled")
            check.assertEqual(proof["frames"], stop)
            check.assertEqual(send(lab, QUERY), proof)
        if stop == 600:
            # Mesmo diretório após saída da origem anterior. O recibo perdido
            # não pode ser substituído por status ou por outra reprodução.
            with launch(binaries, root, generation=8) as lab:
                check.assertEqual(send(lab, PLAY, generation=8)["error"], "uncertain")
                repeat = send(lab, PLAY, generation=8)
                check.assertFalse(repeat["terminal"])
                check.assertEqual(repeat["outcome"], "unknown")
    print("trace", stop, proof["outcome"], flush=True)


def receipt(lab, event, expected):
    lab.click(event)
    check.assertEqual(lab.read(), dict(event_id=event["event_id"], error=expected))


def integrated(binaries, count):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for label in ("a", "updated", "broken"):
            package(root, label)
        event = dict(CLICKS[0], event_id="301")
        with launch(binaries, root, supervised=True) as lab:
            parent = psutil.Process(lab.process.pid)
            initial = lab.health()
            [audio] = [c.pid for c in parent.children() if c.pid != initial]
            check.assertFalse(send(lab, PLAY)["terminal"])
            lab.click(event)
            lab.expect_click(event, ACTIONS[0])
            card(lab, 302, True, "ping")
            for index, op in enumerate(("apply", "rollback", "redo", "apply")):
                change = dict(action=op)
                if op == "apply":
                    change["release"] = "broken" if index else "updated"
                request = dict(operation_id=f"composed-{index}", expected_generation=index,
                               change=change)
                lab.send({"supervisor": {"update": request}})
                lab.ping(303 + index)
                reply = lab.read()["supervisor"]
                check.assertEqual(reply["generation"], min(index+1, 3))
                if index == 3:
                    check.assertEqual(reply["error"], "help_probe_failed")
                else:
                    check.assertTrue(reply["ok"], reply)
                check.assertIn(audio, [c.pid for c in parent.children()])
                check.assertNotEqual(reply["worker_pid"], initial)
                check.assertFalse(send(lab, QUERY)["terminal"])
                receipt(lab, event, "duplicate")
                card(lab, 310 + index, False, None,
                     "Meus comandos" if index == 1 else "Comandos atualizados")
            check.assertTrue(send(lab, CUT)["cancel_acknowledged"])
            proof = send(lab, QUERY)
            check.assertEqual(proof["outcome"], "cancelled")
            check.assertTrue(proof["terminal"])
            print("same mixer process across four updates, cancelled after", proof["frames"],
                  "frames", flush=True)
            elapsed = []
            for i in range(count):
                event = dict(CLICKS[0], event_id=str(1000+i))
                start = time.perf_counter_ns()
                lab.click(event)
                lab.expect_click(event, ACTIONS[0])
                elapsed.append(time.perf_counter_ns()-start)
            if elapsed:
                elapsed.sort()
                print(json.dumps(dict(accepted=count, p50_ms=elapsed[count//2]/1e6,
                                      p95_ms=elapsed[count*95//100]/1e6,
                                      gateway_kib=parent.memory_info().rss//1024)), flush=True)
            receipt(lab, event, "duplicate")
        with launch(binaries, root, generation=8, supervised=True) as lab:
            receipt(lab, event, "duplicate")
            receipt(lab, dict(event, protocol="43"), "conflict")
            if count > 4096:
                receipt(lab, dict(CLICKS[0], event_id="301"), "stale")
            else:
                lab.dispatch(help_event(True, "ping"), 302)
                check.assertEqual(lab.read()["error"], "duplicate")
            card(lab, count + 1100, True, None, "Comandos atualizados")
            check.assertEqual(send(lab, PLAY, generation=8)["error"], "uncertain")
        print("durable receipts and worker restart OK", flush=True)


def pace(binaries):
    # Somente o teste externo lê a captura, depois de o worker fechar o arquivo.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for label in ("a", "updated"):
            package(root, label)
        with launch(binaries, root, supervised=True, paced=True) as lab:
            check.assertFalse(send(lab, PLAY)["terminal"])
            until = time.monotonic() + 50
            changed = False
            cursor = 0
            while True:
                check.assertLess(time.monotonic(), until)
                proof = send(lab, QUERY)
                check.assertGreaterEqual(proof["frames"], cursor)
                cursor = proof["frames"]
                if proof["terminal"]:
                    break
                if not changed and cursor >= 600:
                    req = dict(operation_id="paced", expected_generation=0,
                               change=dict(action="apply", release="updated"))
                    lab.send({"supervisor": {"update": req}})
                    lab.ping(701)
                    check.assertTrue(lab.read()["supervisor"]["ok"])
                    card(lab, 702, True, None, "Comandos atualizados")
                    changed = True
                time.sleep(.25)
            check.assertTrue(changed)
            check.assertEqual((cursor, proof["outcome"]), (1800, "completed"))
        rows = [json.loads(line) for line in (root / "capture/10-1.jsonl").read_bytes().splitlines()]
        check.assertEqual(len(rows), 1800)
        delays = []
        with (root / "capture/10-1.pcm").open("rb") as stream:
            for i, row in enumerate(rows):
                check.assertTrue(row["speech"])
                expected = b"".join(struct.pack("<hh", 1+i+j, -(18+3*i+7*j)) for j in range(960))
                check.assertEqual(stream.read(3840), expected, f"quadro {i}")
                delays.append(row["at_us"] - row["due_us"])
            check.assertFalse(stream.read(1))
        check.assertGreaterEqual(min(delays), 0)
        skipped = (rows[-1]["due_us"] - rows[0]["due_us"])//20000 + 1 - len(rows)
        print(json.dumps(dict(frames=len(rows), pcm_bytes=len(rows)*3840, empty_ticks=skipped,
                              delay_p95_us=sorted(delays)[1709], max_us=max(delays),
                              late=sum(d > 20000 for d in delays))), flush=True)


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("bin_dir", type=Path)
    parser.add_argument("--load", action="store_true")
    parser.add_argument("--paced", action="store_true")
    options = parser.parse_args()
    path = options.bin_dir.resolve(strict=True)
    check_startup(path)
    for boundary in (0, 600, 1500, 1700, 1800):
        trace(path, boundary)
    integrated(path, 4200 if options.load else 0)
    if options.paced:
        pace(path)
