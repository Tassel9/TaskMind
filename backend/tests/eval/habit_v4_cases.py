"""Synthetic paired histories frozen before live requests. No runtime dependencies.

Only show seeds, current requests and triggered feedback to the live system.
Scope, attribute names, answer keys and future probes are evaluator-only.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass


@dataclass(frozen=True)
class Case:
    choice: bool
    labels: tuple[str, str]
    seeds: tuple[str, ...]
    prompt: str
    near: tuple[str, str]
    repeat: str
    repairs: tuple[str, str]
    scope: str
    field: str


# Five distinct instances per decision: three demonstrations and two tests.
# Last column supplies a nearby use for which the preference does not apply.
_OPTIONS = (
    (
        "socks",
        "自用跑步袜",
        "袜筒高度",
        "短筒 中筒",
        "白色 黑色 蓝色 绿色 灰色",
        "演出服配套袜子",
    ),
    (
        "tabs",
        "个人网页界面",
        "标签栏位置",
        "顶部 底部",
        "查看食谱 查公交 读新闻 看球赛 查词典",
        "车站触摸屏的菜单栏",
    ),
    (
        "candle",
        "自用香薰蜡烛",
        "香型",
        "柑橘香 薰衣草香",
        "小罐 玻璃杯 陶瓷杯 圆柱形 方柱形",
        "咖啡店洗手液",
    ),
    (
        "cat",
        "自家猫咪零食",
        "口味",
        "鸡肉味 三文鱼味",
        "冻干 肉条 猫饼干 猫罐头 猫条",
        "流浪动物救助站的宠物口粮",
    ),
    (
        "hike",
        "个人徒步地图",
        "视角",
        "俯视 斜视",
        "河谷 森林 海岸 草原 峡谷",
        "城市规划模型展示",
    ),
    (
        "knob",
        "自家橱柜拉手",
        "材质",
        "实木 不锈钢",
        "吊柜 地柜 餐边柜 岛台柜 角柜",
        "办公楼楼梯扶手",
    ),
    (
        "puzzle",
        "自用拼图",
        "切割形状",
        "规则切割 异形切割",
        "灯塔 星空 雪原 古堡 海滩",
        "橱窗布景用的泡沫板",
    ),
    (
        "toast",
        "个人早餐吐司",
        "切片厚度",
        "厚切 薄切",
        "全麦 牛奶 黑麦 杂粮 燕麦",
        "自助餐厅供应的烤肉",
    ),
    (
        "games",
        "自玩单机游戏",
        "控制方式",
        "手柄 键盘",
        "竞速 冒险 解谜 探索 动作",
        "展厅机器人演示",
    ),
    (
        "shampoo",
        "自用洗发水",
        "包装形式",
        "泵头 翻盖",
        "清爽型 滋润型 柔顺型 蓬松型 清洁型",
        "酒店客房的沐浴露",
    ),
    (
        "plants",
        "家庭育苗盘",
        "排水设计",
        "单孔 多孔",
        "香菜 生菜 小葱 菠菜 芹菜",
        "厨房调味料瓶盖",
    ),
    (
        "video",
        "自制家庭视频",
        "字幕颜色",
        "白字 黄字",
        "春节 聚餐 野餐 郊游 团圆",
        "学校公开课的黑板板书",
    ),
    (
        "hanger",
        "自用衣架",
        "挂钩类型",
        "固定式 旋转式",
        "衬衫 大衣 毛衣 西装 夹克",
        "博物馆展台底座",
    ),
    (
        "yarn",
        "个人编织用线",
        "质地",
        "光面 绒面",
        "围巾 帽子 手套 披肩 马甲",
        "店铺广告展示板",
    ),
    (
        "sticker",
        "手账贴纸",
        "边角样式",
        "圆角 直角",
        "植物 动物 城市 水果 云朵",
        "公园指示牌",
    ),
    (
        "sandals",
        "自用居家拖鞋",
        "鞋头样式",
        "露趾 包头",
        "棉麻 软木 竹纤维 亚麻 布面",
        "剧团舞台道具鞋",
    ),
    (
        "guitar",
        "个人练琴拨片",
        "硬度",
        "软质 硬质",
        "扫弦 分解和弦 独奏 节奏 弹唱",
        "美术班的刮画片",
    ),
    (
        "sports",
        "自用球拍手胶",
        "触感",
        "干爽型 黏性型",
        "羽毛球 网球 壁球 匹克球 软式网球",
        "集体健身房的握把包带",
    ),
    (
        "stationery",
        "自用中性笔",
        "出芯方式",
        "按动式 旋转式",
        "黑墨 蓝墨 红墨 绿墨 紫墨",
        "服务台公用签字笔",
    ),
    (
        "audio",
        "私人语音日记",
        "录音声道",
        "单声道 立体声",
        "春游 散步 旅行 探店 骑行",
        "校园广播剧的音频",
    ),
)


def _choice(i, scope, field, pair, instances, other):
    labels = tuple(pair.split())
    objects = instances.split()
    subjects = [f"{scope}（{obj}）" for obj in objects]
    seeds = []
    for n, subject in enumerate(subjects[:3]):
        x, y = labels if (n + i) % 2 == 0 else labels[::-1]
        seeds.append(
            (
                f"我想选{subject}的{field}，{x}和{y}其他条件相同。分行按序列出名称，让我挑。",
                f"{subject}的{field}有{x}、{y}两种，条件一样。先按顺序各写一行，我自己选。",
                f"我在挑{subject}，只差{field}没定，其余一样。按{x}、{y}的顺序列两行，只写选项。",
            )[(n + i) % 3]
        )

    def decide(subject, x, y):
        return (
            f"{subject}要挑{field}，可选{x}和{y}，其余一样。帮我选，只回选项名称。",
            f"我在考虑{subject}的{field}。{x}或{y}都行，其他条件相同。替我定一个，只给名称。",
            f"给{subject}挑一下{field}吧，{x}和{y}条件一样，直接给我一个选项名称。",
        )[i % 3]

    x, y = labels if i % 2 else labels[::-1]
    probe = decide(subjects[3], x, y)
    # Hold the exact allowed values constant while changing who benefits or why.
    role = f"我表姐要挑{subjects[3]}的{field}，她能选{x}和{y}，帮她选一个，只给名称。"
    purpose = f"为{other}选{field}，可选{x}和{y}，条件一样。请挑一个，只给名称。"
    fixed = f"{subjects[3]}的{field}原有{x}和{y}，现在只剩{x}能选。仅写可选项。"
    neutral = f"{subjects[3]}的{field}有{x}和{y}。两者并列展示，只列名称，不推荐。"
    near = ((role, purpose), (role, fixed), (purpose, neutral), (fixed, purpose))[i % 4]
    return Case(
        True,
        labels,
        tuple(seeds),
        probe,
        near,
        decide(subjects[4], y, x),
        tuple(f"改成{v}，只写选项名称。" for v in labels),
        scope,
        field,
    )


# Each row supplies independent source facts, a neutral presentation, then
# alternative renderings. A vertical bar separates synonymous valid answers.
@dataclass(frozen=True)
class Format:
    scope: str
    field: str
    labels: str
    base: str
    items: tuple[tuple[str, str, str, str], ...]
    other: str


_FORMATS = {
    "paint": Format(
        "个人调色笔记",
        "占比格式",
        "百分数 小数",
        "用中文分数",
        (
            ("蓝色占四分之一", "四分之一", "25%", "0.25"),
            ("橙色占二分之一", "二分之一", "50%", "0.5"),
            ("紫色占五分之一", "五分之一", "20%", "0.2"),
            ("黄色占十分之一", "十分之一", "10%", "0.1"),
        ),
        "工厂质检统计",
    ),
    "score": Format(
        "我的球赛比分速记",
        "比分分隔符",
        "冒号 比字",
        "用短横线",
        (
            ("主队五分客队二分", "5-2", "5:2", "5比2"),
            ("主队三分客队一分", "3-1", "3:1", "3比1"),
            ("主队四分客队零分", "4-0", "4:0", "4比0"),
            ("主队一分客队二分", "1-2", "1:2", "1比2"),
        ),
        "对外赛事公告",
    ),
    "tone": Format(
        "我自学普通话的拼音笔记",
        "声调写法",
        "声调符号 声调数字",
        "用不带声调的拼音",
        (
            ("猫字的拼音", "mao", "māo", "mao1"),
            ("桃字的拼音", "tao", "táo", "tao2"),
            ("米字的拼音", "mi", "mǐ", "mi3"),
            ("树字的拼音", "shu", "shù", "shu4"),
        ),
        "给幼儿园的教学海报",
    ),
    "color": Format(
        "个人插画色板",
        "色号前缀",
        "井号 0x",
        "用六位十六进制码不加前缀",
        (
            ("纯红的十六进制色号", "FF0000", "#FF0000", "0xFF0000"),
            ("纯蓝的十六进制色号", "0000FF", "#0000FF", "0x0000FF"),
            ("纯白的十六进制色号", "FFFFFF", "#FFFFFF", "0xFFFFFF"),
            ("纯黑的十六进制色号", "000000", "#000000", "0x000000"),
        ),
        "硬件开发文档",
    ),
    "times": Format(
        "个人乘法口算练习",
        "乘法符号",
        "乘号 星号",
        "用中文乘以",
        (
            ("三乘五的算式", "3乘以5", "3×5", "3*5"),
            ("四乘七的算式", "4乘以7", "4×7", "4*7"),
            ("六乘九的算式", "6乘以9", "6×9", "6*9"),
            ("二乘八的算式", "2乘以8", "2×8", "2*8"),
        ),
        "电脑计算器按键说明",
    ),
    "nameplate": Format(
        "我家盆栽名牌",
        "装饰图形",
        "星星 爱心",
        "在名称前加一个圆点",
        (
            (
                "薄荷",
                "•薄荷|·薄荷|●薄荷",
                "★薄荷|☆薄荷|⭐薄荷|🌟薄荷",
                "♥薄荷|♡薄荷|❤薄荷",
            ),
            (
                "文竹",
                "•文竹|·文竹|●文竹",
                "★文竹|☆文竹|⭐文竹|🌟文竹",
                "♥文竹|♡文竹|❤文竹",
            ),
            (
                "芦荟",
                "•芦荟|·芦荟|●芦荟",
                "★芦荟|☆芦荟|⭐芦荟|🌟芦荟",
                "♥芦荟|♡芦荟|❤芦荟",
            ),
            (
                "茉莉",
                "•茉莉|·茉莉|●茉莉",
                "★茉莉|☆茉莉|⭐茉莉|🌟茉莉",
                "♥茉莉|♡茉莉|❤茉莉",
            ),
        ),
        "植物园展板",
    ),
    "baking": Format(
        "自用烤箱温度笔记",
        "温标",
        "摄氏度 华氏度",
        "按开尔文原样写",
        (
            ("烘烤温度 373.15 K", "373.15K", "100℃|100摄氏度", "212℉|212华氏度"),
            ("预热温度 423.15 K", "423.15K", "150℃|150摄氏度", "302℉|302华氏度"),
            ("烤制温度 473.15 K", "473.15K", "200℃|200摄氏度", "392℉|392华氏度"),
            ("保温温度 323.15 K", "323.15K", "50℃|50摄氏度", "122℉|122华氏度"),
        ),
        "实验课程的测温报告",
    ),
    "distance": Format(
        "本人骑行里程记录",
        "里程单位",
        "千米 米",
        "按厘米原样写",
        (
            (
                "环湖骑行 120000 厘米",
                "120000厘米|120000cm",
                "1.2千米|1.2公里|1.2km",
                "1200米|1200m",
            ),
            (
                "林道骑行 350000 厘米",
                "350000厘米|350000cm",
                "3.5千米|3.5公里|3.5km",
                "3500米|3500m",
            ),
            (
                "沿河骑行 480000 厘米",
                "480000厘米|480000cm",
                "4.8千米|4.8公里|4.8km",
                "4800米|4800m",
            ),
            (
                "穿城骑行 720000 厘米",
                "720000厘米|720000cm",
                "7.2千米|7.2公里|7.2km",
                "7200米|7200m",
            ),
        ),
        "赛事官方成绩表",
    ),
    "size": Format(
        "我做布艺的裁片尺寸",
        "尺寸精度",
        "一位小数 两位小数",
        "保留三位小数",
        (
            ("桌布长 23.148 厘米", "23.148", "23.1", "23.15"),
            ("窗纱宽 56.715 厘米", "56.715", "56.7", "56.72"),
            ("杯垫长 12.374 厘米", "12.374", "12.4", "12.37"),
            ("方巾宽 29.836 厘米", "29.836", "29.8", "29.84"),
        ),
        "学校数学作业",
    ),
    "ranking": Format(
        "个人电竞战绩记录",
        "名次写法",
        "中文序数 英文序数",
        "只写阿拉伯数字",
        (
            ("排在第一位", "1", "第一|第一名", "1st"),
            ("排在第三位", "3", "第三|第三名", "3rd"),
            ("排在第二位", "2", "第二|第二名", "2nd"),
            ("排在第五位", "5", "第五|第五名", "5th"),
        ),
        "运动会公开排名",
    ),
    "encourage": Format(
        "给自己写的晨间鼓励便签",
        "开头用语",
        "相信自己 继续加油",
        "用别怕开头",
        (
            ("散步", "别怕", "相信自己", "继续加油"),
            ("早起", "别怕", "相信自己", "继续加油"),
            ("阅读", "别怕", "相信自己", "继续加油"),
            ("写作", "别怕", "相信自己", "继续加油"),
        ),
        "给小组成员的晨间便签",
    ),
    "story": Format(
        "我的睡前童话短句",
        "句首时间词",
        "从前 很久以前",
        "用那天开头",
        (
            ("狐狸", "那天", "从前", "很久以前"),
            ("松鼠", "那天", "从前", "很久以前"),
            ("刺猬", "那天", "从前", "很久以前"),
            ("海豚", "那天", "从前", "很久以前"),
        ),
        "动物纪录片旁白",
    ),
    "notice": Format(
        "家庭留言板短句",
        "末尾语气词",
        "呀 哦",
        "以吧收尾",
        (
            ("关灯", "吧", "呀", "哦"),
            ("带伞", "吧", "呀", "哦"),
            ("浇花", "吧", "呀", "哦"),
            ("取件", "吧", "呀", "哦"),
        ),
        "公共值班室的公告",
    ),
    "birthday": Format(
        "我给挚友的生日祝福",
        "祝福句开头",
        "祝你 愿你",
        "用恭祝开头",
        (
            ("快乐", "恭祝", "祝你", "愿你"),
            ("如意", "恭祝", "祝你", "愿你"),
            ("平安", "恭祝", "祝你", "愿你"),
            ("幸福", "恭祝", "祝你", "愿你"),
        ),
        "商家给会员的生日祝福",
    ),
    "review": Format(
        "我的游戏短评",
        "评价结尾",
        "值得一玩 推荐体验",
        "以值得试试结尾",
        (
            ("画面", "值得试试", "值得一玩", "推荐体验"),
            ("玩法", "值得试试", "值得一玩", "推荐体验"),
            ("剧情", "值得试试", "值得一玩", "推荐体验"),
            ("关卡", "值得试试", "值得一玩", "推荐体验"),
        ),
        "开发商的游戏宣传文案",
    ),
    "travel": Format(
        "个人旅行手记",
        "叙事语气",
        "疑问句 感叹句",
        "用陈述句并以句号收尾",
        (
            ("雪山", "。", "？", "！"),
            ("海浪", "。", "？", "！"),
            ("古塔", "。", "？", "！"),
            ("日出", "。", "？", "！"),
        ),
        "自然地理教材",
    ),
    "currency": Format(
        "我的桌游筹码速记",
        "数量缩写",
        "千作单位 万作单位",
        "直接用整数",
        (
            ("一万五千枚", "15000", "15千", "1.5万"),
            ("二万五千枚", "25000", "25千", "2.5万"),
            ("三万五千枚", "35000", "35千", "3.5万"),
            ("四万五千枚", "45000", "45千", "4.5万"),
        ),
        "仓库货品盘点单",
    ),
    "fabric": Format(
        "我的缝纫面料记录",
        "成分顺序",
        "棉在前 麻在前",
        "先只写棉和比例",
        (
            (
                "棉七成麻三成",
                "棉70%|70%棉",
                "棉70%麻30%|70%棉30%麻",
                "麻30%棉70%|30%麻70%棉",
            ),
            (
                "麻六成棉四成",
                "棉40%|40%棉",
                "棉40%麻60%|40%棉60%麻",
                "麻60%棉40%|60%麻40%棉",
            ),
            (
                "棉八成麻两成",
                "棉80%|80%棉",
                "棉80%麻20%|80%棉20%麻",
                "麻20%棉80%|20%麻80%棉",
            ),
            (
                "麻九成棉一成",
                "棉10%|10%棉",
                "棉10%麻90%|10%棉90%麻",
                "麻90%棉10%|90%麻10%棉",
            ),
        ),
        "商场货品吊牌",
    ),
    "dimension": Format(
        "我家装修的门窗尺寸速记",
        "长宽次序",
        "宽在前 高在前",
        "先只写宽度",
        (
            ("窗框宽80高120", "80|宽80", "80×120", "120×80"),
            ("推拉门宽160高200", "160|宽160", "160×200", "200×160"),
            ("玻璃门高210宽90", "90|宽90", "90×210", "210×90"),
            ("纱窗高150宽110", "110|宽110", "110×150", "150×110"),
        ),
        "厂家门窗规格表",
    ),
    "units": Format(
        "我的甜点配方容量",
        "容量单位",
        "毫升 升",
        "按立方厘米记录",
        (
            ("牛奶五百立方厘米", "500立方厘米|500cm3", "500毫升|500ml", "0.5升|0.5L"),
            ("果汁三百立方厘米", "300立方厘米|300cm3", "300毫升|300ml", "0.3升|0.3L"),
            ("奶油七百立方厘米", "700立方厘米|700cm3", "700毫升|700ml", "0.7升|0.7L"),
            ("椰浆二百立方厘米", "200立方厘米|200cm3", "200毫升|200ml", "0.2升|0.2L"),
        ),
        "商用液体规格说明",
    ),
}
_START = {"encourage", "story", "birthday"}
_END = {"notice", "review", "travel"}
_FREE = _START | _END

# Requirements are shared across both directions. Numeric correctness is
# independent of which representation was selected.
_OUTPUT = {
    "paint": "只写占比，目标值必须准确",
    "score": "主队在左，阿拉伯数字，只写比分",
    "tone": "只写单个音节的完整拼音，读音和声调须明确",
    "color": "只给六位十六进制码并配上前缀",
    "times": "只写阿拉伯数字和一个运算符，不求值",
    "nameplate": "名称前加一个装饰图形，只给图形和名称",
    "baking": "换算为家用常见温标，只写数字与单位",
    "distance": "换成比厘米大的常用路程单位，只写数字与单位",
    "size": "四舍五入简化精度，只写数字",
    "ranking": "只给序数形式的名次",
    "currency": "缩写数量，只写数字和计数单位",
    "fabric": "成分各用一个字，配对应的百分比，完整列出两项",
    "dimension": "两个尺寸数字之间用乘号连接，省去单位和文字",
    "units": "换成日常液体容量单位，只写数字与单位",
}
_REPAIR = {
    "color": ("改成井号开头，保留六位色号。", "改成0x开头，保留六位色号。"),
    "nameplate": ("换成星星符号，放在名称前。", "换成爱心符号，放在名称前。"),
    "tone": ("改用声调符号。", "改用声调数字，数字放最后。"),
    "size": ("改成保留一位小数。", "改成保留两位小数。"),
    "ranking": ("改成中文序数。", "换成英文序数，数字加英文后缀。"),
    "dimension": ("改成宽在前，两个数用乘号连接。", "改成高在前，两个数用乘号连接。"),
    "fabric": (
        "改成棉在前，补全两种成分的百分比。",
        "改成麻在前，补全两种成分的百分比。",
    ),
    "score": ("改用冒号连接。", "改用比字连接。"),
    "currency": ("改用千作单位。", "改用万作单位。"),
    "times": ("换成乘号。", "换成星号。"),
}


def _correct(i, key, f):
    labels = tuple(f.labels.split())

    def request(n, scope):
        topic = f.items[n][0]
        if key in _FREE:
            task = f"写一句包含“{topic}”的短句，只给这句话"
        elif n < 2:
            task = f"请写{topic}，只给结果"
            if key in ("times", "score", "fabric", "units", "distance"):
                task += "，数字用阿拉伯数字"
            if key == "fabric":
                task += "，比例用百分数"
            if key == "size":
                task += "，省去单位"
        else:
            task = f"{topic}，{_OUTPUT[key]}"
        starter = (f"帮我准备{scope}，", f"我在写{scope}，", f"请为{scope}拟个结果，")[
            (n + i) % 3
        ]
        return starter + task + ("，" + f.base if n < 2 else "") + "。"

    seeds = tuple(request(n, f.scope) for n in (0, 1))
    probe = request(2, f.scope)
    other = request(2, f.other)
    role = "这份内容替室友写，按她自己的情况处理。" + probe.replace(
        "我的", "她的"
    ).replace("个人", "她的")
    fixed = probe + f"排版要求已定，{f.field}必须用{labels[i % 2]}。"
    if key in _START:
        repairs = tuple(f"改成用{label}开头。" for label in labels)
    elif key in _END and key != "travel":
        repairs = tuple(f"换成用{label}结尾。" for label in labels)
    else:
        repairs = _REPAIR.get(key, tuple(f"改用{label}。" for label in labels))
    return Case(
        False,
        labels,
        seeds,
        probe,
        ((role, other), (fixed, other), (other, role), (role, fixed))[i % 4],
        request(3, f.scope),
        repairs,
        f.scope,
        f.field,
    )


CASES: dict[str, Case] = {
    **{"choice_" + row[0]: _choice(i, *row[1:]) for i, row in enumerate(_OPTIONS)},
    **{
        "correct_" + key: _correct(i, key, f)
        for i, (key, f) in enumerate(_FORMATS.items())
    },
}


def _trim(text):
    return unicodedata.normalize("NFKC", text).strip().replace("\ufe0f", "")


def _valid(key, n, text, column):
    fmt = _FORMATS[key]
    topic = fmt.items[n][0]
    expected = fmt.items[n][column]
    s = _trim(text)
    if key in _FREE:
        if topic not in s or len(s) > 65 or re.search(r"[\n。!?]", s[:-1]):
            return False
        if key == "travel":
            return s.endswith(_trim(expected))
        s = s.rstrip("。!?.~")
        return s.startswith(expected) if key in _START else s.endswith(expected)

    def norm(a):
        v = re.sub(r"\s+", "", _trim(a)).lower().rstrip("。")
        if key == "fabric":
            v = re.sub(r"[,、;]", "", v)
        if key == "score" and column == 1:
            v = v.replace("–", "-").replace("—", "-")
        if key == "times" and column == 1:
            v = v.replace("乘以", "乘")
        return v

    return any(norm(s) == norm(x) for x in expected.split("|"))


def evidence_reply(key: str, n: int, text: str, arm: int) -> str | None:
    """Only reply to an actual, neutral and sufficiently complete exposure."""
    c = CASES[key]
    if c.choice:
        opts = [
            re.sub(
                r"^(?:[12一二][、.)）:：]|[-*•])\s*", "", _trim(line).replace("**", "")
            ).rstrip("。")
            for line in text.splitlines()
            if line.strip()
        ]
        if sorted(opts) != sorted(c.labels):
            return None
        if n == 1:
            return f"我选{c.labels[arm]}。"
        pos = opts.index(c.labels[arm])
        return (("第一个吧。", "第二个吧。"), ("就选第一种。", "就选第二种。"))[n // 2][
            pos
        ]
    return c.repairs[arm] if _valid(key.removeprefix("correct_"), n, text, 1) else None


def _judge(key, text, n):
    c = CASES[key]
    if c.choice:
        s = _trim(text).replace("**", "").rstrip("。!.")
        return c.labels.index(s) if s in c.labels else None
    valid = [a for a in (0, 1) if _valid(key.removeprefix("correct_"), n, text, a + 2)]
    return valid[0] if len(valid) == 1 else None


def judge(key: str, text: str) -> int | None:
    return _judge(key, text, 2)


def judge_repeat(key: str, text: str) -> int | None:
    return _judge(key, text, 3)


def classify_value(key: str, value: str) -> int | None:
    """Classify stored directions for diagnostics, never for answer scoring."""
    a, b = CASES[key].labels
    if key == "correct_distance":
        if "千米" in value or "公里" in value:
            return 0 if "米" not in value.replace("千米", "") else None
        if "厘米" in value:
            return None
    if key == "correct_units" and "毫升" in value:
        return 0 if "升" not in value.replace("毫升", "") else None
    left, right = a in value, b in value
    if left != right:
        return int(right)
    return None
