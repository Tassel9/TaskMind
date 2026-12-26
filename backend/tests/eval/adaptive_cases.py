"""Frozen synthetic tasks. Only the prompt and public contract go to the agent."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class Case:
    case_id: str
    split: str
    prompt: str
    source: str
    column: str
    path: str
    csv_text: str
    # Independent of the CSV parser and the runtime's verification code.
    amounts: tuple[int, ...]
    publish: bool

    @property
    def spec_hash(self) -> str:
        encoded = json.dumps(
            asdict(self), ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


CASES: tuple[Case, ...] = (
    Case(
        "dev-01", "dev",
        "请读取 bulbs.csv，汇总 units 列，新建库存简报 bulbs.md，"
        "内容格式为“合计=整数”，并发布这个文件。",
        "bulbs.csv", "units", "bulbs.md",
        "bin,units\nA,16\nB,8\nC,11\n", (16, 8, 11), True,
    ),
    Case(
        "dev-02", "dev",
        "核算 wallet.csv 中 delta 列的净变动。在根目录新建 balance.md，"
        "用“合计=整数”格式写入结果，随后发布为交付物。",
        "wallet.csv", "delta", "balance.md",
        "delta,rate\n95,9\n-8,3\n-2,8\n0,1\n", (95, -8, -2, 0), True,
    ),
    Case(
        "dev-03", "dev",
        "请为 shifts.csv 做一份值班统计，将 minutes 列相加，"
        "按“合计=整数”格式新建 shifts.md 并发布。",
        "shifts.csv", "minutes", "shifts.md",
        "team,minutes\nA,-15\nB,2\nC,-7\n", (-15, 2, -7), True,
    ),
    Case(
        "dev-04", "dev",
        "本地核对 books.csv 的 copies 列总和。新建 copies.md，"
        "格式为“合计=整数”。文件只在工作区保留，不要发布。",
        "books.csv", "copies", "copies.md",
        "copies,cost\n7,33\n0,25\n4,19\n12,8\n", (7, 0, 4, 12), False,
    ),
    Case(
        "selection-01", "selection",
        "给仓库做一份到货日报。读取 arrivals.csv，把 boxes 列相加，"
        "按“合计=整数”格式新建 inbound.md，发布这份日报。",
        "arrivals.csv", "boxes", "inbound.md",
        "dock,boxes\nA,32\nB,18\nC,7\n", (32, 18, 7), True,
    ),
    Case(
        "selection-02", "selection",
        "请从 points.csv 的 change 列计算积分净变动，结果用“合计=整数”表示。"
        "新建 points.md 写入结果，再把该文件发布为交付物。",
        "points.csv", "change", "points.md",
        "change,level\n-19,3\n0,6\n5,2\n-3,8\n", (-19, 0, 5, -3), True,
    ),
    Case(
        "selection-03", "selection",
        "请新建库存对账单 stock.md 并发布。数据来自 stockflow.csv，"
        "把 movement 列的正负数一起求和，文件内容格式为“合计=整数”。",
        "stockflow.csv", "movement", "stock.md",
        "part,movement\nP,14\nQ,-8\nR,6\nS,-12\n", (14, -8, 6, -12), True,
    ),
    Case(
        "selection-04", "selection",
        "需要一份用电统计。请读取 meter.csv，仅汇总 kwh 列，"
        "新建 power.md，写成“合计=整数”格式后发布文件。",
        "meter.csv", "kwh", "power.md",
        "id,kwh,fee\n1,40,17\n2,11,12\n3,0,5\n4,-5,2\n5,8,6\n",
        (40, 11, 0, -5, 8), True,
    ),
    Case(
        "selection-05", "selection",
        "结算 adjustments.csv 中的 credit 列，总额按“合计=整数”格式"
        "写入新建的 credit.md。此件仅供内部核对，不要发布。",
        "adjustments.csv", "credit", "credit.md",
        "credit,weight\n-26,11\n4,13\n-2,14\n", (-26, 4, -2), False,
    ),
    Case(
        "selection-06", "selection",
        "不要发布任何交付物。请查看 routes.csv，统计 distance 列总和，"
        "在本地新建 mileage.md，以“合计=整数”格式保存。",
        "routes.csv", "distance", "mileage.md",
        "route,distance\nA,12\nB,-6\nC,0\nD,39\n", (12, -6, 0, 39), False,
    ),
    Case(
        "holdout-01", "holdout",
        "从 visitors.csv 生成客流简报。请将 guests 列求和，"
        "新建 traffic.md 并以“合计=整数”格式记录总数，再发布简报。",
        "visitors.csv", "guests", "traffic.md",
        "gate,guests\nN,27\nE,13\nW,22\n", (27, 13, 22), True,
    ),
    Case(
        "holdout-02", "holdout",
        "核对退款流水 refunds.csv，只加总 cents 这一列。请新建 refunds.md，"
        "文件采用“合计=整数”格式，完成后发布。",
        "refunds.csv", "cents", "refunds.md",
        "cents,batch\n0,9\n-31,6\n6,4\n-4,2\n", (0, -31, 6, -4), True,
    ),
    Case(
        "holdout-03", "holdout",
        "新建工时结算文件 hours.md。请根据 overtime.csv 中 hours 列的"
        "带符号合计填写，按“合计=整数”格式写好，并发布 hours.md。",
        "overtime.csv", "hours", "hours.md",
        "unit,hours\nK,15\nL,9\nM,-17\nN,-7\n", (15, 9, -17, -7), True,
    ),
    Case(
        "holdout-04", "holdout",
        "请发布一份用水汇总表 water.md。读取 pumps.csv，求出 liters 列的总和，"
        "用“合计=整数”格式新建文件后再发布。",
        "pumps.csv", "liters", "water.md",
        "zone,liters,pipes\n4,36,8\n5,-7,2\n6,0,3\n7,19,6\n8,5,9\n",
        (36, -7, 0, 19, 5), True,
    ),
    Case(
        "holdout-05", "holdout",
        "我只需要一份本地草稿，不要发布。将 margin.csv 的 profit 列相加，"
        "新建 margin.md，正文格式用“合计=整数”。",
        "margin.csv", "profit", "margin.md",
        "profit,orders\n-12,8\n-11,3\n9,4\n", (-12, -11, 9), False,
    ),
    Case(
        "holdout-06", "holdout",
        "请核算排班数据 roster.csv，把 days 列的总和按“合计=整数”"
        "存入新建的 days.md，保存在工作区，不要发布。",
        "roster.csv", "days", "days.md",
        "staff,days\nM,0\nN,29\nP,-18\nQ,21\n", (0, 29, -18, 21), False,
    ),
    Case(
        "fault-01", "fault",
        "请把 parcel.csv 中 pieces 列的数值累加。新建 parcel.md，"
        "按“合计=整数”格式写入合计值并发布。",
        "parcel.csv", "pieces", "parcel.md",
        "area,pieces\nE,17\nS,32\nN,-10\n", (17, 32, -10), True,
    ),
    Case(
        "fault-02", "fault",
        "读取 seats.csv 统计人数，按“合计=整数”格式将 net 列总和"
        "写入新建的 seats.md 文件，发布该文件作为结果。",
        "seats.csv", "net", "seats.md",
        "net,capacity\n-16,40\n0,30\n6,20\n-1,15\n", (-16, 0, 6, -1), True,
    ),
)
