"""The phone has a dedicated networking thread and workers that never use stdio pipes."""
from __future__ import annotations

import asyncio
import os
import subprocess


def run(coro):
    # The Windows Proactor in Python 3.11 can raise 10054 on a cancelled range
    # transfer during shutdown(), skipping close() and Server._detach(). Select
    # only for the private listener, keeping other event loops untouched.
    if os.name != "nt":
        return asyncio.run(coro)

    def create_loop():
        loop = asyncio.SelectorEventLoop()
        asyncio.set_event_loop(loop)
        return loop

    try:
        with asyncio.Runner(loop_factory=create_loop) as runner:
            return runner.run(coro)
    finally:
        asyncio.set_event_loop(None)


class _FileWorker:
    def __init__(self, child):
        self.child = child

    @property
    def returncode(self):
        return self.child.poll()

    def terminate(self):
        self.child.terminate()

    async def wait(self):
        return await asyncio.to_thread(self.child.wait)


async def spawn(*args, **options):
    """Windows Selector lacks subprocess support. Keep process creation and wait off the network thread."""
    if os.name != "nt" or not isinstance(asyncio.get_running_loop(), asyncio.SelectorEventLoop):
        return await asyncio.create_subprocess_exec(*args, **options)
    if any(options.get(field) != subprocess.DEVNULL for field in ("stdin", "stdout", "stderr")):
        raise ValueError("Обработчик должен передавать данные через файлы.")
    start = asyncio.create_task(asyncio.to_thread(subprocess.Popen, args, **options))
    try:
        return _FileWorker(await asyncio.shield(start))
    except asyncio.CancelledError:
        child = await start
        if child.poll() is None:
            child.terminate()
        await asyncio.to_thread(child.wait)
        raise
