"""Independent generated ledgers with targets fixed before inference."""

from dataclasses import asdict, dataclass
from itertools import product
from pathlib import Path
from random import Random

from app.harness.rsi.capabilities import Case
from app.harness.rsi.capabilities.execution import Lookup
from app.harness.rsi.optimizer import history
from app.tools.builtin.read_file import ReadFileTool

from .rsi_cases import digest
from .rsi_local import MODEL
from .rsi_replay import same


@dataclass(frozen=True)
class Fixture:
    name: str
    split: str
    layout: str
    count: int
    sku: str
    field: str
    files: dict[str, str]
    truth: dict[str, str]

    @property
    def query(self):
        return Lookup(sku=self.sku, field=self.field, sources=tuple(self.files))

    def case(self, limit):
        return Case(digest(asdict(self)), self.query.node, self.split, MODEL, limit)

    async def read(self, folder: Path):
        tool = ReadFileTool(folder)
        files = {}
        for source, body in self.files.items():
            name = source + ".txt"
            (folder / name).write_bytes(body.encode())
            files[name] = await tool.execute({"path": name})
            same(files[name], body, "read_file")
        return history(files)


def tasks(split):
    times = {"validation": 1, "holdout": 3}[split]
    rng = Random("TaskMind/R5/value-only/" + split)
    items = []
    # Four independent single-source draws match the four multi-source conditions.
    settings = [(1, False)] * 4 + list(product([2, 3], [False, True]))
    for _, layout, n, (sources, conflict) in product(
        range(times), ["inline", "adjacent"], [2, 4, 6], settings
    ):
        name = f"{split}-{len(items):03}"
        field = "fee" if split == "validation" else "bid"
        sku = "K" + str(rng.randrange(100000, 1000000))
        different = rng.randrange(sources) if conflict else None
        common, alt = rng.sample(range(1000, 10000), 2)
        files, truth = {}, {}
        for index in range(sources):
            label = f"S{index + 1}"
            target = alt if index == different else common
            truth[label] = str(target)
            records = []
            for j in range(n):
                code = sku if j == 0 else sku[:-1] + str((int(sku[-1]) + j) % 10)
                value = target if j == 0 else rng.randrange(1000, 10000)
                sep = " " if layout == "inline" else "\n"
                records.append(
                    f"batch={rng.randrange(10, 100)}\n"
                    f"sku={code}{sep}{field}={value}\nunit=CNY"
                )
            rng.shuffle(records)
            # Non-matching preamble ensures even short complete files are compressible.
            preamble = "".join(
                f"audit={rng.randrange(10**8, 10**9)}\n" for _ in range(12)
            )
            files[label] = preamble + "\n" + "\n\n".join(records) + "\n\nend=ok"
        items.append(Fixture(name, split, layout, n, sku, field, files, truth))
    rng.shuffle(items)
    return items
