"""书的封面：有哪十种，新课自动挑哪一种。

图案在 static/covers.svg（一种一个 <symbol id="cover-编号">），颜色在 static/covers.css（[data-cover="编号"]）。
这里只管挑，不读写文件；哪门课用了哪种由调用的地方记住，编号存进了用户的数据，不能改名。
"""

from __future__ import annotations

import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class Cover:
    name: str  # 换封面时给人看的名字
    words: tuple[str, ...]  # 课名里有这些词就优先用它；英文写小写


# 一样合适时，排在前面的先用：抽象、放在哪门课上都不奇怪的在前，一看就是某一科的在后；挨着的颜色差得远
COVERS: dict[str, Cover] = {
    "wave": Cover("波纹", (
        "物理", "量子", "量子力学", "流体力学", "热力学", "声学", "光学", "电磁", "电子", "电路", "电工", "信号", "通信", "振动",
        "海洋", "音乐", "心理", "physics", "quantum", "acoustic", "optic", "electr", "signal", "wave", "music", "psycholog",
        "물리", "양자", "열역학", "유체역학", "전자", "신호", "음향", "음악", "심리")),
    "contour": Cover("等高线", (
        "地理", "地质", "地球", "地图", "测绘", "遥感", "环境", "环境工程", "气象", "气候", "水文", "水文学", "土壤", "矿", "城市", "规划", "旅游",
        "geograph", "geolog", "earth", "environment", "climate", "soil", "지리", "지질", "지구", "환경", "기후", "토양")),
    "planet": Cover("行星", (
        "天文", "天文学", "天体", "天体物理", "宇宙", "航天", "航空", "数学", "高数", "微积分", "代数", "几何", "概率", "统计", "逻辑", "哲学",
        "astronom", "cosmo", "space", "math", "calculus", "algebra", "geometr", "statistic", "probabilit", "philosoph",
        "천문", "우주", "수학", "미적분", "통계", "확률", "철학")),
    "lattice": Cover("碳管", (
        "化学", "化工", "化学工程", "分子", "分子生物", "结构生物", "材料", "纳米", "晶体", "蛋白", "酶", "基因", "基因工程", "遗传", "代谢",
        "药学", "药理", "药物", "药剂", "chemi", "molecul", "molecular biolog", "material", "nano", "crystal", "protein", "enzym", "genetic", "genom",
        "pharma", "화학", "화학공학", "분자", "분자생물", "재료", "나노", "단백질", "효소", "유전", "유전공학", "약학", "약리")),
    "pages": Cover("翻开的书", (
        "文学", "语", "写作", "阅读", "历史", "史", "法学", "法律", "宪法", "民法", "刑法", "政治", "思想", "马克思", "毛泽东", "新闻",
        "传播", "教育", "社会", "文化", "经济", "管理", "会计", "金融", "市场", "贸易",
        "literature", "language", "english", "writing", "history", "law", "politic", "econom", "management", "accounting", "education",
        "문학", "국어", "영어", "한국어", "중국어", "역사", "법학", "정치", "사회", "문화", "경제", "경영", "회계", "교육")),
    "leaf": Cover("叶片", (
        "植物", "植物生理", "植物病理", "生物", "生态", "农", "林学", "园艺", "园林", "花卉", "作物", "草业", "中医", "中医学", "中药", "中药学",
        "botan", "plant", "biolog", "ecolog", "agricult", "forest", "horticult",
        "식물", "생물", "생태", "농업", "농학", "원예", "산림")),
    "gear": Cover("齿轮", (
        "机械", "力学", "工程", "制造", "设备", "工艺", "自动化", "机器", "汽车", "土木", "建筑", "计算机", "软件", "编程", "编程语言", "c语言", "程序", "算法",
        "数据", "网络", "人工智能", "mechan", "engineer", "machine", "robot", "comput", "program", "software", "algorithm", "data",
        "기계", "재료역학", "구조역학", "공학", "공정", "로봇", "건축", "컴퓨터", "프로그래밍", "데이터")),
    "ferment": Cover("气泡", (
        "发酵", "发酵工程", "酿", "酒", "饮料", "食品", "食品工程", "生物工程", "生物技术", "细胞", "细胞生物", "组织", "血液", "生理", "病理", "解剖", "医学",
        "护理", "ferment", "brew", "beverage", "food", "biotech", "cell", "cell biolog", "physiolog", "anatom", "medic",
        "발효", "발효공학", "양조", "식품", "식품공학", "생물공학", "세포", "세포생물", "생리", "해부", "의학")),
    "industry": Cover("杆菌", (
        "微生物", "微生物工程", "微生物技术", "细菌", "真菌", "菌", "抗生素", "microb", "microbiolog", "bacteri", "fung", "antibiotic",
        "미생물", "미생물공학", "세균", "진균", "항생제")),
    "virus": Cover("病毒外壳", (
        "病毒", "免疫", "传染", "流行病", "疫苗", "virus", "virolog", "immun", "epidemi", "vaccine",
        "바이러스", "면역", "감염", "전염", "백신")),
}


def _fit(cover: Cover, name: str) -> tuple[int, int]:
    """封面和课名有多对得上，越大越合适，(0, 0) 是对不上。

    一个课名常常对上好几种（植物病毒学、食品微生物学），中文、韩文、英文的课名都把主要的放在后面，
    所以比哪个词结束得晚；结束在同一处的取长的，「分子生物」胜过「生物」；
    「天文学」这样的整词也列着，免得被当成「文学」。
    """
    return max(((name.rfind(word) + len(word), len(word)) for word in cover.words if word in name), default=(0, 0))


def pick(name: str, used: Sequence[str]) -> str:
    """给一门新课挑封面，返回编号。used 是其他课正在用的编号，按加入的先后，最近的在最后；不认识的编号不算。

    封面是用来认书的，所以先挑用得最少的：对得上课名的那种已经在别的书上、又还有没用过的，就不再重复。
    用得一样少时，课名对得上的先；都对不上，挑离最近几门最远的。
    """
    name = unicodedata.normalize("NFKC", name).casefold()
    last_used = {cover: index for index, cover in enumerate(used)}

    def order(cover: str) -> tuple[int, int, int, int]:
        end, length = _fit(COVERS[cover], name)
        return used.count(cover), -end, -length, last_used.get(cover, -1)

    return min(COVERS, key=order)
