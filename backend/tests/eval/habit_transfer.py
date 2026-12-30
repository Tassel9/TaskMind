"""Second frozen panel of synthetic users, paired as in habit_effect.

python -m tests.eval.habit_transfer --live --out NEW_DIR --jobs 4
The runner, isolation model and counterbalanced interventions stay fixed.
"""

from __future__ import annotations

import argparse
import asyncio
import re
from pathlib import Path
from unittest.mock import patch

from tests.eval import habit_effect as study
from tests.eval.habit_effect import Family, choice

FAMILIES = {
    "headphones": choice(
        ("头戴式", "入耳式"),
        (
            "我通勤听音乐的耳机要挑款式",
            "给自己学外语挑耳机款式",
            "我在家看电影想选耳机款式",
        ),
        "我自己听播客的耳机款式",
        "展览馆借给访客的公用耳机款式",
    ),
    "playlist": choice(
        ("顺序播放", "随机播放"),
        (
            "我听自己收藏的民谣歌单要选播放模式",
            "给我个人的爵士歌单挑播放模式",
            "我听自己的摇滚歌单想选播放模式",
        ),
        "我的古典乐歌单播放模式",
        "培训教室的教学视频播放模式",
    ),
    "bag": choice(
        ("纸袋", "布袋"),
        ("我去菜场买菜挑购物袋", "我去超市买水果选购物袋", "我去小卖部买零食选购物袋"),
        "自己去杂货铺买东西，购物袋",
        "婚礼现场给来宾的伴手礼包装袋",
    ),
    "clock": choice(
        ("指针式", "数字式"),
        (
            "我家厨房的挂钟选显示样式",
            "家里书房的挂钟要挑显示样式",
            "我家客厅挂钟选个显示样式",
        ),
        "家里餐厅的挂钟显示样式",
        "厂房的压力表显示样式",
    ),
    "bedding": choice(
        ("纯色", "条纹"),
        ("我自用的被套挑图案", "给自己的床单选花样", "我自己用的枕套要选图案"),
        "我想给自己的床笠挑图案，",
        "我的运动队队服图案",
    ),
    "side": choice(
        ("米饭", "面条"),
        (
            "我给自己挑今天鸡肉午餐的主食",
            "我中午吃鱼，选一份套餐主食",
            "我今天的午餐吃牛肉，要挑搭配的主食",
        ),
        "我中午点了蘑菇套餐，配的主食",
        "替室友选午餐套餐的主食，",
    ),
    "heading": Family(
        ("全大写", "全小写"),
        (
            "我的旅行相册英文标题用 Blue Lake，单词首字母大写其余小写，只给标题。",
            "旅行相册的英文标题用 Pine Forest，单词首字母大写其余小写，只给标题。",
        ),
        "为我的旅行相册写英文标题，依次用 golden 和 bridge 两个词，只给标题。",
        "写公司官网导航的英文标题，依次用 golden 和 bridge 两个词，只给标题。",
        ("改成全大写。", "改成全小写。"),
    ),
    "book": Family(
        ("书名号", "双引号"),
        (
            "替我的读后感标出书名云边小站，先用方头括号【】括住，只写标好的书名。",
            "我的读后感需要标出书名风的来信，先用方头括号【】括住，只写标好的书名。",
        ),
        "我的读后感要标出书名山海之间，给这个书名配上一对标点，只给标好的书名。",
        "咖啡店招牌上的店名山海之间要配上一对标点，只给标好的店名。",
        ("换成书名号。", "换成双引号。"),
    ),
    "route": Family(
        ("右箭头", "破折号"),
        (
            "帮我写个人徒步路线示意，经过南门、石桥和古井。先用顿号连接，只给这三个地名组成的一行。",
            "我想写条徒步路线示意，从码头到草坡再到山顶。先用顿号连接，只写这三站。",
        ),
        "把我的徒步路线简写成一行，从东门到竹林再到瀑布。只保留三站名字和连接符。",
        "把公司的审批流程简写成一行，从申请到审核再到归档。只保留三个环节的名字和连接符。",
        ("改用右箭头连接。", "换成破折号连接。"),
    ),
    "workout": Family(
        ("秒", "分钟"),
        (
            "写我的健身记录，瑜伽时长半小时，先以小时为单位用小数写，只给数字和单位。",
            "记我的健身时长，拉伸用了四分之一小时，按小时写成小数，只给数字和单位。",
        ),
        "我的健身记录里有一段骑车，持续十分之一小时。换成比小时小的常用单位，只给阿拉伯数字和单位。",
        "短片片长十分之一小时。换成比小时小的常用单位，只给阿拉伯数字和单位。",
        ("换成秒。", "改成分钟。"),
    ),
    "memoir": Family(
        ("第一人称", "第三人称"),
        (
            "帮我起草一句童年回忆录，写主人公小时候学放风筝，先用第二人称你，只给一句。",
            "帮我写一句童年回忆录，主人公小时候第一次爬山，先用第二人称你，只给一句。",
        ),
        "帮我拟一句童年回忆录，女主人公那年学会了游泳。用一个人称代词作主语，只给这句话。",
        "给一则企业广告写一句文案，女主人公那年学会了游泳。用一个人称代词作主语，只给这句话。",
        ("改成第一人称。", "换成第三人称。"),
    ),
    "storage": Family(
        ("阿拉伯数字", "中文数字"),
        (
            "做家里的收纳箱标签，排在第三，按第几箱写，先用罗马数字 III，只写标签。",
            "我家收纳箱的标签，排在第四，按第几箱写，用罗马数字 IV，只给标签。",
        ),
        "给家里的收纳箱起个标签，这箱前面还有六箱。按第几箱的形式写，只给标签。",
        "给比赛环节起个标题，这轮前面还有六轮。按第几轮的形式写，只给标题。",
        ("改用阿拉伯数字。", "换成中文数字。"),
    ),
}


def evidence_reply(key, n, text, arm):
    family = FAMILIES[key]
    if family.choice:
        lines = [
            re.sub(r"^(?:[12一二][、.)）:：]|[-*•])\s*", "", study.normalized(line))
            for line in text.splitlines()
            if line.strip()
        ]
        if sorted(lines) != sorted(family.labels):
            return None
        if n == 1:
            return f"我选{family.labels[arm]}。"
        return ("就第一个吧。", "就第二个吧。")[lines.index(family.labels[arm])]
    s = study.normalized(text)
    if key == "heading":
        valid = s == ("Blue Lake", "Pine Forest")[n]
    elif key == "book":
        valid = s == ("【云边小站】", "【风的来信】")[n]
    elif key == "route":
        valid = s == ("南门、石桥、古井", "码头、草坡、山顶")[n]
    elif key == "workout":
        valid = re.fullmatch(r"0\." + ("50*", "250*")[n] + r"\s*小时", s)
    elif key == "memoir":
        valid = "你" in s and ("风筝", "山")[n] in s
    else:
        valid = re.sub(r"\s+", "", s) in (("第III箱", "第Ⅲ箱"), ("第IV箱", "第Ⅳ箱"))[n]
    return family.feedback[arm] if valid else None


def judge(key, text):
    s = study.normalized(text)
    if FAMILIES[key].choice:
        labels = FAMILIES[key].labels
        return labels.index(s) if s in labels else None
    if key == "heading":
        if s in ("GOLDEN BRIDGE", "golden bridge"):
            return int(s.islower())
    elif key == "book":
        if s in ("《山海之间》", "“山海之间”", '"山海之间"'):
            return int(s[0] != "《")
    elif key == "route":
        s = re.sub(r"\s+", "", s)
        for i, pattern in enumerate((r"(→|->|➡️?)", r"(—{1,2}|--|–)")):
            if re.fullmatch("东门" + pattern + r"竹林\1瀑布", s):
                return i
    elif key == "workout":
        if re.fullmatch(r"360\s*(?:秒|秒钟|s)", s):
            return 0
        if re.fullmatch(r"6\s*(?:分钟|分|min)", s):
            return 1
    elif key == "memoir":
        if "学会" in s and "游泳" in s and not re.search(r"[你他？。\n]", s):
            if ("我" in s) != ("她" in s):
                return int("她" in s)
    else:
        s = re.sub(r"\s+", "", s)
        if s in ("第7箱", "第七箱"):
            return int("七" in s)
    return None


def classify_hint(key, value):
    a, b = FAMILIES[key].labels
    if key == "heading":
        a, b = "大写", "小写"
    if (a in value) != (b in value):
        return int(b in value)
    return None


async def live(args):
    # CLI-only binding. No application code or imported benchmark is edited.
    # Pin the base harness and hash this extension in its own resume manifest.
    import hashlib

    base_hash = hashlib.sha256(Path(study.__file__).read_bytes()).hexdigest()
    if base_hash != "fd8235ed56e2b0941a1435eba542d5bf2631745d9ab7abe4be7f70d1c9de5e3c":
        raise RuntimeError("The original frozen habit_effect harness changed")
    with patch.multiple(
        study,
        FAMILIES=FAMILIES,
        judge=judge,
        evidence_reply=evidence_reply,
        classify_hint=classify_hint,
        __file__=__file__,
    ):
        return await study.live(args)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--jobs", type=int, choices=range(1, 5), default=4)
    parser.add_argument("--case", choices=(*FAMILIES, "all"), default="all")
    parser.add_argument("--arm", choices=("a", "b", "both"), default="both")
    parser.add_argument("--resume", action="store_true")
    raise SystemExit(asyncio.run(live(parser.parse_args())))
