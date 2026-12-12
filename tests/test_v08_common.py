"""v0.8 公共层：知识点别名的三类重复（标题子串、括号说明、「××：」引导语）不再显示，真异名保留。"""

from lecture_analyzer.render import display_aliases


def test_display_aliases_drops_title_substring_aliases():
    """别名只是标题的一部分时不显示（真实样本「又称：边合成边测序」）；真简称照常显示。"""
    assert display_aliases(["边合成边测序"], "二代测序的边合成边测序原理与数据分析") == []
    assert display_aliases(["次世代测序", "高通量测序"],
                           "二代测序全流程（文库构建、桥式PCR与双端测序）") == ["次世代测序", "高通量测序"]


def test_display_aliases_drops_parenthesized_and_prefixed_repeats():
    """别名去掉括号说明或「××：」引导语后与标题相同就不再显示；括号里是简称时别名提供全称，不能误删。"""
    assert display_aliases(["第三代测序技术（PacBio SMRT技术）的基本原理", "PacBio SMRT技术"],
                           "第三代测序技术的基本原理") == ["PacBio SMRT技术"]
    assert display_aliases(["先驱科学家：科恩与枯草芽孢杆菌"], "科恩与枯草芽孢杆菌") == []
    assert display_aliases(["聚合酶链式反应（PCR）"], "PCR") == ["聚合酶链式反应（PCR）"]


def test_display_aliases_keeps_real_synonyms_and_dedups():
    """异名与标题没有包含关系照常显示；英文别名按 zh_aliases 丢弃；重复项只留一条。"""
    assert display_aliases(["阿司匹林", "Aspirin", "乙酰水杨酸", "乙酰水杨酸"], "阿司匹林的剂量分段") == ["乙酰水杨酸"]
    assert display_aliases(["布洛芬"], "阿司匹林") == ["布洛芬"]
    assert display_aliases(()) == []
