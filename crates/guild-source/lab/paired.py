"""Teste da #56 com o leitor em memória do servidor da #59, sem socket."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "hybrid" / "python"))
from feedback import FeedbackService, MAX_BYTES, Server


async def main():
    service = await FeedbackService.create()
    server = Server(service, None)
    assert len(service.views) == 3
    # A sonda Rust valida o contrato da #59 e mantém o Gateway e o cliente
    # MongoDB. O teste fornece bytes ao servidor em vez de abrir uma conexão.
    process = subprocess.Popen(
        [sys.argv[1], sys.argv[2], "--fixtures"], env={},
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    )
    try:
        for i in range(8):
            line = process.stdout.readline(MAX_BYTES + 1)
            assert line.endswith(b"\n") and len(line) <= MAX_BYTES
            reader = asyncio.StreamReader()
            reader.feed_data(line)
            reader.feed_eof()
            reply = await server.receive(reader)
            assert reply["status"] == "ok" and reply["ephemeral"] is True, reply
            assert reply["event_id"] == str(101 + i)
            process.stdin.write(json.dumps(reply).encode() + b"\n")
            process.stdin.flush()
        process.stdin.close()
        report = json.loads(process.stdout.readline(MAX_BYTES + 1))
        assert process.wait(timeout=5) == 0
        assert not process.stdout.read() and server.calls == 8
        assert report["pid"] == process.pid and report["bridge"] is None
        print(json.dumps(dict(report, python=os.getpid(), calls=server.calls,
                              restored=len(service.views), callbacks=service.callbacks)))
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        process.stdin.close()
        process.stdout.close()


if __name__ == "__main__":
    asyncio.run(main())
