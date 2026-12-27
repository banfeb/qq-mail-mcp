"""A test-only STDIO server with an injected closed-world fake. Never shipped in the plugin."""

from pathlib import Path
from tempfile import TemporaryDirectory

import anyio

from qqmail.server import Runtime, serve
from tests.fakes import context


def mailbox(path):
    ctx = context(path)
    # Simulate a user opting in from the local organizer prompt.
    ctx.ui.remember_days = 90
    return ctx


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        anyio.run(serve, Runtime(lambda: mailbox(Path(folder))))
