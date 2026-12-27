"""A test-only STDIO server with an injected closed-world fake. Never shipped in the plugin."""

from pathlib import Path
from tempfile import TemporaryDirectory

import anyio

from qqmail.server import Runtime, serve
from tests.fakes import context

if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        anyio.run(serve, Runtime(lambda: context(Path(folder))))
