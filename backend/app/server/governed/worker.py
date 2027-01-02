"""Outbound, authenticated text worker. Enrol on the control host, run anywhere."""

from __future__ import annotations

import argparse
import asyncio
import os
import ssl
import sys
from contextlib import suppress
from pathlib import Path

import httpx

from .agent import ServerAgent
from .client import _origin, _private_file, _read_token
from .cluster import Cluster
from .journal import Journal
from .paths import local_path, regular_file

VERSION = "1.0"


class Worker:
    def __init__(self, http, agent):
        self.http = http
        self.agent = agent
        self.profile = agent.version

    async def call(self, method, **payload):
        response = await self.http.post("/worker/" + method, json=payload)
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict) or result.get("cancelled"):
            raise ValueError("worker lease inactive")
        return result

    async def _renew(self, lease, ttl):
        while True:
            await asyncio.sleep(ttl / 3)
            await self.call("renew", **lease)

    async def _execute(self, lease):
        data = await self.call("start", **lease)
        if not data.get("checkpoint"):
            self.agent.prompt = data["instruction"]
            try:
                draft, tokens = await self.agent.write(
                    data["prompt"], lease["job_id"], lease["job_id"]
                )
            except Exception:
                await self.call("uncertain", **lease)
                return
            # Replay the same bytes after a lost acknowledgement, never inference.
            for attempt in range(3):
                try:
                    await self.call("checkpoint", **lease, draft=draft, tokens=tokens)
                    break
                except httpx.TransportError:
                    if attempt == 2:
                        raise
                    await asyncio.sleep(0.25)
        await self.call("finish", **lease)

    async def once(self, claimed=None):
        claim = await self.call(
            "claim", profile=self.profile, version=VERSION, protocol=1
        )
        lease = claim["lease"]
        if not lease:
            return False
        if claimed is not None:
            claimed()
        tasks = [
            asyncio.create_task(self._renew(lease, claim["ttl"])),
            asyncio.create_task(self._execute(lease)),
        ]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return True

    async def loop(self, once=False, *, extra=False, claimed=None):
        delay = 0.2
        while True:
            try:
                worked = await self.once(claimed)
                if once or (extra and not worked):
                    return
                delay = 0.2
                if not worked:
                    await asyncio.sleep(delay)
            except (httpx.HTTPError, ValueError, KeyError) as exc:
                if once or (
                    isinstance(exc, httpx.HTTPStatusError)
                    and exc.response.status_code == 401
                ):
                    raise
                print("Worker unavailable or lease lost. Retrying.", file=sys.stderr)
                if extra:
                    return
                await asyncio.sleep(delay)
                delay = min(5, delay * 2)


async def run(args, token):
    verify = ssl.create_default_context(cafile=args.ca_file)
    async with (
        httpx.AsyncClient(
            base_url=args.url,
            verify=verify,
            trust_env=False,
            follow_redirects=False,
            headers={"Authorization": "Worker " + token},
            timeout=6,
        ) as http,
        asyncio.TaskGroup() as group,
    ):
        # One slot polls while idle. A successful claim opens one more slot,
        # up to the configured bound. Idle secondary slots retire automatically.
        active = 0

        def expand():
            nonlocal active
            if active < args.slots and not args.once:
                active += 1
                group.create_task(slot(True))

        async def slot(extra):
            nonlocal active
            agent = ServerAgent(args.provider, None)
            try:
                await Worker(http, agent).loop(args.once, extra=extra, claimed=expand)
            finally:
                active -= 1
                await agent.close()

        active = 1
        group.create_task(slot(False))


def main(argv=None):
    parser = argparse.ArgumentParser(description="TaskMind worker")
    sub = parser.add_subparsers(dest="action", required=True)
    add = sub.add_parser("enroll")
    add.add_argument("--data-dir", required=True, type=Path)
    add.add_argument("--id", required=True)
    add.add_argument("--capacity", type=int, choices=range(1, 33), default=1)
    launch = sub.add_parser("run")
    launch.add_argument("--url", type=_origin, required=True)
    launch.add_argument(
        "--provider", choices=["openai", "deepseek", "qwen", "anthropic"], required=True
    )
    launch.add_argument("--once", action="store_true")
    launch.add_argument("--slots", type=int, choices=range(1, 33), default=1)
    launch.add_argument("--ca-file", type=Path)
    for cmd in (add, launch):
        cmd.add_argument("--credential", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        path = local_path(args.credential)
        if args.action == "enroll":
            accounts = local_path(args.data_dir) / "accounts.sqlite3"
            regular_file(accounts)
            cluster = Cluster(Journal(accounts), True, "")
            with _private_file(path) as f:
                try:
                    token = cluster.enroll(args.id, args.capacity)
                    f.write(token.encode("ascii"))
                    f.flush()
                    os.fsync(f.fileno())
                except OSError:
                    with suppress(Exception):
                        if "token" in locals():
                            cluster.control(args.id, "disable")
                    raise
            return 0
        token = _read_token(path)
        asyncio.run(run(args, token))
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception:
        print(
            "Worker command failed. Check identity, model and server.", file=sys.stderr
        )
        return 2


if __name__ == "__main__":
    sys.exit(main())
