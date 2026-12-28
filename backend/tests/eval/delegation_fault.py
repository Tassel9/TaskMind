"""Local fault injection. Only run as an isolated disposable subprocess."""

import json
import os
import sys
from pathlib import Path

from app.delegation.store import Store


def main():
    folder = Path.cwd()
    if not (folder / "isolated-probe").is_file():
        raise RuntimeError("Requires an isolated evaluation directory")
    data = json.load(sys.stdin)
    db = Store(folder / "jobs.sqlite")
    db.initialize()
    entry = db.submit("owner", "parent", "job", data["initial"], None, background=True)
    e, work = db.claim("owner", entry["job_id"], lease_seconds=0.5)
    assert work and db.reserve(e["job_id"], e["run_id"])
    volatile = []
    if data["arm"] == "durable":
        ack = db.send("owner", "parent", e["session_id"], data["update"], "steer", "m")
    else:
        volatile.append(data["update"])
        ack = dict(status="accepted")
    print(json.dumps(dict(entry=e, ack=ack)), flush=True)
    # Do not run graceful worker shutdown. No provider is configured here.
    os._exit(23)


if __name__ == "__main__":
    main()
