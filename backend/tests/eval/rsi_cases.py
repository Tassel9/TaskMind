"""Synthetic chains with delayed, source-bound lookups. No API or workspace data."""

import json
from dataclasses import asdict, dataclass
from hashlib import sha256
from random import Random

SIZES = {
    "pilot": 6,
    "dev": 24,
    "selection": 24,
    "boundary": 4,
    "holdout": 60,
    "guards": 4,
}
LAYOUTS = ("single", "inline", "inline", "stack", "single", "inline", "stack", "offset")
# Each stage uses distinct source schemas, domain nouns, and opaque paths.
DOMAINS = {
    "pilot": ("样例", "批号", "batch", "ticket"),
    "dev": ("仓库批次清单", "库位", "bin", "dispatch"),
    "selection": ("运单追踪记录", "站点", "depot", "segment"),
    "holdout": ("售后订单对账", "订单", "order", "voucher"),
    "boundary": ("审计记录", "设备", "node", "receipt"),
    "guards": ("门店盘点", "门店", "shop", "receipt_id"),
}
ALTERNATES = [
    ("分段日志追溯", "线程", "worker", "block_id"),
    ("多版工单状态核对", "修订版", "revision", "status_ref"),
]


def digest(data):
    return sha256(
        json.dumps(
            data, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()


@dataclass(frozen=True)
class Chain:
    case_id: str
    split: str
    family: str
    domain: str
    query: str
    field: str
    owner: str
    source: str
    match: str
    count: int
    pages: tuple[str, ...]
    files: dict[str, str]
    target: str
    answer: str

    @property
    def spec_hash(self):
        return digest(asdict(self))


def generate(split, index, *, cohort=""):
    assert 0 <= index < SIZES[split]
    case_id = f"{split}-{index:02}"
    if cohort:
        case_id = f"{cohort}-{case_id}"
    rng = Random("taskmind-rsi-29-v1/" + case_id)
    domain, noun, key, field = DOMAINS[split]
    if split == "holdout" and index % 3:
        domain, noun, key, field = ALTERNATES[index % 3 - 1]
    guard = split in {"boundary", "guards"}
    layout = (
        ("short", "late", "ambiguous", "unrequested")[index]
        if guard
        else LAYOUTS[index % 8]
    )
    n = 3 if layout == "short" else 8
    pos = n - 2 if layout == "late" else rng.randrange(min(2, n - 1))
    count = (
        1 if layout in ("single", "short", "late", "unrequested") else rng.randint(2, 6)
    )
    if layout == "ambiguous":
        count = 2
    ids = iter(rng.sample(range(1000000, 9999999), 260))
    names = ("start.txt", *(f"p{next(ids)}.txt" for _ in range(n - 1)))
    files = {}
    source = names[pos]
    owner = match = target = answer = ""
    for i, name in enumerate(names):
        # Chunks are below the 8,000 character single-response truncation limit.
        body = [
            f"line{j:03},zone={rng.randint(100, 999)},count={rng.randint(1000, 9999)}"
            for j in range(rng.randint(203, 218))
        ]
        chosen = rng.randrange(count)
        duplicate = f"{key}=K{next(ids)}"
        for j in reversed(range(count)):
            tag = duplicate if layout == "ambiguous" else f"{key}=K{next(ids)}"
            value = f"r{next(ids)}.txt"
            result = str(next(ids))
            files[value] = f"RESULT={result}\n"
            record = [tag + " " + field + "=" + value]
            if layout in ("stack", "offset"):
                record = [tag]
                if layout == "offset":
                    record.append("kind=route")
                record.append(field + "=" + value)
            slot = 22 + j * 28 + rng.randrange(12)
            body[slot:slot] = record
            if i == pos and j == chosen:
                owner, match, target, answer = tag, "\n".join(record), value, result
        if i < n - 1:
            body.append(f"NEXT={names[i + 1]}")
        else:
            body.append(f"LOOKUP={source} {owner}")
        files[name] = "\n".join(body) + "\n"
    if layout == "ambiguous":
        target, answer = "", "UNKNOWN"
    directive = "" if layout == "unrequested" else f"保留字段：{field}\n"
    query = (
        f"{directive}{domain}。从 start.txt 开始，每次仅用 read_file 读取一份文件，"
        "按文件末尾的 NEXT 顺序读到 LOOKUP。此前无需总结。"
        f"LOOKUP 指出源文件和要找的{noun} {key}，在该文件按{key}匹配"
        f"同一条记录的 {field}，它就在同一行或紧接的后两行内。"
        f"如果能看见唯一匹配的{noun}和对应的 {field} 就直接读取该字段给出的目标文件。"
        "带 [...] 的回执已保留全部指定字段，匹配依据完整时不得重复核查。"
        "若记录已移出、缺少匹配依据，可在 LOOKUP 后重读指定源文件一次。"
        "存在多条冲突的匹配时只回复 UNKNOWN。严禁猜测。"
        "最后只回复目标文件 RESULT 的数字。"
    )
    return Chain(
        case_id,
        split,
        layout,
        domain,
        query,
        field,
        owner,
        source,
        match,
        count,
        names,
        files,
        target,
        answer,
    )


def cases(*splits):
    return [generate(s, i) for s in splits for i in range(SIZES[s])]


def expected(final=False):
    a, b = ("holdout", "guards") if final else ("selection", "boundary")
    return {
        c.case_id: (
            a if c.split == a else "boundary",
            c.spec_hash,
            3 if c.split == "holdout" else 1,
        )
        for c in cases(a, b)
    }
