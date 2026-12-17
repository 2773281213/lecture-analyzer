"""在设置页里改设置（命令行用户也可以直接改文件）：

- config.toml 用 tomlkit 修改，保留注释和顺序；新内容先写进同一目录的临时文件试读一遍，没问题才替换原文件；
- 型号、接口地址写进 .env（档案设置了 model_env / base_url_env 时，.env 的值优先于 config.toml）；
  改 .env 只动对应的那一行，其余行和注释原样保留，并同步当前进程的环境变量；
- 密钥存进 Windows 凭据管理器（credentials.py），.env 里同名的旧值清空，免得两处不一致。

只开放设置页上的这些项，取值都先校验再写入。
"""

from __future__ import annotations

import math
import os
import re
import shlex
import tempfile
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import tomlkit
from dotenv import dotenv_values

from .asr import ASR_BACKENDS
from .config import AppConfig, ConfigError, _missing_capabilities, load_config, validate_strict
from .credentials import check_name, set_secret
from .llm import HarnessChannel, ModelProfile
from .llm import presets as llm_presets
from .llm.base import STRUCTURED_MODES

STEP_LABELS = {
    "page_digest": "课件和资料逐页识别（需要能看图）", "match": "课件匹配到各讲", "exam_plan": "分析考试方案",
    "extract": "整理笔记", "integrate": "整合课程记忆", "review": "总复习讲义", "material": "资料拆题", "report": "考前报告",
    "qa_retrieve": "问答：查找相关知识点", "qa": "问答：回答",
}
_DEVICE = re.compile(r"^(auto|cpu|cuda(:\d{1,2})?)$")
_UNSAFE = re.compile(r"[\x00-\x1f\x7f]")
_NEEDS_QUOTES = re.compile(r"[\s#'\"\\]")
MAX_VALUE_CHARS = 500
MAX_DIGEST_WORKERS = 16
_API_NAME = re.compile(r"^[a-zA-Z0-9_-]+$")
_API_ADAPTERS = ("anthropic", "gemini", "openai_compat")
_STRUCTURED_MODES = STRUCTURED_MODES  # C-7：与加载器/下拉框接受同一集合


def clean_value(value: str) -> str:
    text = value.strip()
    if len(text) > MAX_VALUE_CHARS or _UNSAFE.search(text):
        raise ConfigError("取值过长或含有控制字符")
    return text


def parse_custom_acp_args(raw: str) -> list[str]:
    """把设置页 args 输入框解析成参数列表：空串返回 []，其余按 POSIX 引号规则拆分，未闭合引号报错。"""
    text = (raw or "").strip()
    if not text:
        return []
    try:
        parts = shlex.split(text, posix=True)
    except ValueError as exc:
        raise ConfigError("启动参数引号未闭合，请检查 args 格式") from exc
    return [clean_value(part) for part in parts]


# ---------- config.toml ----------


def config_file(cfg: AppConfig) -> Path:
    if cfg.source is None:
        raise ConfigError("不知道配置文件的位置，无法修改")
    return cfg.source


def _read_before(path: Path) -> dict[str, Any] | None:
    """写入前的原始 TOML，供 validate_strict 识别同路径且值/类型未变的旧未知键。"""
    try:
        with path.open("rb") as file:
            return tomllib.load(file)
    except (OSError, tomllib.TOMLDecodeError):
        return None


def _save_document(cfg: AppConfig, doc: Any, touched: set[tuple[str, ...]]) -> AppConfig:
    """把改好的 tomlkit 文档原子写回 config.toml，先写临时文件试读，成功后再替换。

    C-3/D8：试读走 validate_strict(written, touched, before=原始文档)，只严格校验本次写入
    涉及的表；被触及表里同路径、值/类型都没变的旧未知键只在校验副本中剥离（原文保留）。
    不通过就抛 ConfigError，原文件不动。宽容的 load_config 只用于启动和读取。
    """
    path = config_file(cfg)
    before = _read_before(path)
    fd, temp = tempfile.mkstemp(prefix=".config-", suffix=".toml", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as file:
            file.write(tomlkit.dumps(doc))
        with Path(temp).open("rb") as file:
            written = tomllib.load(file)
        validate_strict(written, touched, before=before)  # 不通过时原文件不动
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)
    return load_config(path)


def _touched_tables(changes: dict[tuple[str, ...], Any]) -> set[tuple[str, ...]]:
    """从 update_config 的 changes 键推导本次写入涉及的表路径（供 validate_strict 使用）。"""
    touched: set[tuple[str, ...]] = set()
    for keys in changes:
        if not keys:
            continue
        if keys[0] in ("models", "harnesses") and len(keys) >= 2:
            touched.add((keys[0], keys[1]))
        else:
            touched.add((keys[0],))
    return touched


def _apply_changes(doc: Any, changes: dict[tuple[str, ...], Any]) -> None:
    """把 {(表, …, 键): 值} 应用到 tomlkit 文档（值为 None 表示删掉这一项）。"""
    for keys, value in changes.items():
        table: Any = doc
        for key in keys[:-1]:
            if key not in table:
                table[key] = tomlkit.table()
            table = table[key]
        if value is None:
            table.pop(keys[-1], None)
        else:
            table[keys[-1]] = value


def _candidate_raw(doc: Any) -> dict[str, Any]:
    """把候选 tomlkit 文档重新解析成普通 TOML 数据（与写盘后再试读等价）。"""
    return tomllib.loads(tomlkit.dumps(doc))


def _preflight_document(cfg: AppConfig, doc: Any, touched: set[tuple[str, ...]]) -> None:
    """在任何外部存储（.env / SQLite）修改前，完整构造候选配置并做严格校验。"""
    path = config_file(cfg)
    validate_strict(_candidate_raw(doc), touched, before=_read_before(path))


def _preflight_changes(cfg: AppConfig, changes: dict[tuple[str, ...], Any]) -> None:
    path = config_file(cfg)
    doc = tomlkit.parse(path.read_text(encoding="utf-8"))
    _apply_changes(doc, changes)
    _preflight_document(cfg, doc, _touched_tables(changes))


def update_config(cfg: AppConfig, changes: dict[tuple[str, ...], Any]) -> AppConfig:
    """按 {(表, …, 键): 值} 修改 config.toml（值为 None 表示删掉这一项），返回重新读取的配置。"""
    path = config_file(cfg)
    doc = tomlkit.parse(path.read_text(encoding="utf-8"))
    _apply_changes(doc, changes)
    return _save_document(cfg, doc, _touched_tables(changes))


class ChannelInUseError(ConfigError):
    """删除被引用的渠道/档案：detail 携带全部引用位置。"""


def _same_target(a: ModelProfile | HarnessChannel, b: ModelProfile | HarnessChannel) -> bool:
    """目标身份 = 所属命名空间 + 名称；同名 API 与 Harness 是两个不同目标。"""
    return type(a) is type(b) and a.name == b.name


def _refers_to(cfg: AppConfig, ref: str, target: ModelProfile | HarnessChannel) -> bool:
    """引用是否指向指定目标（保留命名空间）。

    显式 model: / harness: 只匹配对应类型；裸名只在命名空间无歧义时匹配。
    """
    text = (ref or "").strip()
    if not text:
        return False
    if text.startswith("harness:"):
        return isinstance(target, HarnessChannel) and text[len("harness:"):] == target.name
    if text.startswith("model:"):
        return isinstance(target, ModelProfile) and text[len("model:"):] == target.name
    if text != target.name:
        return False
    if isinstance(target, ModelProfile):
        return target.name not in cfg._harness_names
    return target.name not in cfg._model_names


def _iter_courses(library: Any = None, courses: Any = None) -> list[Any]:
    """统一课程引用检查的课程来源：settings_view 直接传 courses 列表，避免为渲染页面重复开库。"""
    if courses is not None:
        return list(courses)
    return list(library.courses()) if library is not None else []


def reference_locations(
    cfg: AppConfig,
    target: ModelProfile | HarnessChannel | str,
    library: Any = None,
    *,
    courses: Any = None,
) -> list[str]:
    """删除前全量引用检查：[steps]、所有 fallback、[asr].llm_profile、SQLite courses.asr。

    target 可以是目标对象或引用；检查时保留命名空间，显式前缀只匹配对应类型，
    裸名仅在无歧义时匹配。
    """
    target_obj = target if isinstance(target, (ModelProfile, HarnessChannel)) else cfg.resolve_target(target)
    locations: list[str] = []
    for step in STEP_LABELS:
        if _refers_to(cfg, cfg.steps.get(step, ""), target_obj):
            locations.append(f"步骤「{STEP_LABELS[step].split('（')[0]}」")
    if _refers_to(cfg, cfg.asr.llm_profile, target_obj):
        locations.append("全局大模型转写 [asr].llm_profile")
    for mname, profile in cfg.models.items():
        if _same_target(profile, target_obj):
            continue
        if _refers_to(cfg, str(profile.options.get("fallback") or ""), target_obj):
            locations.append(f"档案「{mname}」的 fallback")
    for hname, channel in cfg.harnesses.items():
        if _same_target(channel, target_obj):
            continue
        if _refers_to(cfg, channel.fallback or "", target_obj):
            locations.append(f"渠道「{hname}」的 fallback")
    for course in _iter_courses(library, courses):
        spec = (getattr(course, "asr", None) or "").strip()
        if spec.startswith("llm:"):
            arg = spec.split(":", 1)[1]
            if _refers_to(cfg, arg, target_obj):
                locations.append(f"课程「{course.name}」的转写方案（{spec}）")
    return locations


def _replacement_ref(cfg: AppConfig, replacement: str) -> str:
    """由解析后的目标对象生成无歧义引用（修复 harness:swap 被写成 harness:harness:swap）。"""
    target = cfg.resolve_target(replacement)
    return cfg.ref_for_target(target)


def _iter_targets(cfg: AppConfig):
    """枚举所有可配置目标；同名 API 与 Harness 是两个独立目标，均保留（旧格式 harness 只在 harnesses 出现一次）。"""
    for name, profile in cfg.models.items():
        yield name, profile
    for name, channel in cfg.harnesses.items():
        yield name, channel


def compatible_replacements(
    cfg: AppConfig,
    target: ModelProfile | HarnessChannel | str,
    courses: Any = (),
) -> list[dict[str, Any]]:
    """筛选可替代 target 的目标：排除自己、已配置且不缺地址、可用且满足所有被引用步骤的能力要求，
    并且当 target 被 [asr].llm_profile 或任意课程转写引用时还必须支持听音频。"""
    target_obj = target if isinstance(target, (ModelProfile, HarnessChannel)) else cfg.resolve_target(target)
    referenced_steps = [
        step for step in STEP_LABELS if _refers_to(cfg, cfg.steps.get(step, ""), target_obj)
    ]
    audio_required = _refers_to(cfg, cfg.asr.llm_profile, target_obj) or any(
        (getattr(course, "asr", None) or "").strip().startswith("llm:")
        and _refers_to(cfg, (getattr(course, "asr", None) or "").split(":", 1)[1], target_obj)
        for course in _iter_courses(courses=courses)
    )
    result: list[dict[str, Any]] = []
    for candidate_name, candidate in _iter_targets(cfg):
        if _same_target(candidate, target_obj):
            continue
        try:
            cfg.ensure_target_usable(candidate)
        except ConfigError:
            continue  # 零/负预算等硬性不可用目标不能作为替代者
        if not candidate.is_configured:
            continue
        if isinstance(candidate, ModelProfile) and candidate.missing_base_url:
            continue
        if any(_missing_capabilities(step, candidate) for step in referenced_steps):
            continue
        if audio_required and not candidate.can_transcribe_audio:
            continue
        result.append({
            "ref": cfg.ref_for_target(candidate),  # 直接由目标对象生成，不再拿裸名重新解析
            "name": candidate_name,
            "label": f"{candidate_name}（{candidate.model}）",
            "is_harness": isinstance(candidate, HarnessChannel),
        })
    return result


# ---------- 删除 tomlkit 表并修正注释归属 ----------


@dataclass
class _TableNode:
    """文档里按源码顺序出现的表头节点（segment=显式 [super] 表头，leaf=[super.name] 子表）。"""

    kind: str
    path: tuple[str, ...]
    item: Any
    body: list
    parent: Any = None
    key: str = ""


def _toml_body(item: Any) -> list | None:
    """取出 tomlkit 表项的内部 _body 列表；普通键值（String 等）没有 _body，返回 None。"""
    value = getattr(item, "value", None)
    return getattr(value, "_body", None)


def _walk_toml_children(body: list, parent_path: tuple[str, ...], parent: Any, nodes: list[_TableNode]) -> None:
    for key, item in body:
        if key is None:
            continue
        item_body = _toml_body(item)
        if item_body is None:  # 普通键值（String 等），不是子表
            continue
        name = str(getattr(key, "key", key))
        path = parent_path + (name,)
        nodes.append(_TableNode("leaf", path, item, item_body, parent, name))
        _walk_toml_children(item_body, path, item, nodes)


def _toml_table_nodes(doc: Any) -> list[_TableNode]:
    """按源码顺序枚举文档里出现的表头（跳过 tomlkit 为 [models.x] 合成的 _is_super_table 表头）。"""
    nodes: list[_TableNode] = []
    for key, item in doc.body:
        if key is None:
            continue
        name = str(getattr(item, "name", None) or "")
        body = _toml_body(item) or []
        if not getattr(item, "_is_super_table", False):
            nodes.append(_TableNode("segment", (name,), item, body))
        _walk_toml_children(body, (name,), item, nodes)
    return nodes


def _split_trailing_gap(body: list) -> tuple[list, list]:
    """把表体分成「键值项」与「尾部空行/注释」两段。"""
    index = len(body)
    while index > 0 and body[index - 1][0] is None:
        index -= 1
    return body[:index], body[index:]


def _strip_attached_comments(body: list) -> list:
    """删掉紧贴在下一张表头上方的连续注释块（连同它前面的一行空行），返回删掉的内容。"""
    content, gap = _split_trailing_gap(body)
    index = len(gap)
    while index > 0 and type(gap[index - 1][1]).__name__ == "Comment":
        index -= 1
    if index > 0 and type(gap[index - 1][1]).__name__ in ("Whitespace", "Null"):
        index -= 1
    body[:] = content + gap[:index]
    return gap[index:]


def _delete_table_with_comments(doc: Any, path: tuple[str, ...]) -> None:
    """删除 tomlkit 文档里的一张表（含其嵌套子表），并修正表间注释的归属。

    tomlkit 把两张表之间的注释行存成前一张表的尾部内容，直接 `del` 会删错注释。这里：
    - 紧贴被删表头上方的连续注释块（中间没有空行）随被删表一起删除；
    - 紧贴下一张表头上方的注释块（存成了被删表尾部）移到前一张表尾部，仍留在下一张表上方；
    - 其余注释与空行布局不变。被删表与前后表可以处在不同超级表里（如 [models.relay] 后紧跟 [harnesses.x]）。
    """
    nodes = _toml_table_nodes(doc)
    target_index = next(
        (index for index, node in enumerate(nodes) if node.kind == "leaf" and node.path == path),
        None,
    )
    if target_index is None:
        # 找不到对应表头（内联表、点号键写法，或 tomlkit 内部结构变化）：退回普通删除，只是不调整注释归属
        container: Any = doc
        for key in path[:-1]:
            container = container[key]
        del container[path[-1]]
        return
    last_index = target_index
    for index in range(target_index + 1, len(nodes)):
        node = nodes[index]
        if node.kind == "leaf" and node.path[:len(path)] == path:
            last_index = index
        else:
            break
    previous = nodes[target_index - 1] if target_index > 0 else None
    last_node = nodes[last_index]
    _, gap = _split_trailing_gap(last_node.body)
    if previous is not None:
        _strip_attached_comments(previous.body)
        previous.body.extend(gap)
    else:
        # 被删表是文档第一张表：把紧贴表头的注释块从文件头删掉（罕见边界）。
        first_table = next((index for index, (key, _) in enumerate(doc.body) if key is not None), None)
        if first_table is not None:
            leading = doc.body[:first_table]
            _strip_attached_comments(leading)
            doc.body[:first_table] = leading
    parent = nodes[target_index].parent
    del parent[nodes[target_index].key]


def delete_target(
    cfg: AppConfig,
    name: str,
    *,
    library: Any = None,
    replacement: str = "",
) -> AppConfig:
    """删除 API 档案（[models]）或本机 Harness 渠道（[harnesses]）。

    - 被引用时默认阻止并列出全部引用位置；可选：在确认表单里选中一个能力兼容的替代者，一并改指后删除；
    - 先改数据库 courses.asr 引用，再经 tomlkit + 临时文件试读原子删盘；配置写盘成功后由路由层清理运行态；
    - API 档案不默认删凭据管理器里的密钥（设置页单独提示）。
    """
    raw_ref = (name or "").strip()
    try:
        target = cfg.resolve_target(raw_ref)
    except ConfigError:
        # 名称同时被一个有效目标和一个被隔离声明占用时，裸名解析按歧义拒绝是执行路径的正确行为；
        # 删除面板明确针对当前可见的有效目标，这里仍允许按裸名删除它（另一张表按原始 adapter 决定是否连带）。
        if raw_ref.startswith(("model:", "harness:")):
            raise
        valid = []
        if raw_ref in cfg.models:
            valid.append(cfg.models[raw_ref])
        if raw_ref in cfg.harnesses:
            valid.append(cfg.harnesses[raw_ref])
        if len(valid) != 1 or not (raw_ref in cfg.isolated_models or raw_ref in cfg.isolated_harnesses):
            raise
        target = valid[0]
    name = target.name  # 支持显式 harness:/model: 前缀（同名隔离档案存在时据此消歧）
    courses = _iter_courses(library)
    locations = reference_locations(cfg, target, courses=courses)
    replacement_value = clean_value(replacement) if replacement else ""
    if locations and not replacement_value:
        raise ChannelInUseError("该档案/渠道正在被引用：" + "、".join(locations))
    replacement_ref = ""
    replacement_target = None
    if replacement_value:
        replacement_target = cfg.resolve_target(replacement_value)
        if _same_target(replacement_target, target):
            raise ConfigError("替代者不能是被删除的渠道本身")
        cfg.ensure_target_usable(replacement_target)  # 零预算等不可用目标不得作为替代者
        replacement_ref = cfg.ref_for_target(replacement_target)
        if not replacement_target.is_configured:
            raise ConfigError(f"替代者「{replacement_value}」还没有填写型号")
        if isinstance(replacement_target, ModelProfile) and replacement_target.missing_base_url:
            raise ConfigError(f"替代者「{replacement_value}」还没有填写接口地址（/v1）")
        for step in STEP_LABELS:
            if _refers_to(cfg, cfg.steps.get(step, ""), target):
                missing = _missing_capabilities(step, replacement_target)
                if missing:
                    raise ConfigError(
                        f"替代者「{replacement_value}」不具备步骤「{STEP_LABELS[step].split('（')[0]}」"
                        f"需要的能力：{', '.join(missing)}"
                    )
        if _refers_to(cfg, cfg.asr.llm_profile, target) and not replacement_target.can_transcribe_audio:
            raise ConfigError(f"替代者「{replacement_value}」不支持音频输入，不能接替大模型转写")
        for course in courses:
            spec = (getattr(course, "asr", None) or "").strip()
            if spec.startswith("llm:"):
                arg = spec.split(":", 1)[1]
                if _refers_to(cfg, arg, target) and not replacement_target.can_transcribe_audio:
                    raise ConfigError(
                        f"替代者「{replacement_value}」不支持音频输入，"
                        f"不能接替课程「{course.name}」的大模型转写"
                    )

    # 1) 先在内存中完整构造候选 TOML 并严格预检（此时 .env / SQLite 都还没动）
    path = config_file(cfg)
    doc = tomlkit.parse(path.read_text(encoding="utf-8"))
    touched: set[tuple[str, ...]] = set()
    if replacement_value:
        steps_table = doc.get("steps")
        for step in STEP_LABELS:
            # DEFAULT_STEPS 隐式指向被删目标的步骤也要显式写进 [steps]，否则删盘后仍会解析回默认值
            if _refers_to(cfg, cfg.steps.get(step, ""), target):
                if steps_table is None:
                    steps_table = tomlkit.table()
                    doc["steps"] = steps_table
                steps_table[step] = replacement_ref
                touched.add(("steps",))
        asr_table = doc.get("asr")
        if (asr_table is not None and "llm_profile" in asr_table
                and _refers_to(cfg, str(asr_table["llm_profile"]), target)):
            asr_table["llm_profile"] = replacement_ref
            touched.add(("asr",))
        models_table = doc.get("models")
        if models_table is not None:
            for mname in list(models_table):
                if isinstance(target, ModelProfile) and mname == target.name:
                    continue
                profile_table = models_table[mname]
                options = profile_table.get("options") if hasattr(profile_table, "get") else None
                if (options is not None and "fallback" in options
                        and _refers_to(cfg, str(options["fallback"]), target)):
                    # 替代者恰好就是这个档案自身时，删掉它的 fallback，避免改成指向自己
                    if isinstance(replacement_target, ModelProfile) and mname == replacement_target.name:
                        options.pop("fallback", None)
                    else:
                        options["fallback"] = replacement_ref
                    touched.add(("models", str(mname)))
        harnesses_table = doc.get("harnesses")
        if harnesses_table is not None:
            for hname in list(harnesses_table):
                if isinstance(target, HarnessChannel) and hname == target.name:
                    continue
                if ("fallback" in harnesses_table[hname]
                        and _refers_to(cfg, str(harnesses_table[hname]["fallback"]), target)):
                    if isinstance(replacement_target, HarnessChannel) and hname == replacement_target.name:
                        harnesses_table[hname].pop("fallback", None)
                    else:
                        harnesses_table[hname]["fallback"] = replacement_ref
                    touched.add(("harnesses", str(hname)))

    if isinstance(target, HarnessChannel):
        if name in (doc.get("harnesses") or {}):
            _delete_table_with_comments(doc, ("harnesses", name))
            touched.add(("harnesses", name))
        models_table = doc.get("models")
        raw_model = models_table[name] if models_table is not None and name in models_table else None
        # 只有原始 [models.x] 明确是旧格式 adapter="harness" 才连带删除；同名 API 档案保留
        if isinstance(raw_model, Mapping) and str(raw_model.get("adapter") or "") == "harness":
            _delete_table_with_comments(doc, ("models", name))
            touched.add(("models", name))
    else:
        if name in (doc.get("models") or {}):
            _delete_table_with_comments(doc, ("models", name))
            touched.add(("models", name))

    _preflight_document(cfg, doc, touched)

    # 2) 预检通过后才改 SQLite 课程转写引用；保存失败时回滚已改的课程
    course_updates: list[tuple[Any, str]] = []
    for course in courses:
        spec = (getattr(course, "asr", None) or "").strip()
        if spec.startswith("llm:"):
            arg = spec.split(":", 1)[1]
            if _refers_to(cfg, arg, target):
                course_updates.append((course.id, spec))
    applied: list[tuple[Any, str]] = []
    try:
        for course_id, old_spec in course_updates:
            library.update_course(course_id, asr=f"llm:{replacement_ref}")
            applied.append((course_id, old_spec))
        return _save_document(cfg, doc, touched)
    except Exception:
        for course_id, old_spec in reversed(applied):
            try:
                library.update_course(course_id, asr=old_spec)
            except Exception:
                pass
        raise


def _toml_subitem(container: Any, key: str) -> Any:
    """取出 tomlkit 容器里的子项并尽量保留注释。

    [models.a] 与 [models.b] 之间隔着其它表时，doc.get("models") 是 OutOfOrderTableProxy，
    它的 .value 是普通 dict、没有 item()；此时退化为读出后拷贝进新建的 tomlkit.table()。
    同一张表被拆成几段（例如 [models.x] 在 [steps] 前、[models.x.options] 在 [steps] 后）时，
    取出来的子项本身也是 OutOfOrderTableProxy，同样要拷贝成真正的表，否则后续改动不会写回文档。
    """
    value = getattr(container, "value", None)
    if value is not None and hasattr(value, "item"):
        return value.item(key)
    raw = container[key]
    if isinstance(raw, (tomlkit.items.Table, tomlkit.items.InlineTable, tomlkit.container.OutOfOrderTableProxy)):
        copied = tomlkit.table()
        for sub_key in list(raw.keys()):
            copied[sub_key] = _toml_subitem(raw, sub_key)
        return copied
    return raw


def _flatten_options_into(table: Any, options_item: Any) -> None:
    """把 [models.x.options] 的键（含独立的 # 注释行）拍平进父表，再删掉 options 子表。"""
    body = getattr(getattr(options_item, "value", None), "_body", None)
    target_body = getattr(getattr(table, "value", None), "_body", None)
    if isinstance(body, list) and isinstance(target_body, list):
        for key, item in body:
            target_body.append((key, item))
    else:
        for key in list(options_item.keys()):
            table[key] = _toml_subitem(options_item, key)
    if "options" in table:
        del table["options"]


def migrate_legacy_harnesses(cfg: AppConfig) -> tuple[AppConfig, list[str]]:
    """把旧 v0.5.x 的 [models.x] adapter="harness" 显式迁移为 [harnesses.x]（tomlkit 保留注释、原子替换）。"""
    names = sorted(name for name in cfg.legacy_harness_models)
    if not names:
        return cfg, []
    path = config_file(cfg)
    doc = tomlkit.parse(path.read_text(encoding="utf-8"))
    models_table = doc.get("models")
    harnesses_table = doc.get("harnesses")
    if models_table is None:
        raise ConfigError("config.toml 里没有 [models] 表，无法迁移")

    moved: list[str] = []
    for name in names:
        if name not in models_table:
            continue
        if harnesses_table is not None and name in harnesses_table:
            raise ConfigError(f"[harnesses.{name}] 已存在，无法迁移同名的旧档案「{name}」")
        table = _toml_subitem(models_table, name)
        options_item = table.get("options")

        del models_table[name]
        if harnesses_table is None:
            harnesses_table = tomlkit.table()
            doc["harnesses"] = harnesses_table
        harnesses_table[name] = table
        if "adapter" in table:
            del table["adapter"]
        for legacy_key in (
            "api_key_env", "base_url_env", "model_env", "base_url", "allow_empty_key",
            "price_in", "price_out", "price_cache_read",
        ):
            if legacy_key in table:
                del table[legacy_key]
        if options_item is not None:
            _flatten_options_into(table, options_item)
        moved.append(name)

    return _save_document(cfg, doc, {("harnesses", moved_name) for moved_name in moved}), moved


def set_steps(cfg: AppConfig, steps: dict[str, str]) -> AppConfig:
    """各步骤用哪个模型档案；新指定的档案必须存在并具备这一步需要的能力。

    未修改的步骤（提交值与当前值相同）原样保留，即使当前引用已不可用，也不会因保存其他步骤
    被连带拒绝或被静默改指（与设置页的不可用占位项配合）。
    """
    for step, name in steps.items():
        if step not in STEP_LABELS:
            raise ConfigError(f"未知的步骤：{step}")
        if cfg.steps.get(step) == name:
            continue
        cfg.profile_for_step(step, name)
    return update_config(cfg, {("steps", step): name for step, name in steps.items()})


def _table_for(cfg: AppConfig, target: ModelProfile | HarnessChannel) -> str:
    """目标在磁盘上所属的配置表名（models / harnesses）。

    旧 [models.x] adapter="harness" 尚未显式迁移时仍落在 [models]，写盘要写回原表，不能凭空造出 [harnesses.x]。
    """
    if isinstance(target, HarnessChannel) and target.name not in cfg.legacy_harness_models:
        return "harnesses"
    return "models"


# 旧 [models.x] adapter="harness" 里与 API 档案共用、直接写在表顶层的字段；
# 其余 Harness 专属字段（session_mode、max_concurrency、fallback_on_quota 等）历史位置在 options。
_LEGACY_HARNESS_TOP_LEVEL = frozenset({
    "model", "vision", "audio", "structured", "supports_effort",
    "max_context", "max_output", "tokens_per_char", "timeout_s",
})


def _harness_field_path(cfg: AppConfig, target: HarnessChannel, field: str) -> tuple[str, ...]:
    """Harness 字段在磁盘上的真实路径：旧格式写回 [models.x] / [models.x.options]，不新建遮蔽表。"""
    if target.name in cfg.legacy_harness_models:
        if field in _LEGACY_HARNESS_TOP_LEVEL:
            return ("models", target.name, field)
        return ("models", target.name, "options", field)
    return ("harnesses", target.name, field)


def _ref_for(cfg: AppConfig, name: str) -> str:
    """把目标引用写成规范形式：由解析后的对象生成（Harness 写 harness:<name>，API 同名占用写 model:<name>）。"""
    target = cfg.resolve_target(name)
    return cfg.ref_for_target(target)


def normalize_step_selection(steps: list[str] | None) -> list[str]:
    """把表单勾选的步骤键规范成 STEP_LABELS 顺序的已知步骤（去重，忽略未知键）。"""
    if not steps:
        return []
    wanted = {str(step).strip() for step in steps}
    return [step for step in STEP_LABELS if step in wanted]


def _requirement_reason(caps: tuple[str, ...]) -> str:
    labels = {"vision": "需要看图", "audio": "需要听音频"}
    return "、".join(labels.get(cap, f"需要 {cap}") for cap in caps)


def step_requirement_reason(step: str) -> str:
    """步骤能力要求的界面提示（例如 page_digest 需要看图）。"""
    from .config import STEP_REQUIREMENTS

    return _requirement_reason(STEP_REQUIREMENTS.get(step, ()))


def harness_preset_step_problem(kind: str, step: str) -> str | None:
    """按 Harness 预设能力检查某步骤能否使用；兼容返回 None，否则返回不可用原因。"""
    preset = harness_preset(kind)
    missing = _missing_capabilities(step, SimpleNamespace(**preset))
    if not missing:
        return None
    return _requirement_reason(tuple(missing))


def apply_single_model(
    cfg: AppConfig, name: str, *, include_asr: bool = False, steps: list[str] | None = None
) -> tuple[AppConfig, list[str], list[str]]:
    """单模型快速配置：把所选（默认全部）能力兼容的步骤切换到指定目标，保留 config.toml 注释。

    steps=None 保持旧行为（全部步骤）；传入列表时只处理勾选的步骤，不兼容的跳过。
    返回（新配置，已更新的步骤键列表，因能力不满足而跳过的步骤键列表）。
    """
    target = cfg.resolve_target(name)
    cfg.ensure_target_usable(target)  # 零/负预算等硬性不可用目标不允许一键套用
    if not target.is_configured:
        raise ConfigError(f"模型档案「{name}」还没有填写型号，无法一键套用")
    if isinstance(target, ModelProfile) and target.missing_base_url:
        raise ConfigError(f"模型档案「{name}」还没有填写接口地址（/v1），请先填写并保存")
    ref = cfg.ref_for_target(target)
    changes: dict[tuple[str, ...], Any] = {}
    applied: list[str] = []
    skipped: list[str] = []
    wanted_steps = list(STEP_LABELS) if steps is None else normalize_step_selection(steps)
    for step in wanted_steps:
        try:
            cfg.profile_for_step(step, name)
        except ConfigError:
            skipped.append(step)
            continue
        changes[("steps", step)] = ref
        applied.append(step)
    if include_asr and target.can_transcribe_audio:
        changes[("asr", "backend")] = "llm"
        changes[("asr", "llm_profile")] = ref
        if not target.audio:
            changes[(_table_for(cfg, target), target.name, "audio")] = True
    return update_config(cfg, changes), applied, skipped


def set_asr(cfg: AppConfig, values: dict[str, str]) -> AppConfig:
    """转写方案、本地模型的预设和型号、设备、模型位置、大模型转写用的档案。"""
    from .asr.funasr_backend import PRESETS
    from .asr.models import QWEN3_REPOS

    choices = {"backend": ASR_BACKENDS, "funasr_preset": PRESETS, "qwen3_size": QWEN3_REPOS}
    changes: dict[tuple[str, ...], Any] = {}
    for key, raw in values.items():
        value = clean_value(raw)
        if key in choices and value not in choices[key]:
            raise ConfigError(f"[asr] {key} 的取值不对：{value}")
        if key == "device" and not _DEVICE.match(value):
            raise ConfigError("设备只能是 auto、cpu 或 cuda:0 这样的写法")
        if key == "llm_profile":
            target = cfg.resolve_target(value)
            cfg.ensure_target_usable(target)  # 零/负预算等不可用目标不能设为转写档案
            if not target.can_transcribe_audio:
                raise ConfigError(f"模型档案「{value}」不支持音频输入，不能用来转写")
            if not target.audio:
                changes[(_table_for(cfg, target), target.name, "audio")] = True
            value = cfg.ref_for_target(target)
        if key not in (*choices, "device", "llm_profile", "model_dir"):
            raise ConfigError(f"不能在这里修改 [asr] {key}")
        changes[("asr", key)] = value
    return update_config(cfg, changes)


def set_general(cfg: AppConfig, digest_workers: int) -> AppConfig:
    if not 1 <= digest_workers <= MAX_DIGEST_WORKERS:
        raise ConfigError(f"逐页识别的并发数要在 1–{MAX_DIGEST_WORKERS} 之间")
    return update_config(cfg, {("materials", "digest_workers"): digest_workers})


def _validate_base_url(url: str) -> str:
    value = clean_value(url)
    if value and not re.match(r"^https?://[^\s/]+", value):
        raise ConfigError("接口地址要以 http:// 或 https:// 开头")
    return value


def harness_preset(kind: str) -> dict[str, Any]:
    """返回内置支持的本机 Harness 默认档案参数（定义在 llm/presets.py，C-6 整体搬过去）。"""
    try:
        return llm_presets.harness_preset(kind).as_dict()
    except KeyError:
        raise ConfigError(f"不支持的本机 Harness：{kind or '空'}") from None

def _next_profile_name(cfg: AppConfig, base: str) -> str:
    # 被隔离档案仍占用名字，避免新档案合并进坏表或覆盖同名声明
    existing = cfg._model_names | cfg._harness_names
    if base not in existing:
        return base
    index = 2
    while f"{base}_{index}" in existing:
        index += 1
    return f"{base}_{index}"


def add_harness_profile(
    cfg: AppConfig,
    kind: str,
    model: str = "",
    fallback: str = "",
    *,
    apply_steps: bool = False,
    steps: list[str] | None = None,
    command: str = "",
    args: list[str] | None = None,
) -> tuple[AppConfig, str]:
    """往 config.toml 原子添加一个本机 Harness 渠道（写入 [harnesses.<name>]，保留注释，重名自动加序号）。

    返回（新配置，渠道名）。custom-acp 必须填 command。
    steps 传入勾选清单（不兼容的步骤跳过）；未传时兼容旧的 apply_steps=1（extract + qa）。
    """
    preset = harness_preset(kind)
    chosen_model = clean_value(model) or str(preset["default_model"])
    chosen_fallback = clean_value(fallback)
    chosen_command = clean_value(command)
    if kind == "custom-acp" and not chosen_command:
        raise ConfigError("自定义 ACP 需要填写 command（可执行文件或命令）")
    if chosen_command.lower().endswith(".ps1"):
        raise ConfigError("command 不支持 .ps1，请改填 .exe 或 .cmd")
    if args is not None and not isinstance(args, list):
        raise ConfigError("args 必须是列表")
    chosen_args = list(args or [])
    if chosen_fallback:
        target = cfg.resolve_target(chosen_fallback)
        if not target.is_configured:
            raise ConfigError(f"备用档案「{chosen_fallback}」不存在或还没有填写型号")
    audio_cap = bool(preset["audio"])
    if kind == "antigravity" and "claude" in chosen_model.lower():
        audio_cap = False
    name = _next_profile_name(cfg, str(preset["base_name"]))
    changes: dict[tuple[str, ...], Any] = {
        ("harnesses", name, "harness"): kind,
        ("harnesses", name, "model"): chosen_model,
        ("harnesses", name, "vision"): preset["vision"],
        ("harnesses", name, "audio"): audio_cap,
        ("harnesses", name, "structured"): preset["structured"],
        ("harnesses", name, "supports_effort"): preset["supports_effort"],
        ("harnesses", name, "max_context"): preset["max_context"],
        ("harnesses", name, "max_output"): preset["max_output"],
        ("harnesses", name, "tokens_per_char"): preset["tokens_per_char"],
        ("harnesses", name, "session_mode"): preset["session_mode"],
        ("harnesses", name, "workspace_access"): preset["workspace_access"],
        ("harnesses", name, "fallback_on_quota"): True,
        ("harnesses", name, "cleanup_conversation"): preset.get("cleanup_conversation", True),
        ("harnesses", name, "max_concurrency"): 2,
    }
    if chosen_command:
        changes[("harnesses", name, "command")] = chosen_command
    if chosen_args:
        changes[("harnesses", name, "args")] = chosen_args
    if chosen_fallback:
        changes[("harnesses", name, "fallback")] = chosen_fallback
    if steps is not None:
        chosen_steps = normalize_step_selection(steps)
    elif apply_steps:
        chosen_steps = ["extract", "qa"]
    else:
        chosen_steps = []
    for step in chosen_steps:
        if harness_preset_step_problem(kind, step) is None:
            changes[("steps", step)] = f"harness:{name}"
    return update_config(cfg, changes), name


def add_api_profile(
    cfg: AppConfig,
    name: str,
    adapter: str,
    model: str,
    base_url: str = "",
    api_key_env: str = "",
    *,
    vision: bool | None = None,
    audio: bool | None = None,
    structured: str | None = None,
    preset: str | None = None,
) -> AppConfig:
    """往 config.toml 原子添加一个 API / 中转站档案（写入 [models.<name>]，保留注释）。

    U-3/C-6：传 preset 时用 llm/presets.materialize() 展开预设；表单里显式的 adapter /
    structured / base_url / api_key_env / vision / audio 优先于预设值。预设字段只在这里一次性写入，
    TOML 不保存 preset 字段，加载时也从不读预设。
    structured 不传/留空且未用预设时不写这个键，由 ModelProfile 按 adapter 给缺省值（D14）。
    """
    name_value = clean_value(name)
    if not _API_NAME.fullmatch(name_value):
        raise ConfigError("档案名只能用字母、数字、下划线和连字符")
    if name_value in cfg._model_names or name_value in cfg._harness_names:
        raise ConfigError(f"档案名「{name_value}」已经存在")
    preset_obj = None
    if preset:
        try:
            preset_obj = llm_presets.api_preset(preset)
        except KeyError:
            raise ConfigError(f"未知的预设：{preset}") from None
    adapter_value = (adapter or "").strip() or (preset_obj.adapter if preset_obj is not None else "")
    if adapter_value not in _API_ADAPTERS:
        raise ConfigError(f"adapter 只能是 {'、'.join(_API_ADAPTERS)} 之一")
    explicit_key_env = clean_value(api_key_env)

    if preset_obj is not None:
        explicit_url = _validate_base_url(base_url)
        data: dict[str, Any] = {}
        try:
            data = llm_presets.materialize(
                preset_obj,
                name=name_value,
                base_url=explicit_url,
                api_key_env=explicit_key_env or None,
                cfg=cfg,
            )
        except ValueError as exc:
            raise ConfigError(str(exc)) from None
        # 表单显式选择的 adapter / structured 优先于预设；未选的字段由预设补全
        data["adapter"] = adapter_value
        explicit_structured = (structured or "").strip()
        if explicit_structured:
            structured_value = explicit_structured
        else:
            structured_value = str(data.get("structured") or preset_obj.structured)
        if structured_value and structured_value not in _STRUCTURED_MODES:
            raise ConfigError(f"structured 只能是 {'、'.join(_STRUCTURED_MODES)} 之一")
        data["structured"] = structured_value
        if vision is not None:
            data["vision"] = bool(vision)
        if audio is not None:
            data["audio"] = bool(audio)
        else:
            data["audio"] = bool(data.get("audio", False))
        if data.get("audio") and adapter_value == "anthropic":
            raise ConfigError("Anthropic 接口不能发送音频，请取消勾选「支持听音频」")
        model_value = clean_value(model)
        data["model"] = model_value
        if data.get("api_key_env"):
            check_name(str(data["api_key_env"]))
        changes: dict[tuple[str, ...], Any] = {}
        for key, value in data.items():
            if key == "options" and isinstance(value, Mapping):
                for option_key, option_value in value.items():
                    changes[("models", name_value, "options", str(option_key))] = option_value
            elif key in {
                "model", "adapter", "base_url", "api_key_env", "structured", "vision", "audio",
                "supports_effort", "max_context", "max_output", "tokens_per_char", "timeout_s",
            }:
                changes[("models", name_value, key)] = value
        return update_config(cfg, changes)

    if adapter_value == "anthropic" and audio:
        # C-4：Anthropic 接口不能发送音频，建档时就拒绝（与 set_profile 的能力判定一致）
        raise ConfigError("Anthropic 接口不能发送音频，请取消勾选「支持听音频」")
    structured_value = (structured or "").strip()
    if structured_value and structured_value not in _STRUCTURED_MODES:
        raise ConfigError(f"structured 只能是 {'、'.join(_STRUCTURED_MODES)} 之一")
    model_value = clean_value(model)
    base_url_value = _validate_base_url(base_url)
    key_env = explicit_key_env
    if not key_env and not llm_presets.is_local_url(base_url_value):
        # U-3：变量名留空时统一由 suggest_api_key_env 推导（本机回环地址不生成变量名）
        key_env = suggest_api_key_env(cfg, name_value)
    if key_env:
        check_name(key_env)
    changes = {
        ("models", name_value, "adapter"): adapter_value,
        ("models", name_value, "model"): model_value,
        ("models", name_value, "vision"): bool(vision),
        ("models", name_value, "audio"): bool(audio),
        ("models", name_value, "base_url"): base_url_value or None,
        ("models", name_value, "api_key_env"): key_env or None,
    }
    if structured_value:
        changes[("models", name_value, "structured")] = structured_value
    return update_config(cfg, changes)


_ADVANCED_API_ALWAYS = (
    "structured", "vision", "supports_effort", "max_output", "max_context",
    "timeout_s", "fallback", "api_key_env",
)
_ADVANCED_HARNESS_ALWAYS = (
    "vision", "supports_effort", "max_output", "max_context", "timeout_s",
    "fallback_on_quota", "max_concurrency",
)


def advanced_field_names(target: ModelProfile | HarnessChannel) -> tuple[str, ...]:
    """U-5：该档案/渠道在页面上可编辑的高级字段（顺序即渲染顺序）。"""
    if isinstance(target, HarnessChannel):
        names: list[str] = []
        if target.harness_kind in ("claude-code", "codex"):
            names.append("structured")
        names.extend(_ADVANCED_HARNESS_ALWAYS)
        if target.supports_audio_transport:
            names.insert(1, "audio")
        return tuple(names)
    names = ["structured", "vision"]
    if target.supports_audio_transport:
        names.append("audio")
    if target.adapter == "openai_compat":
        # U-5/D22①：openai_compat 始终渲染 include_usage；stream 关闭时也保留字段，避免缺字段误写 False
        names.extend(["stream", "include_usage", "max_tokens_param"])
    if target.adapter == "anthropic":
        # C-16：Anthropic 中转拒绝 betas/fallbacks 时需能取消勾选 refusal_fallback
        names.append("refusal_fallback")
    names.extend(["supports_effort", "max_output", "max_context", "timeout_s", "fallback", "api_key_env"])
    return tuple(names)


def _parse_bool(value: Any, field: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return bool(value)
    text = str(value or "").strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("", "0", "false", "no", "off"):
        return False
    raise ConfigError(f"{field} 只能是开或关（收到：{value!r}）")


def _parse_int(value: Any, field: str) -> int:
    if isinstance(value, bool):
        raise ConfigError(f"{field} 必须是整数（收到：{value!r}）")
    if isinstance(value, int):
        return value
    text = str(value if value is not None else "").strip()
    if not re.fullmatch(r"[+-]?\d+", text):
        raise ConfigError(f"{field} 必须是整数（收到：{value!r}）")
    return int(text)


def _parse_float(value: Any, field: str) -> float:
    if isinstance(value, bool):
        raise ConfigError(f"{field} 必须是数字（收到：{value!r}）")
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        text = str(value if value is not None else "").strip()
        try:
            number = float(text)
        except ValueError:
            raise ConfigError(f"{field} 必须是数字（收到：{value!r}）") from None
    if not math.isfinite(number):
        raise ConfigError(f"{field} 必须是有限数字（收到：{value!r}）")
    return number


def _advanced_changes(
    cfg: AppConfig,
    target: ModelProfile | HarnessChannel,
    values: Mapping[str, Any],
) -> dict[tuple[str, ...], Any]:
    """U-5：表驱动解析高级字段，只返回与当前值不同的写入项；数值错误抛 ConfigError 并指出字段。"""
    if not isinstance(values, Mapping):
        raise ConfigError("高级字段必须是表（dict）")
    applicable = set(advanced_field_names(target))
    changes: dict[tuple[str, ...], Any] = {}
    is_harness = isinstance(target, HarnessChannel)
    name = target.name

    def path_for(field: str) -> tuple[str, ...]:
        if isinstance(target, HarnessChannel):
            return _harness_field_path(cfg, target, field)
        return ("models", name, field)

    for field, raw in values.items():
        if field not in applicable:
            continue
        if field == "structured":
            value = str(raw or "").strip()
            if value not in _STRUCTURED_MODES:
                raise ConfigError(f"structured 只能是 {'、'.join(_STRUCTURED_MODES)} 之一")
            if value != target.structured:
                changes[path_for("structured")] = value
        elif field in (
            "vision", "audio", "supports_effort", "fallback_on_quota",
            "stream", "include_usage", "refusal_fallback",
        ):
            value = _parse_bool(raw, field)
            if field in ("stream", "include_usage", "refusal_fallback"):
                default = False if field == "stream" else True
                current = bool(target.options.get(field, default))
                if value != current:
                    changes[("models", name, "options", field)] = value
            elif value != bool(getattr(target, field)):
                changes[path_for(field)] = value
        elif field in ("max_output", "max_context", "max_concurrency"):
            value = _parse_int(raw, field)
            if value != int(getattr(target, field)):
                changes[path_for(field)] = value
        elif field == "timeout_s":
            value = _parse_float(raw, field)
            if value != float(target.timeout_s):
                changes[path_for(field)] = value
        elif field == "max_tokens_param":
            value = str(raw or "").strip()
            if value not in ("max_tokens", "max_completion_tokens"):
                raise ConfigError("max_tokens_param 只能是 max_tokens 或 max_completion_tokens")
            current = str(target.options.get("max_tokens_param", "max_tokens"))
            if value != current:
                changes[("models", name, "options", "max_tokens_param")] = value
        elif field == "fallback":
            value = check_fallback_value(cfg, name, str(raw or ""), owner=target)
            current = (
                target.fallback if is_harness
                else str(target.options.get("fallback") or "")
            )
            if value != current:
                if is_harness:
                    changes[path_for("fallback")] = value or None
                else:
                    changes[("models", name, "options", "fallback")] = value or None
        elif field == "api_key_env":
            if is_harness or target.api_key_env:
                continue  # 已有变量名不在卡片上改名，避免旧密钥失联
            value = clean_value(str(raw or ""))
            if value:
                check_name(value)
                changes[("models", name, "api_key_env")] = value
    return changes


def set_target_fields(
    cfg: AppConfig,
    name: str,
    values: Mapping[str, Any],
    *,
    target: ModelProfile | HarnessChannel | None = None,
) -> AppConfig:
    """U-5：表驱动保存一个 API 档案或 Harness 渠道的高级字段（只写有变化的项，一次原子写入）。

    调用方未传 target 时按名称解析（同名 API/Harness 并存时请显式传目标对象）。
    数值范围、枚举、自指/成环由 update_config 里的 validate_strict 再校验一遍。
    """
    if target is None:
        if name in cfg.models:
            target = cfg.models[name]
        elif name in cfg.harnesses:
            target = cfg.harnesses[name]
        else:
            raise ConfigError(f"config.toml 里没有名为「{name}」的模型档案或 Harness 渠道")
    changes = _advanced_changes(cfg, target, values)
    if not changes:
        return cfg
    return update_config(cfg, changes)


def check_fallback_value(
    cfg: AppConfig, name: str, value: str, *, owner: ModelProfile | HarnessChannel | None = None,
) -> str:
    """C-5：校验备用档案引用（存在、已填型号、不能指向自己）；返回清理后的引用文本，空串表示清除。

    供 set_harness_channel 与之后的 API 档案 fallback 编辑共用；成环由 _save_document 的
    validate_strict 拒绝（写入时拒绝自指和成环）。owner 是正在编辑的目标对象，用于按命名空间
    判断自指（同名 API 与 Harness 是两个目标）。
    """
    text = clean_value(value)
    if not text:
        return ""
    owner_obj = owner
    if owner_obj is None:
        try:
            owner_obj = cfg.resolve_target(name)
        except ConfigError:
            owner_obj = None
    if owner_obj is not None and _refers_to(cfg, text, owner_obj):
        raise ConfigError("备用档案不能指向自己")
    target = cfg.resolve_target(text)
    if not target.is_configured:
        raise ConfigError(f"备用档案「{text}」不存在或还没有填写型号")
    return text


def set_harness_channel(
    cfg: AppConfig,
    name: str,
    model: str,
    *,
    audio: bool | None = None,
    session_mode: str | None = None,
    workspace_access: bool | None = None,
    isolate_user_config: bool | None = None,
    fallback: str | None = None,
    command: str | None = None,
    args: list[str] | None = None,
    advanced_values: Mapping[str, Any] | None = None,
) -> AppConfig:
    """保存 [harnesses.<name>] 的型号与会话/工作区/隔离设置；全部校验通过后才落盘。"""
    channel = cfg.channel(name)
    model_value = clean_value(model)

    def hpath(field: str) -> tuple[str, ...]:
        return _harness_field_path(cfg, channel, field)

    changes: dict[tuple[str, ...], Any] = {}
    if model_value != channel.model:
        changes[hpath("model")] = model_value
    if isolate_user_config is not None and bool(isolate_user_config) != bool(channel.isolate_user_config):
        changes[hpath("isolate_user_config")] = bool(isolate_user_config)
    if audio is not None and channel.supports_audio_transport:
        if bool(audio) != bool(channel.audio):
            changes[hpath("audio")] = bool(audio)
    elif channel.harness_kind == "antigravity":
        computed_audio = bool(model_value) and "claude" not in model_value.lower()
        if computed_audio != bool(channel.audio):
            changes[hpath("audio")] = computed_audio
    if session_mode is not None:
        mode = clean_value(session_mode)
        if mode not in ("persistent", "stateless"):
            raise ConfigError("session_mode 只能是 persistent 或 stateless")
        if mode != channel.session_mode:
            changes[hpath("session_mode")] = mode
    if workspace_access is not None and bool(workspace_access) != bool(channel.workspace_access):
        changes[hpath("workspace_access")] = bool(workspace_access)
    if fallback is not None:
        value = check_fallback_value(cfg, name, fallback, owner=channel)
        if value != (channel.fallback or ""):
            changes[hpath("fallback")] = value or None
    if command is not None or args is not None:
        if channel.harness_kind != "custom-acp":
            raise ConfigError("只有自定义 ACP 渠道可以修改 command / args")
    if command is not None:
        command_value = clean_value(command)
        if not command_value:
            raise ConfigError("自定义 ACP 需要填写 command（可执行文件或命令）")
        if command_value.lower().endswith(".ps1"):
            raise ConfigError("command 不支持 .ps1，请改填 .exe 或 .cmd")
        if command_value != channel.command:
            changes[hpath("command")] = command_value
    if args is not None:
        if not isinstance(args, list):
            raise ConfigError("args 必须是列表")
        cleaned_args = [clean_value(item) for item in args]
        if cleaned_args != list(channel.args):
            changes[hpath("args")] = cleaned_args
    if advanced_values is not None:
        changes.update(_advanced_changes(cfg, channel, advanced_values))
    if not changes:
        return cfg
    return update_config(cfg, changes)


def set_profile(
    cfg: AppConfig, name: str, model: str, url: str, *, audio: bool | None = None,
    api_key_env: str | None = None,
    advanced_values: Mapping[str, Any] | None = None,
) -> AppConfig:
    """同时保存 API / 中转站档案的型号、接口地址、密钥变量名与音频能力：全部校验通过后才落盘，避免半写入。

    api_key_env 只在需要补填变量名（档案原来没有）时传入；None 表示不改。
    本机 Harness 渠道（[harnesses]）走 set_harness_channel，不接受接口地址。
    """
    profile = cfg.profile(name)
    model_value = clean_value(model)
    url_value = _validate_base_url(url)
    key_env_value = clean_value(api_key_env) if api_key_env is not None else ""
    if key_env_value:
        check_name(key_env_value)
    if profile.model_env:
        check_name(profile.model_env)
    if profile.base_url_env:
        check_name(profile.base_url_env)
    toml_changes: dict[tuple[str, ...], Any] = {}
    env_writes: list[tuple[str, str]] = []
    if key_env_value and key_env_value != profile.api_key_env:
        toml_changes[("models", name, "api_key_env")] = key_env_value
    if profile.model_env:
        env_writes.append((profile.model_env, model_value))
        if not model_value:
            # C-11/D17：用户明确清空绑定环境变量的字段时，同时删掉 TOML 里的旧值，避免未设置时弹回
            toml_changes[("models", name, "model")] = None
    elif model_value != profile.model:
        toml_changes[("models", name, "model")] = model_value
    if profile.base_url_env:
        env_writes.append((profile.base_url_env, url_value))
        if not url_value:
            toml_changes[("models", name, "base_url")] = None
    elif url_value != (profile.base_url or ""):
        toml_changes[("models", name, "base_url")] = url_value or None
    if audio is not None and profile.supports_audio_transport:
        if bool(audio) != bool(profile.audio):
            toml_changes[("models", name, "audio")] = bool(audio)
    if advanced_values is not None:
        toml_changes.update(_advanced_changes(cfg, profile, advanced_values))
    if toml_changes:
        # 评审：先完整构造候选 TOML 并严格预检，再写 .env，避免 TOML 保存失败但环境变量已变
        _preflight_changes(cfg, toml_changes)
    env_state = _env_rollback_state(cfg, [env_name for env_name, _ in env_writes]) if env_writes else None
    try:
        for env_name, value in env_writes:
            set_env(cfg, env_name, value)
        if toml_changes:
            return update_config(cfg, toml_changes)
        return load_config(config_file(cfg))
    except Exception:
        # 跨存储（.env → TOML）失败时分别恢复 .env 原文件与进程环境原值
        if env_state is not None:
            _restore_env_rollback(cfg, env_state)
        raise


def set_profile_model(cfg: AppConfig, name: str, model: str) -> AppConfig:
    """型号：档案设置了 model_env 时写进 .env（优先于 config.toml），否则写进 config.toml。"""
    profile = cfg.profile(name)
    value = clean_value(model)
    if profile.model_env:
        # 清空时会同时删 TOML 旧值：先预检，成功后才改 .env
        if not value:
            _preflight_changes(cfg, {("models", name, "model"): None})
        state = _env_rollback_state(cfg, [profile.model_env])
        try:
            set_env(cfg, profile.model_env, value)
            # C-11/D17：明确清空时删掉 TOML 里的旧值
            if not value:
                return update_config(cfg, {("models", name, "model"): None})
            return load_config(config_file(cfg))
        except Exception:
            _restore_env_rollback(cfg, state)
            raise
    return update_config(cfg, {("models", name, "model"): value})


def set_profile_base_url(cfg: AppConfig, name: str, url: str) -> AppConfig:
    """接口地址：留空时按适配器默认行为处理（非 OpenAI 兼容档案需填写 /v1）。设了 base_url_env 写 .env，否则写 config.toml。"""
    profile = cfg.profile(name)
    value = _validate_base_url(url)
    if profile.base_url_env:
        if not value:
            _preflight_changes(cfg, {("models", name, "base_url"): None})
        state = _env_rollback_state(cfg, [profile.base_url_env])
        try:
            set_env(cfg, profile.base_url_env, value)
            if not value:
                return update_config(cfg, {("models", name, "base_url"): None})
            return load_config(config_file(cfg))
        except Exception:
            _restore_env_rollback(cfg, state)
            raise
    return update_config(cfg, {("models", name, "base_url"): value or None})


GEMINI_ACCESS_MODES = {
    "relay": {"adapter": "openai_compat", "structured": "json_object"},  # 中转站：OpenAI 兼容 /v1
    "official": {"adapter": "gemini", "structured": "native"},  # Google 官方直连：原生 /v1beta
}


def is_gemini_profile(profile: ModelProfile | HarnessChannel) -> bool:
    """是不是 Gemini 类 API 档案（名称/型号/地址里带 gemini 或 googleapis，或已经在用原生适配器）。"""
    if isinstance(profile, HarnessChannel):
        return False
    text = " ".join((profile.name, profile.model, profile.base_url or "")).lower()
    return profile.adapter == "gemini" or "gemini" in text or "googleapis.com" in text


def _options_insert_stream(options: Any) -> None:
    """在 options 表开头插入默认 stream=true；插在表尾的注释（属于下一个表）之前。"""
    stream = tomlkit.item(True)
    stream.comment("流式请求：中转站前面有 Cloudflare 时，长请求不会因 120 秒等待上限返回 524")
    if isinstance(options, tomlkit.items.InlineTable):
        options["stream"] = stream
        return
    body = getattr(getattr(options, "value", None), "_body", None)
    if isinstance(body, list):
        body[:] = [(key, value) for key, value in body if not (key is None and type(value).__name__ == "Null")]
        body.insert(0, (tomlkit.key("stream"), stream))
        return
    options["stream"] = stream


def set_gemini_access(cfg: AppConfig, name: str, mode: str) -> tuple[AppConfig, str]:
    """切换 Gemini 类档案的接入方式，保留 config.toml 的注释和顺序。

    - relay：adapter=openai_compat、structured=json_object；只在 options 里没有 stream 时补
      stream=true（带示例注释），用户自己设置的 stream 值不覆盖；
    - official：adapter=gemini、structured=native；只删中转站默认的 options.stream=true，
      stream=false 的用户设置保留。options 表和其中被注释掉的自定义项都不删除；
      同时删掉档案的 base_url 和 base_url_env 两个键（解除地址绑定，否则 genai SDK 会在
      /v1 中转地址后面再拼 v1beta）；.env 里的值不动，因为它可能被别的档案共用；
    - 已经是目标 adapter 且 structured 也一致时直接返回，不写盘（重复点“切换”是幂等的）。
    其他档案和 config.example.toml 的默认值都不动。

    返回（新配置，被清除的旧地址）；没有清除地址时旧地址为空串。
    """
    if mode not in GEMINI_ACCESS_MODES:
        raise ConfigError("接入方式只能是 relay（中转站）或 official（Google 官方直连）")
    profile = cfg.profile(name)
    if not is_gemini_profile(profile):
        raise ConfigError(f"「{name}」不是 Gemini 类档案，不能切换接入方式")
    values = GEMINI_ACCESS_MODES[mode]
    has_address = bool((profile.base_url or "").strip() or (profile.base_url_env or "").strip())
    if profile.adapter == values["adapter"] and profile.structured == values["structured"]:
        if mode == "relay" or not has_address:
            return cfg, ""  # 已经是这个接入方式：不覆盖用户选项
    old_url = (profile.resolved_base_url() or "").strip()
    path = config_file(cfg)
    doc = tomlkit.parse(path.read_text(encoding="utf-8"))
    models = doc.get("models")
    table = models.get(name) if models is not None else None
    if table is None:
        raise ConfigError(f"config.toml 里没有 [models.{name}]")
    table["adapter"] = values["adapter"]
    table["structured"] = values["structured"]
    options = table.get("options")
    if mode == "official":
        if options is not None:
            stream = options.get("stream")
            if stream is not None and bool(getattr(stream, "value", stream)):
                options.pop("stream", None)
        table.pop("base_url", None)
        table.pop("base_url_env", None)
        # 空的 [models.gemini.options] 也保留：里面可能有用户写的注释或被注释掉的备用项
    elif options is None or options.get("stream") is None:
        if options is None:
            options = tomlkit.table()
            table["options"] = options
        _options_insert_stream(options)
    return _save_document(cfg, doc, {("models", name)}), old_url


# ---------- .env 与密钥 ----------


def env_file(cfg: AppConfig) -> Path:
    return cfg.root / ".env"


def _snapshot_env_file(cfg: AppConfig) -> bytes | None:
    path = env_file(cfg)
    return path.read_bytes() if path.is_file() else None


def _restore_env_file(cfg: AppConfig, snapshot: bytes | None) -> None:
    """把 .env 恢复到快照原状：原先不存在则删除，不留下空行/空项。"""
    path = env_file(cfg)
    if snapshot is None:
        path.unlink(missing_ok=True)
        return
    fd, temp = tempfile.mkstemp(prefix=".env-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(snapshot)
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def _env_rollback_state(cfg: AppConfig, names: list[str]) -> tuple[bytes | None, dict[str, str | None]]:
    """分别保存 .env 文件原状态与进程环境原状态（None 表示原先不存在该键）。"""
    return _snapshot_env_file(cfg), {name: os.environ.get(name) for name in names}


def _restore_env_rollback(cfg: AppConfig, state: tuple[bytes | None, dict[str, str | None]]) -> None:
    snapshot, process_values = state
    try:
        _restore_env_file(cfg, snapshot)
    finally:
        for name, value in process_values.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def set_env(cfg: AppConfig, name: str, value: str) -> None:
    """修改 .env 里的一项（没有就追加；值为空表示清空），其余行原样保留，并同步当前进程的环境变量。"""
    check_name(name)
    value = clean_value(value)
    path = env_file(cfg)
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    pattern = re.compile(rf"^\s*(?:export\s+)?{re.escape(name)}\s*=")
    matches = [index for index, line in enumerate(lines) if pattern.match(line)]
    line = f"{name}={_quoted(value)}"
    if matches:  # 改第一行，重复的其余几行去掉
        first = matches[0]
        lines = [line if index == first else text for index, text in enumerate(lines) if index not in matches[1:]]
    else:
        lines.append(line)
    # 原子替换 .env，避免写入中断或并发读取看到半截内容
    fd, temp = tempfile.mkstemp(prefix=".env-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as file:
            file.write("\n".join(lines) + "\n")
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)
    if value:
        os.environ[name] = value
    else:
        os.environ.pop(name, None)


def _quoted(value: str) -> str:
    """含空格、#、引号时按 python-dotenv 的规则加双引号，否则原样写。"""
    if not _NEEDS_QUOTES.search(value):
        return value
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def key_names(cfg: AppConfig) -> list[str]:
    # 被隔离/无效档案声明过的密钥变量名也占位，避免新建档案重名覆盖旧值
    return sorted(
        {profile.api_key_env for profile in cfg.models.values() if profile.api_key_env}
        | set(cfg.reserved_api_key_envs)
    )


def suggest_api_key_env(cfg: AppConfig, name: str, preferred: str = "") -> str:
    """推导一个还没被其他档案使用的密钥变量名（U-2、U-3、C-6 共用，只保留这一个推导函数）。

    preferred（预设的变量名，如 DEEPSEEK_API_KEY）优先；否则取「档案名转大写 + _API_KEY」，
    - 换成 _，首字符不是字母时加前缀 LEC_。与已有档案重名时加 _2、_3，总长截断到 64 字
    （截名称部分、保留后缀）。用户手填已有变量名时视为有意共用，不走这里。
    """
    def clean(value: str) -> str:
        return re.sub(r"[^A-Za-z0-9_]", "_", value.strip()).upper()

    base = clean(preferred) if preferred.strip() else f"{clean(name)}_API_KEY"
    if not base:
        base = "LEC_API_KEY"
    if not base[0].isalpha():
        base = f"LEC_{base}"
    if len(base) < 2:  # credentials.is_valid_name 要求至少 2 位
        base += "_API_KEY"
    base = base[:64]
    used = set(key_names(cfg))
    if base not in used:
        return base
    index = 2
    while True:
        suffix = f"_{index}"
        candidate = base[: 64 - len(suffix)] + suffix
        if candidate not in used:
            return candidate
        index += 1


def env_keys(cfg: AppConfig) -> list[str]:
    """.env 里填了值的密钥（只返回变量名）。"""
    values = dotenv_values(env_file(cfg)) if env_file(cfg).is_file() else {}
    return [name for name in key_names(cfg) if (values.get(name) or "").strip()]


def save_key(cfg: AppConfig, name: str, value: str) -> None:
    """密钥存进凭据管理器；.env 里同名的旧值清空。"""
    if name not in key_names(cfg):
        raise ConfigError(f"没有哪个模型档案使用密钥 {name}")
    set_secret(name, value)
    if name in env_keys(cfg):
        set_env(cfg, name, "")


def move_env_keys(cfg: AppConfig) -> list[str]:
    """把 .env 里各档案的密钥移到凭据管理器，返回移了哪些（变量名）。由使用者在设置页点击执行。"""
    values = dotenv_values(env_file(cfg))
    moved = []
    for name in env_keys(cfg):
        set_secret(name, str(values[name]))
        set_env(cfg, name, "")
        moved.append(name)
    return moved
