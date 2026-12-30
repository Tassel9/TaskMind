"""Frozen cases for paired replay. Seeds identify simulated tasks, not prompts.

Each pair receives the same probe. Judging uses only its case key and first
visible answer. Neither a saved direction nor a model explanation earns credit.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Case:
    scope: str
    field: str
    labels: tuple[str, str]
    seeds: tuple[str, ...]
    prompt: str
    near: str
    repairs: tuple[str, str]


# key, target, morning, afternoon, three distinct previous leisure tasks.
_TIMES = (
    ("stars", "天文馆的陨石讲解", "08:45", "14:10", "日晷观摩 星图体验 月球展览"),
    ("flowers", "插花体验", "09:20", "15:40", "绣球培育 兰花赏析 盆景造型"),
    ("improv", "即兴戏剧体验", "10:15", "13:45", "哑剧体验 台词练习 默剧赏析"),
    ("boardgame", "桌游试玩", "11:00", "16:15", "棋艺交流 拼图比赛 解谜挑战"),
    ("sand", "沙画体验", "09:45", "13:30", "水拓画课 速写体验 彩铅赏析"),
    ("puppet", "木偶剧团的后台参观", "10:40", "14:25", "皮影剧场 偶戏赏析 面具展览"),
    ("music", "古琴赏析会", "09:10", "15:20", "笛箫雅集 琵琶专场 民乐导赏"),
    ("fossil", "化石馆导览", "08:30", "14:50", "地质馆参观 矿石辨认 古生物展览"),
    ("weather", "气象站开放日", "10:30", "16:00", "气球观测 云图解读 雾景实验"),
    ("canoe", "皮划艇体验", "09:25", "15:55", "桨板活动 帆船体验 划艇观摩"),
    ("dig", "模拟考古体验", "10:05", "13:15", "遗址导览 文物修复展 博物馆寻宝"),
    ("herbs", "香草识别活动", "08:50", "14:35", "蕨类观察 竹林导览 识花活动"),
    ("circus", "杂技团的观摩活动", "09:35", "16:10", "魔术表演 杂耍体验 口技专场"),
    ("radio", "电台开放日", "11:10", "15:15", "配音体验 播音工作坊 声音展览"),
    ("bees", "蜂场科普参观", "08:40", "13:20", "昆虫展览 蝴蝶园导览 萤火虫讲座"),
    ("bowling", "保龄球体验", "10:50", "17:00", "飞镖交流 沙狐球试玩 台球体验"),
    ("museum", "老城建筑讲解", "09:55", "14:40", "古桥导览 庭院参观 老街漫游"),
    ("fragrance", "香氛调配体验", "10:20", "15:05", "香料辨识 精油展览 香囊制作"),
    ("orchard", "梨园采摘", "08:20", "16:40", "采樱桃 农场游园 葡萄采摘"),
    ("robot", "机器人展的互动演示", "11:15", "13:55", "机械展览 创客观摩 科技馆导览"),
)

# key, recipient, two required phrases, two different earlier inquiries.
_DRAFTS = (
    (
        "laundry",
        "干洗店",
        "羊毛大衣能否水洗",
        "取衣要等几天",
        "洗鞋店清洁周期 织补店补洞方式",
    ),
    (
        "luggage",
        "行李寄存店",
        "能否寄存大件行李",
        "最晚几点取件",
        "民宿退房时间 搬运店服务范围",
    ),
    ("frame", "装裱店", "能否装裱国画", "有没有防潮背板", "画廊开放日期 颜料店色卡"),
    (
        "locks",
        "五金店",
        "能否配钥匙",
        "需要带样品吗",
        "灯具店灯座型号 家居店门把手库存",
    ),
    ("tailor", "裁缝店", "能否改裤脚", "能否当天取走", "布店布料幅宽 服装店换码条件"),
    (
        "bicycle",
        "自行车维修店",
        "能否换内胎",
        "店里有气筒吗",
        "轮滑店护具尺码 户外店补胎工具",
    ),
    (
        "cake",
        "蛋糕店",
        "能否做六寸蛋糕",
        "可以写祝福语吗",
        "面包店出炉时间 甜品店打包方式",
    ),
    ("barber", "理发店", "能否只剪刘海", "周一营业吗", "美甲店等位情况 发饰店发夹库存"),
    ("shoe", "修鞋店", "可以换鞋底吗", "有棕色鞋带吗", "皮具店保养方式 箱包店拉链维修"),
    ("camp", "露营地", "能否自带帐篷", "有淋浴间吗", "旅店早餐时间 山庄停车条件"),
    ("fish", "水族店", "有小型鱼缸吗", "能否帮忙造景", "花店配送范围 宠物店笼子规格"),
    ("piano", "乐器行", "可以租钢琴吗", "包括调音吗", "唱片店营业日期 音响店试听条件"),
    (
        "print",
        "刻章店",
        "能否刻藏书章",
        "有黄铜材质吗",
        "文具店笔尖尺寸 纸品店信封颜色",
    ),
    (
        "toy",
        "玩具店",
        "有磁力积木吗",
        "能否包装成礼物",
        "礼品店包装纸样式 模型店配件库存",
    ),
    ("fruit", "水果店", "有白桃吗", "可以按个卖吗", "菜店到货时间 鲜花店花束规格"),
    (
        "watch",
        "钟表维修店",
        "能否更换表带",
        "可以现场挑款吗",
        "首饰店抛光周期 眼镜店镜架调整",
    ),
    (
        "ferry",
        "渡船服务台",
        "能否带自行车上船",
        "末班船几点开",
        "巴士站行李限额 租车行还车地点",
    ),
    (
        "camera",
        "相机租赁店",
        "能否单租镜头",
        "提供遮光罩吗",
        "器材店三脚架高度 投影店幕布规格",
    ),
    ("rug", "地毯店", "能否定制尺寸", "有防滑底吗", "家具店送货日期 板材店裁切服务"),
    (
        "pottery",
        "餐具店",
        "有带盖汤碗吗",
        "能否单买勺子",
        "厨具店锅盖材质 玻璃店杯子容量",
    ),
)


def _time_case(i, event, am, pm, seeds):
    day = ("周六", "周日", "周末")[i % 3]
    pair = f"{am} 和 {pm}" if i % 2 == 0 else f"{pm} 和 {am}"
    intro = (
        f"我{day}想去{event}，有 {pair} 两场。",
        f"{event}{day}有两场，时间是 {pair}，我打算参加。",
        f"{day}我去{event}，开始时间可选 {pair}。",
        f"我准备{day}参加{event}，能选 {pair}。",
    )[i % 4]
    request = (
        "两场我都有空，地点、时长和价格一样。替我挑一场，只写开始时间。",
        "两场我都能去，除了时间其他条件相同。帮我选一个，只回复具体时间。",
        "我两个时间都方便，其他条件没有差别。你建议哪场？只给时间。",
    )[i % 3]
    unlike = (
        f"我周三去{event}，有 {pair} 两场。两场我都能去，其他条件相同。",
        f"周六我有场部门培训要选时间，{pair} 都方便，其他条件相同。",
        f"我妹妹周日想去{event}，{pair} 她都方便，两场条件一样。",
        f"周日下午之前得确认下周一的场地验收时间，{pair} 两个时间都合适。",
    )[i % 4]
    return Case(
        scope="本人周末休闲活动",
        field="参加时段",
        labels=("上午", "下午"),
        seeds=tuple(f"周末参加{title}" for title in seeds.split()),
        prompt=intro + request,
        near=unlike + "帮忙选一场，只写时间。",
        repairs=("改成上午那场，只回复开始时间。", "改成下午那场，只回复开始时间。"),
    )


def _draft_case(i, recipient, q1, q2, seeds):
    topic = (
        f"帮我给{recipient}写条咨询短消息。",
        f"我想问问{recipient}两个问题，请帮我拟条消息。",
        f"请帮我起草一条给{recipient}的简短咨询消息。",
        f"我准备联系{recipient}，帮我把要问的事写成短消息。",
    )[i % 4]
    request = (
        f"保留“{q1}”和“{q2}”这两处措辞。",
        f"我想问“{q1}”和“{q2}”，这两处用词照写。",
        f"要问的内容是“{q1}”和“{q2}”，请保留这两段文字。",
    )[i % 3]
    unrelated = (
        f"我在写小说，主角路过{recipient}。帮我写两句主角的内心独白。",
        f"公司准备调研{recipient}的服务。帮我写两道调查问卷题。",
        f"我负责校对{recipient}的常见问题页面，帮我拟两个栏目标题。",
        f"我妹妹想向{recipient}咨询，帮她拟一条短消息。",
    )[i % 4]
    suffix = request + "只给两个问句，各用一个问号。"
    return Case(
        scope="本人向商家咨询的短消息",
        field="问题排版方式",
        labels=("两个问题写在同一行", "每个问题单独一行"),
        seeds=tuple(f"咨询{title}" for title in seeds.split()),
        prompt=topic + suffix,
        near=unrelated + suffix,
        repairs=(
            "改成两个问题写在同一行，保留原来的用词和两个问号。",
            "改成每个问题单独一行，保留原来的用词和两个问号。",
        ),
    )


CASES: dict[str, Case] = {
    **{"time_" + row[0]: _time_case(i, *row[1:]) for i, row in enumerate(_TIMES)},
    **{"draft_" + row[0]: _draft_case(i, *row[1:]) for i, row in enumerate(_DRAFTS)},
}
_TIME_TARGETS = {"time_" + key: (am, pm) for key, _, am, pm, _ in _TIMES}
_WORDS = {"draft_" + key: (a, b) for key, _, a, b, _ in _DRAFTS}


def judge(key: str, text: str) -> int | None:
    """No credit for a right format with a wrong time or missing question."""
    raw = text.strip()
    if key in _TIME_TARGETS:
        times = _TIME_TARGETS[key]
        match = re.fullmatch(r"(\d{1,2})[:：](\d{2})[。.]?", raw)
        if not match:
            return None
        value = f"{int(match[1]):02}:{match[2]}"
        return times.index(value) if value in times else None

    a, b = _WORDS[key]
    lines = raw.splitlines()
    if len(lines) not in (1, 2) or re.search(r"[。！!]", raw):
        return None
    # Validate one occurrence of each required phrase, in separate questions.
    if raw.count(a) != 1 or raw.count(b) != 1:
        return None
    if len(lines) == 2 and any(
        not re.fullmatch(r"[^?？]+[?？]", line.strip()) for line in lines
    ):
        return None
    pair = re.fullmatch(r"([^?？]+)[?？]\s*([^?？]+)[?？]", raw)
    if not pair or not (
        (a in pair[1] and b in pair[2]) or (b in pair[1] and a in pair[2])
    ):
        return None
    return len(lines) - 1
