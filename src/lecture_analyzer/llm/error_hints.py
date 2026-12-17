"""配置与运行错误的统一 Issue 结构（C-4；错误翻译规则在阶段四的 C-16 追加）。

这里只放不依赖任何模型/配置类型的数据结构，供 config、config_edit、预设和之后的页面共用。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

IssueLevel = Literal["parse_error", "profile_unusable", "hint"]


@dataclass(frozen=True)
class Issue:
    """一条配置/运行问题。

    - parse_error：config.toml 无法解析，整份加载失败（load_config 仍抛 ConfigError）；
    - profile_unusable：某个档案或步骤引用不可用，message 写明原因与受影响的步骤；
    - hint：建议修改，不影响使用。

    target 是档案引用（API 档案用裸名，Harness 用 harness:<name>，全局问题留空）；field 是要改的
    字段路径（与表单 name 一致，如 options.stream）；suggested 是建议值，None 表示没有建议值。
    """

    level: IssueLevel
    code: str
    target: str = ""
    field: str = ""
    message: str = ""
    suggested: Any = None
