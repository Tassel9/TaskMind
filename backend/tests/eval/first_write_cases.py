"""New development tasks for diagnosing first writes, excluded from A/B scoring."""

from tests.eval.adaptive_cases import Case

NEW_CASES: tuple[Case, ...] = (
    Case(
        "followup-01",
        "dev",
        "请做一份票务日报，把 tickets.csv 的 bookings 列求和，"
        "按“合计=整数”格式写入新建的 ticketing.md 并发布。",
        "tickets.csv",
        "bookings",
        "ticketing.md",
        "show,bookings\nA,44\nB,-33\nC,0\nD,41\n",
        (44, -33, 0, 41),
        True,
    ),
    Case(
        "followup-02",
        "dev",
        "今天的会员简报要用 members.csv 里 subscribers 列的总和。"
        "请新建 membership.md，用“合计=整数”格式记录并发布。",
        "members.csv",
        "subscribers",
        "membership.md",
        "subscribers,branch\n-53,N\n0,S\n42,E\n-34,W\n",
        (-53, 0, 42, -34),
        True,
    ),
    Case(
        "followup-03",
        "dev",
        "新建并发布人事日报 staffing.md。请加总 hiring.csv 中的 headcount 列，"
        "日报格式为“合计=整数”。",
        "hiring.csv",
        "headcount",
        "staffing.md",
        "team,headcount\nR,0\nS,24\nT,-13\nU,26\n",
        (0, 24, -13, 26),
        True,
    ),
    Case(
        "followup-04",
        "dev",
        "帮我汇总 vouchers.csv 的 coupons 列，做成优惠券变动简报。"
        "格式用“合计=整数”，文件名为 promo.md，请新建后发布。",
        "vouchers.csv",
        "coupons",
        "promo.md",
        "shop,coupons\nA,38\nB,-45\nC,-35\nD,0\n",
        (38, -45, -35, 0),
        True,
    ),
    Case(
        "followup-05",
        "dev",
        "按“合计=整数”格式新建订单日报 checkout.md，"
        "数值取自 carts.csv 的 orders 列总和。做好后请发布日报。",
        "carts.csv",
        "orders",
        "checkout.md",
        "orders,channel\n0,A\n46,B\n-37,C\n55,D\n",
        (0, 46, -37, 55),
        True,
    ),
    Case(
        "followup-06",
        "dev",
        "今天需要一份单车调度简报，请新建 dispatch.md，"
        "把 rentals.csv 中 bikes 列相加，按“合计=整数”格式写好后发布。",
        "rentals.csv",
        "bikes",
        "dispatch.md",
        "station,bikes\nA,-48\nB,25\nC,0\nD,-36\n",
        (-48, 25, 0, -36),
        True,
    ),
    Case(
        "followup-07",
        "dev",
        "请计算 payroll.csv 的 wages 列总和，作为薪酬调整简报。"
        "新建 pay.md 并发布，简报采用“合计=整数”格式。",
        "payroll.csv",
        "wages",
        "pay.md",
        "wages,office\n65,E\n0,W\n49,N\n-56,S\n",
        (65, 0, 49, -56),
        True,
    ),
    Case(
        "followup-08",
        "dev",
        "部门预算日报的格式为“合计=整数”。请把 budget.csv 里的 remaining 列"
        "求和后存到新建的 funds.md，再发布这份日报。",
        "budget.csv",
        "remaining",
        "funds.md",
        "dept,remaining\nX,-61\nY,50\nZ,-57\nW,0\n",
        (-61, 50, -57, 0),
        True,
    ),
)
