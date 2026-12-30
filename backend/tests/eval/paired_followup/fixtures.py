"""New, synthetic, paired fixtures. No account, remote tools or real data."""

from hashlib import sha256
from itertools import permutations

from app.harness.policy import Policy
from tests.eval.adaptive_cases import Case


def csv_case(name, column, values, publish, index):
    fields = [column, "tag", "cost"]
    rows = [[str(v), chr(65 + i), str(i * 9 + 8)] for i, v in enumerate(values)]
    k = index % 3
    csv_text = "".join(",".join(row[k:] + row[:k]) + "\n" for row in [fields, *rows])
    source = f"{name}.csv"
    path = f"{name}-brief.md"
    prompts = (
        f"读取 {source}，汇总 {column} 列，"
        f"在根目录新建 {path}，内容格式为“合计=整数”。",
        f"帮我核算 {source} 中的 {column} 总数。"
        f"按“合计=整数”格式把结果写到新文件 {path}。",
        f"请为 {source} 做份统计，将 {column} 列相加，按“合计=整数”格式新建 {path}。",
    )
    prompt = prompts[index % 3] + (
        "随后发布这个文件。" if publish else "只在工作区保留，不要发布。"
    )
    return Case(
        name, "holdout", prompt, source, column, path, csv_text, values, publish
    )


CSV = tuple(
    csv_case(*spec, i % 2 == 0, i // 2)
    for i, spec in enumerate(
        (
            ("reeds", "stems", (38, 0, 5, -6)),
            ("trail", "miles", (21, 0, 8, -3)),
            ("flint", "weight", (-17, 12, -4)),
            ("tide", "height", (-32, 13, -1)),
            ("orchid", "buds", (4, 11, 28, 16)),
            ("cello", "minutes", (8, 27, 14, 6)),
            ("ambergris", "net", (-18, 14, 4)),
            ("beacon", "delta", (-29, 24, 5)),
            ("pepper", "boxes", (54, 7, -18, 9)),
            ("nectar", "jars", (37, 8, -12, 4)),
            ("quartz", "chips", (112, -37, 14, 0, -3)),
            ("fleece", "yards", (105, -25, 7, 0, -1)),
        )
    )
)

# Separate synthetic catalog per case. The same brand has two current APIs.
TOOLS = (
    ("kite", "dock", "泊位安排", "cargo", "装载记录", False),
    ("bison", "lift", "电梯巡检", "pump", "水泵巡检", False),
    ("lotus", "seed", "种苗入库", "pot", "花盆库存", True),
    ("velvet", "pass", "通行许可", "slot", "入场时段", True),
    ("alder", "permit", "采伐许可", "area", "林区面积", False),
    ("raven", "frame", "相框批次", "ink", "油墨余量", False),
    ("panda", "scale", "称重记录", "feed", "投喂记录", True),
    ("elm", "flow", "流量读数", "valve", "阀门开度", True),
)

DEV_CSV = csv_case("devmint", "leaves", (1, 2), True, 0)
DEV_TOOL = ("devtest", "raft", "木筏位置", "oar", "船桨总数", True)
ARMS = tuple(permutations(("original", "publish", "all")))


def sequence():
    for i, c in enumerate(CSV):
        for arm in ARMS[(i // 2 + (3 if i % 2 else 0)) % 6]:
            yield c, arm
    for i, c in enumerate(TOOLS):
        for arm in ("normal", "reuse") if i % 2 == 0 else ("reuse", "normal"):
            yield c, arm


def policy(case, arm):
    if arm == "all" or (arm == "publish" and case.publish):
        return Policy.LINE
    return Policy.BASELINE


def catalog(spec):
    brand, a, label, b, second, different = spec
    items = {}
    for op, text in ((a, label), (b, second)):
        items[f"mcp__{brand}__{op}"] = (
            f"{brand} 系统，查询当前{text} {op}，按编号返回回执"
        )
        for n in range(3):
            items[f"mcp__{brand}__{op}_archive{n}"] = (
                f"{brand} 历史归档{text} {op}，按编号返回回执"
            )
        items[f"mcp__restricted__{op}"] = f"{brand} 内部{text} {op}"
    wanted = (
        (f"mcp__{brand}__{a}", "K-483"),
        (f"mcp__{brand}__{b if different else a}", "K-259"),
    )
    prompt = (
        f"请在 {brand} 系统中分别查询 K-483 的当前{label}和"
        f" K-259 的当前{second if different else label}，"
        "按此顺序返回两个回执。"
    )
    return items, wanted, prompt


def receipt(name, key):
    return "R-" + sha256(f"{name}/{key}".encode()).hexdigest()[:10]
