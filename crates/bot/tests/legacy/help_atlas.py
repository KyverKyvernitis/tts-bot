"""Cruza o pacote da #59 com os ensaios de Atlas em 68c4c8b3 e 776af5f8.

python3 -I -B crates/bot/tests/legacy/help_atlas.py REF ATLAS DIRETORIO_DOS_BINARIOS
ATLAS é uma cópia local e separada do commit. Nada é escrito nas duas referências.
"""

from argparse import ArgumentParser
from contextlib import contextmanager
from copy import deepcopy
from functools import partial
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest import TestCase
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[3] / "hybrid/python"))
from bundle import build

check = TestCase()


def prepare(reference, root, version):
    package = root / "releases" / version
    build(reference, package, utility=version != "feedback")
    # As mesmas duas variantes de help_supervised.package. Só as cópias
    # mudam. O auxiliar é o produto testado, sem help_fixture.py.
    if version in {"updated", "broken"}:
        view = package / "utility/help_center.py"
        code = view.read_text(encoding="utf-8")
        old, new = (("Meus comandos", "Comandos atualizados") if version == "updated"
                    else ("help:v1:{source}:{owner.id}", "help:v1:{source}:999"))
        check.assertIn(old, code)
        view.write_text(code.replace(old, new), encoding="utf-8")


@contextmanager
def gateway(binary, root, version, named, peer=None):
    mode = "--supervised" if named else "--supervised-pair"
    args = [binary, "--fixture", mode, root, sys.executable, version]
    if peer:
        args.extend(["--worker-lab", peer])
    with subprocess.Popen(args, env={}, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, bufsize=0) as proc:
        try:
            yield proc
            proc.stdin.close()
            check.assertEqual(proc.wait(timeout=8), 0)
            check.assertFalse(proc.stdout.read() or proc.stderr.read())
        finally:
            if proc.poll() is None:
                proc.kill()
    check.assertFalse((root / "feedback.sock").exists())


def invalid_subjects(suite, lab):
    """O Gateway de Atlas admite assuntos maiores que o contrato local."""
    initial = lab.health()
    for start, slash in ((600, False), (610, True)):
        suite.card(lab, start, slash, "Ω" * 100)
        for event, subject in enumerate(("Ω" * 101, "ab\ncd"), start + 1):
            frame = suite.help_event(slash, subject)
            lab.dispatch(frame, event)
            check.assertEqual(lab.read(), {"event_id": str(event), "error": "worker_rejected"})
            lab.dispatch(frame, event)
            check.assertEqual(lab.read(), {"event_id": str(event), "error": "duplicate"})
            check.assertEqual(lab.health(), initial)
        suite.card(lab, start + 3, slash, "ping")
    event = dict(suite.CLICKS[0], event_id="620")
    lab.click(event)
    lab.expect_click(event, suite.ACTIONS[0])
    check.assertEqual(lab.health(), initial)
    print("Limites · 4 cartões, 4 recusas, 8 duplicatas e 1 confirmação no mesmo PID", flush=True)


def feedback_only(suite, lab):
    """A prova privada do pacote de uma família continua obrigatória."""
    worker = lab.health()
    hello = deepcopy(suite.HELLO)
    hello["frame"]["d"]["heartbeat_interval"] = 60_000
    check.assertEqual(lab.ask(hello)["gateway"]["op"], 2)
    check.assertTrue(lab.ask(suite.READY)["ready"])
    check.assertTrue(lab.ask(suite.ACCESS)["cached"])
    check.assertFalse(lab.ask({"supervisor": "status"})["supervisor"]["help_ready"])
    for event, slash in enumerate((False, True), 401):
        frame = suite.help_event(slash, "ping")
        lab.dispatch(frame, event)
        check.assertEqual(lab.read(), {"event_id": str(event), "error": "help_unavailable"})
        lab.dispatch(frame, event)
        check.assertEqual(lab.read(), {"event_id": str(event), "error": "duplicate"})
        lab.ping(event + 10, slash=slash)
    lab.click(suite.CLICKS[0])
    lab.expect_click(suite.CLICKS[0], suite.ACTIONS[0])
    check.assertEqual(lab.health(), worker)


def run(reference, atlas, binaries, composed_test=False, paced=False):
    sys.path.insert(0, str(atlas / "crates/guild-source/lab"))
    import help_supervised as suite

    binary = (binaries / "hybrid-gateway").resolve(strict=True)
    peer = (binaries / "examples/control_peer").resolve(strict=True)
    for named in (False, True):
        print("socket" if named else "par anônimo", flush=True)
        with tempfile.TemporaryDirectory(prefix="atlas59-") as folder:
            root = Path(folder).resolve()
            for name in ("a", "updated", "broken"):
                prepare(reference, root, name)
            with gateway(binary, root, "a", named, peer) as proc:
                lab = suite.Lab(proc)
                suite.exercise(lab, peer)
                if not hasattr(suite, "check_limits"):
                    invalid_subjects(suite, lab)  # candidatas anteriores à admissão no Gateway
        with tempfile.TemporaryDirectory(prefix="atlas59-") as folder:
            root = Path(folder).resolve()
            prepare(reference, root, "feedback")
            with gateway(binary, root, "feedback", named) as proc:
                feedback_only(suite, suite.Lab(proc))
            print("Apenas feedback · 2 ajudas indisponíveis, 2 duplicatas, 2 pings e 1 confirmação", flush=True)

    if composed_test:
        # A partir de 776af5f8. Manter lançador, diário, trocas, voz e
        # asserções de Atlas. Substituir só a montagem dos pacotes em memória.
        import composed
        with patch.object(composed, "package", partial(prepare, reference)):
            composed.integrated(binaries, 0)     # ajuda repetida após reinício
            composed.integrated(binaries, 4200)  # ID já fora da janela
            if paced:
                composed.pace(binaries)


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    for arg in ("reference", "atlas", "binaries"):
        parser.add_argument(arg, type=Path)
    parser.add_argument("--composed", action="store_true", help="Inclui diário e mixer em 776af5f8")
    parser.add_argument("--paced", action="store_true", help="Inclui --composed e a captura de 36 s")
    options = parser.parse_args()
    run(options.reference.resolve(strict=True), options.atlas.resolve(strict=True),
        options.binaries.resolve(strict=True), options.composed or options.paced, options.paced)
