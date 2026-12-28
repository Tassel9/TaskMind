"""Offline EmbeddingAdapter backed by the isolated BGE worker for evals."""

from __future__ import annotations

import asyncio
import json
import math
import os
import subprocess
from contextlib import suppress
from pathlib import Path

from tests.eval.memory_vectors import SNAPSHOT_ID

# Allow only the runtime paths and platform settings needed by the local worker.
_ENV_KEYS = (
    "PATH",
    "HOME",
    "USERPROFILE",
    "SYSTEMROOT",
    "WINDIR",
    "SYSTEMDRIVE",
    "TEMP",
    "TMP",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMDATA",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
)


class LocalBGE:
    """Share a single CPU worker and serialize complete request/response pairs."""

    model_name = f"BAAI/bge-small-zh-v1.5@{SNAPSHOT_ID}"
    dimensions = 512

    def __init__(self, python: Path, packages: Path, *, timeout_seconds: float = 60):
        self.python = Path(python).resolve()
        self.packages = Path(packages).resolve()
        self.timeout_seconds = timeout_seconds
        self._lock = asyncio.Lock()
        self._process: asyncio.subprocess.Process | None = None

    async def __aenter__(self) -> LocalBGE:
        async with self._lock:
            if self._process is not None:
                raise RuntimeError("LocalBGE is already running")
            self._process = await asyncio.create_subprocess_exec(
                str(self.python),
                "-I",
                "-B",
                "-X",
                "utf8",
                str(Path(__file__).resolve().with_name("memory_vectors.py")),
                "--packages",
                str(self.packages),
                env={key: os.environ[key] for key in _ENV_KEYS if key in os.environ},
                cwd=self.python.parent,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                limit=1024 * 1024,
            )
            # Load the model before timing the first real request.
            await self._exchange((), query=False)
        return self

    async def __aexit__(self, exc_type, exc_value, traceback) -> None:
        await self.close()

    async def embed_documents(
        self, texts: tuple[str, ...]
    ) -> tuple[tuple[float, ...], ...]:
        async with self._lock:
            vectors = []
            for offset in range(0, len(texts), 16):
                batch = await self._exchange(texts[offset : offset + 16], query=False)
                vectors.extend(batch)
            return tuple(vectors)

    async def embed_query(self, text: str) -> tuple[float, ...]:
        async with self._lock:
            return (await self._exchange((text,), query=True))[0]

    async def _exchange(
        self, texts: tuple[str, ...], *, query: bool
    ) -> tuple[tuple[float, ...], ...]:
        worker = self._process
        if worker is None or worker.stdin is None or worker.stdout is None:
            raise RuntimeError("LocalBGE requires an active async context")
        data = json.dumps({"texts": texts, "query": query}, ensure_ascii=False)
        try:
            async with asyncio.timeout(self.timeout_seconds):
                worker.stdin.write(data.encode("utf-8") + b"\n")
                await worker.stdin.drain()
                line = await worker.stdout.readline()
                if not line:
                    raise RuntimeError("BGE worker exited without returning vectors")
                rows = json.loads(line)
                if not isinstance(rows, list) or len(rows) != len(texts):
                    raise ValueError("Unexpected BGE vector count")
                if any(
                    not isinstance(row, list)
                    or len(row) != self.dimensions
                    or not all(math.isfinite(v) for v in row)
                    for row in rows
                ):
                    raise ValueError("Invalid BGE vector")
                return tuple(tuple(row) for row in rows)
        except BaseException:
            # A late response after cancellation could otherwise feed the next query.
            await self._stop(force=True)
            raise

    async def _stop(self, *, force: bool = False) -> None:
        worker, self._process = self._process, None
        if worker is None:
            return
        try:
            if worker.stdin is not None:
                worker.stdin.close()
            if not force:
                with suppress(TimeoutError):
                    await asyncio.wait_for(worker.wait(), timeout=5)
        finally:
            if worker.returncode is None:
                with suppress(ProcessLookupError):
                    worker.kill()
                await asyncio.wait_for(worker.wait(), timeout=5)

    async def close(self) -> None:
        async with self._lock:
            await self._stop()
