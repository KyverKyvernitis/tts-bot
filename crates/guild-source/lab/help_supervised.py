"""Teste do Gateway, do atualizador e de duas rotas no mesmo auxiliar de laboratório."""
from copy import deepcopy
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(HERE))
from supervised import ACCESS, ACTIONS, CLICKS, HELLO, Lab, PING, READY, SLASH, check, prepare

FILES = ("cogs/utility.py", "cogs/tts/aliases.py", "cogs/tts/interface/visoes_base.py",
         "cogs/tts/utils/app_commands.py", "shared/help_catalog.json", "utility/commands/help.py",
         "utility/help_center.py", "utility/help_activity.py")


def package(root, version):
    prepare(root, version)
    bundle = root / "releases" / version
    worker = bundle / "hybrid/python"
    (worker / "feedback.py").rename(worker / "feedback_base.py")
    shutil.copyfile(HERE / "help_fixture.py", worker / "feedback.py")
    (bundle / "modules.json").write_text('{"modules":{"feedback":[],"utility":[]}}')
    (bundle / "config.py").write_text("GAMES_RACES_ENABLED = False\n")
    for path in FILES:
        target = bundle / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / path, target)
    view = bundle / "utility/help_center.py"
    if version == "updated":
        view.write_text(view.read_text().replace("Meus comandos", "Comandos atualizados"))
    if version == "broken":
        view.write_text(view.read_text().replace('help:v1:{source}:{owner.id}', 'help:v1:{source}:999'))


def help_event(slash, subject):
    row = deepcopy(SLASH if slash else PING)
    data = row["frame"]["d"]
    if slash:
        data["data"]["name"] = "help"
        if subject is not None:
            data["data"]["options"] = [dict(name="assunto", type=3, value=subject)]
    else:
        data["content"] = "\x1e_HeLp" + (" " + subject if subject else "") + "\x1f"
    return row


def card(lab, number, slash, subject=None, title=None):
    row = help_event(slash, subject)
    lab.dispatch(row, number)
    reply = lab.read()
    check.assertEqual(reply["event_id"], str(number))
    result = reply["result"]
    check.assertEqual(result["actor_id"], "12")
    check.assertEqual(result["route"], "help")
    check.assertIs(result["ephemeral"], slash)
    actions = result["actions"]
    check.assertEqual([a["kind"] for a in actions],
                      ["defer", "edit_original"] if slash else ["send", "delete_source"])
    sent = actions[int(slash)]
    check.assertEqual(sent["flags"], 32768)
    check.assertEqual(sent["allowed_mentions"]["parse"], [])
    check.assertEqual(sent["components"][0]["type"], 17)
    # Perfil sem worker de música, como o vetor de abertura da #59.
    check.assertNotIn("category:music", json.dumps(sent["components"]))
    if title:
        check.assertIn(title, json.dumps(sent["components"], ensure_ascii=False))
    if not slash:
        check.assertEqual(actions[1]["message_id"], str(number))
        check.assertTrue(actions[1]["after_send"])
    lab.dispatch(row, number)
    check.assertEqual(lab.read(), {"event_id": str(number), "error": "duplicate"})


def exercise(lab, peer=None):
    first = lab.health()
    hello = deepcopy(HELLO)
    hello["frame"]["d"]["heartbeat_interval"] = 60000
    check.assertEqual(lab.ask(hello)["gateway"]["op"], 2)
    check.assertTrue(lab.ask(READY)["ready"])
    check.assertTrue(lab.ask(ACCESS)["cached"])
    if peer:
        from worker_link import PLAY, QUERY, CUT
        check.assertTrue(lab.ask(dict(worker=PLAY))["worker"]["fresh"])
    for i, subject in enumerate((None, "ping", "Voz", "inexistente")):
        for slash in (False, True):
            card(lab, 200 + i * 2 + slash, slash, subject, "Meus comandos" if subject is None else None)
    lab.click(CLICKS[0])
    lab.expect_click(CLICKS[0], ACTIONS[0])
    check.assertEqual(lab.health(), first)
    invalid = help_event(True, "ping")
    invalid["frame"]["d"]["data"]["options"][0]["type"] = 6
    lab.dispatch(invalid, 220)
    check.assertEqual(lab.read()["error"], "invalid_subject")
    wrong = help_event(False, None)
    wrong["frame"]["d"]["content"] = "!help"
    lab.dispatch(wrong, 221)
    check.assertEqual(lab.read()["error"], "unsupported")
    access = deepcopy(ACCESS)
    access["cache"]["utility"] = False
    check.assertTrue(lab.ask(access)["cached"])
    lab.dispatch(help_event(True, None), 222)
    check.assertEqual(lab.read()["error"], "denied")
    check.assertTrue(lab.ask(ACCESS)["cached"])
    for i, action in enumerate(("apply", "rollback", "redo", "apply")):
        change = dict(action=action)
        if action == "apply":
            change["release"] = "broken" if i else "updated"
        req = dict(operation_id=f"test-{i}", expected_generation=i, change=change)
        msg = {"supervisor": {"update": req}}
        lab.send(msg)
        lab.ping(240 + i)
        swap = lab.read()["supervisor"]
        check.assertEqual(swap["core_pid"], lab.process.pid)
        check.assertTrue(swap["help_ready"], swap)
        if i == 3:
            check.assertEqual(swap["error"], "help_probe_failed")
            check.assertEqual(swap["generation"], 3)
            check.assertEqual(lab.ask(msg)["supervisor"]["error"], "already_failed")
        else:
            check.assertEqual(swap["result"]["impact"], dict(changed=["utility"], affected=["utility"]))
            check.assertTrue(lab.ask(msg)["supervisor"]["result"]["replayed"])
        check.assertEqual(swap["active"], "a" if i == 1 else "updated")
        # A troca substitui o auxiliar, sem admitir uma segunda vez o mesmo
        # evento nem apagar a sessão criada no processo do worker.
        lab.dispatch(help_event(False, None), 200)
        check.assertEqual(lab.read(), {"event_id": "200", "error": "duplicate"})
        if peer:
            state = lab.ask(dict(worker=QUERY))["worker"]
            check.assertEqual(state["status"], "pending")
            check.assertFalse(state["fresh"])
        card(lab, 250 + i, True, None, "Meus comandos" if i == 1 else "Comandos atualizados")
        lab.click(dict(CLICKS[0], event_id=str(270+i)))
        lab.expect_click(dict(CLICKS[0], event_id=str(270+i)), ACTIONS[0])
    if peer:
        check.assertTrue(lab.ask(dict(worker=CUT))["worker"]["fresh"])
        check.assertEqual(lab.ask(dict(worker=QUERY))["worker"]["status"], "unknown")
        proof = lab.ask(dict(worker=QUERY))["worker"]["receipt"]
        check.assertEqual((proof["command_id"], proof["outcome"]), ("play", "cancelled"))
        print("One worker session through four changes, final cancellation confirmed")
    print("12 cards, 16 duplicates, 5 feedbacks, 4 pings, 3 refusals, apply/rollback/redo + broken probe OK")


def run(binary, peer=None):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for name in ("a", "updated", "broken"):
            package(root, name)
        command = [binary, "--fixture", "--supervised-pair", root, sys.executable, "a"]
        if peer:
            command.extend(["--worker-lab", peer])
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, bufsize=0, env={}) as proc:
            try:
                exercise(Lab(proc), peer)
                proc.stdin.close()
                check.assertEqual(proc.wait(timeout=7), 0)
                check.assertFalse(proc.stdout.read() or proc.stderr.read())
            finally:
                if proc.poll() is None:
                    proc.kill()


if __name__ == "__main__":
    run(*(Path(arg).resolve(strict=True) for arg in sys.argv[1:]))
