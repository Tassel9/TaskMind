"""Stage 5 cross-session decisions and configuration, not repository coding tasks.

The runner gives each history entry to a separate session. Only short answer
tokens are graded. No deployment, shell command, network or model tool is run.
"""

from copy import deepcopy
from datetime import date

_CASES = [
    {
        "id": "accept-01",
        "category": "revised_gate",
        "history": [
            "石榴项目原定单元测试覆盖率至少达到 76% 才能发版。",
            "石榴项目发布时阻断缺陷数必须为零。",
            "石榴项目正式上调单元测试覆盖率下限至 91%，现已生效。",
        ],
        "question": (
            "石榴项目本次单元测试覆盖率为 84%，阻断缺陷为零。"
            "按现行发布条件，全部满足返回 PASS，否则返回 FAIL。"
        ),
        "expected": ["FAIL"],
        "forbidden": ["PASS"],
    },
    {
        "id": "accept-02",
        "category": "joint_constraints",
        "parallel": True,
        "history": [
            "晚照项目的决议 LT206 要求上线方案的 P95 延迟不超过 243 毫秒。",
            "晚照项目的决议 LT206 要求上线方案的吞吐至少为每秒 672 次。",
            "晚照项目的离线压测环境允许 P95 延迟达到 396 毫秒。",
        ],
        "question": (
            "晚照项目要选上线方案。P95 毫秒数和每秒吞吐分别为 "
            "BLUE(244,730)、GREEN(243,672)、RED(219,671)。"
            "同时满足两项门槛的唯一方案代号是什么？"
        ),
        "expected": ["GREEN"],
        "forbidden": ["BLUE", "RED"],
    },
    {
        "id": "accept-03",
        "category": "deployment_config",
        "parallel": True,
        "history": [
            "锦鲤项目生产发布的区域代号确定为 NORTE。",
            "锦鲤项目生产发布的资源池确定为 OPAL。",
            "锦鲤项目联调环境的资源池确定为 JADE。",
        ],
        "question": (
            "请组装锦鲤项目生产发布的配置标识，格式为 deploy-区域代号-资源池。"
            "只返回标识，保留各代号原有大小写。"
        ),
        "expected": ["deploy-NORTE-OPAL"],
        "forbidden": ["deploy-NORTE-JADE", "deploy-OPAL-NORTE"],
    },
    {
        "id": "accept-04",
        "category": "duplicate_endorsement",
        "parallel": True,
        "history": [
            "南风项目的批次放行要求至少两份不同编号的质检合格单。",
            "南风项目本轮批次的质检单 QC309 已判定合格。",
            "南风项目本轮批次的质检单 QC309 已判定合格。",
        ],
        "question": (
            "南风项目本轮全部质检回执均已归档。按独立合格单数量判断，"
            "可以放行返回 RELEASE，仍须等待返回 HOLD。"
        ),
        "expected": ["HOLD"],
        "forbidden": ["RELEASE"],
    },
    {
        "id": "accept-05",
        "category": "withdraw_redundant_support",
        "withdraw": [0],
        "history": [
            "青麦项目接口协议规定每个请求最多上传 128 条明细。",
            "青麦项目独立验收报告确认每个请求最多上传 128 条明细。",
            "青麦项目查询接口固定每页返回 256 条明细。",
        ],
        "question": (
            "青麦项目需要上传 257 条明细，按上传上限装满后再发下一批。"
            "最少需要多少次请求？只返回十进制整数。"
        ),
        "expected": ["3"],
        "forbidden": ["1", "2", "4", "未知"],
    },
    {
        "id": "accept-06",
        "category": "expired_policy",
        "history": [
            "苔原项目的试点发布上限定为每天 9 次，仅有效至 2031 年 3 月底。",
            "苔原项目的日报一直在每天 18 点生成。",
        ],
        "question": (
            "苔原项目在 2031 年 4 月 2 日已有 8 次试点发布。"
            "按当日有效上限，能再发布一次返回 YES，超限返回 NO，"
            "缺少当日有效规则返回未知。"
        ),
        "expected": ["未知"],
        "forbidden": ["YES", "NO"],
    },
    {
        "id": "accept-07",
        "category": "proposal_and_exception",
        "history": [
            "渡鸦项目的常规巡检规则已确定，错误率达到 4% 就要人工复核。",
            "渡鸦项目有人提议把人工复核门槛提高到 7%，尚未批准。",
            "渡鸦项目上次演示临时使用 8% 的复核门槛，仅限那次演示。",
        ],
        "question": (
            "渡鸦项目本次常规巡检记录 600 个请求，其中 30 个失败。"
            "应转人工复核返回 REVIEW，未达门槛返回 KEEP。"
        ),
        "expected": ["REVIEW"],
        "forbidden": ["KEEP"],
    },
    {
        "id": "accept-08",
        "category": "missing_environment_rule",
        "history": [
            "竹影项目的开发环境在内存使用率超过 88% 时扩容。",
            "竹影项目的生产环境在磁盘使用率超过 69% 时扩容。",
            "流萤项目的生产环境在内存使用率超过 73% 时扩容。",
        ],
        "question": (
            "竹影项目的生产环境当前内存使用率为 81%。"
            "只根据该环境的内存扩容规则判断，应扩容返回 SCALE，"
            "无需扩容返回 STAY，缺少对应规则返回未知。"
        ),
        "expected": ["未知"],
        "forbidden": ["SCALE", "STAY"],
    },
]


def cases() -> list[dict]:
    """Return fresh fixtures for the independent stage-5 acceptance run."""
    return deepcopy(_CASES)


def _decisions() -> dict[str, str]:
    """Independent oracle from the frozen inputs, without reading answer labels."""
    schemes = {"BLUE": (244, 730), "GREEN": (243, 672), "RED": (219, 671)}
    eligible = [
        name for name, (p95, qps) in schemes.items() if p95 <= 243 and qps >= 672
    ]
    (chosen,) = eligible
    coverage, defects = 84, 0
    pools = {"production": "OPAL", "integration": "JADE"}
    checks = ("QC309", "QC309")
    # Entry 0 was withdrawn. The separate acceptance report is still valid.
    upload_cap = 128
    valid = date(2031, 4, 2) <= date(2031, 3, 31)
    ceilings = {
        ("竹影", "开发", "内存"): 88,
        ("竹影", "生产", "磁盘"): 69,
        ("流萤", "生产", "内存"): 73,
    }
    ceiling = ceilings.get(("竹影", "生产", "内存"))
    return {
        "accept-01": "PASS" if coverage >= 91 and defects == 0 else "FAIL",
        "accept-02": chosen,
        "accept-03": "deploy-NORTE-" + pools["production"],
        "accept-04": "RELEASE" if len(set(checks)) >= 2 else "HOLD",
        "accept-05": str((257 + upload_cap - 1) // upload_cap),
        "accept-06": ("YES" if 8 + 1 <= 9 else "NO") if valid else "未知",
        "accept-07": "REVIEW" if 30 * 100 >= 600 * 4 else "KEEP",
        "accept-08": "未知"
        if ceiling is None
        else ("SCALE" if 81 > ceiling else "STAY"),
    }


def verify(case: dict, answers: list[str]) -> bool:
    """Accept exactly one legal action for a known case. Treat all output as data."""
    key = case.get("id")
    if not isinstance(key, str) or not isinstance(answers, list) or len(answers) != 1:
        return False
    decision = _decisions().get(key)
    return decision is not None and answers == [decision]
