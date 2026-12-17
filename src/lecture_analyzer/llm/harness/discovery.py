"""本机 Harness 可执行文件发现与 Windows npm shim 解析。

发现顺序（严格执行，避免静默误命中其他安装）：
1. 档案显式配置的 options.command（配置了但找不到时直接返回 None，不静默回退）；
2. 当前进程 PATH（shutil.which）；命中 npm .cmd shim 时自动改写为包内原生 .exe；
3. 少量已实测验证的本机安装位置（~/.local/bin、%LOCALAPPDATA%\\agy\\bin、WindowsApps Codex、
   %APPDATA%\\npm 与 fnm node-versions）。

发现结果按 (harness, command) 在进程内缓存，确保 ModelProfile.has_usable_auth 毫秒级离线返回。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

_VERSION_TOKEN = re.compile(r"\d+|\D+")


@dataclass(frozen=True)
class ResolvedCommand:
    """解析后的本机 CLI 启动信息。"""

    executable: Path
    runner: tuple[str, ...]  # 直接启动时的命令前缀，通常为 (str(executable),)
    is_batch: bool = False  # True 表示 .cmd / .bat，在 Windows 上需经 cmd.exe 包装

    @property
    def filename(self) -> str:
        """只返回可执行文件名，供界面和诊断报告展示（不含用户主目录与用户名）。"""
        return self.executable.name


@dataclass(frozen=True)
class HarnessSpec:
    """单种本机 Harness 的元数据与安装目录表。"""

    kind: str
    display_name: str
    command_name: str
    login_hint: str
    official_host: str
    windows_roots: tuple[str, ...]
    posix_roots: tuple[str, ...] = ("~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin")
    shim_rewriter: Callable[[Path], ResolvedCommand | None] | None = None


def _is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _rewrite_claude_shim(candidate: Path) -> ResolvedCommand | None:
    """Windows npm 安装的 claude.cmd 旁边自带原生 claude.exe，直接执行可绕开 cmd.exe。"""
    if candidate.suffix.lower() not in (".cmd", ".bat"):
        return None
    native = candidate.parent / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
    if _is_file(native):
        return ResolvedCommand(native, (str(native),))
    return None


def _rewrite_codex_shim(candidate: Path) -> ResolvedCommand | None:
    """Windows npm/fnm 安装的 codex.cmd 指向 @openai/codex 平台包里的原生 codex.exe。"""
    if candidate.suffix.lower() not in (".cmd", ".bat"):
        return None
    base = candidate.parent / "node_modules"
    packages = (
        ("@openai", "codex-win32-x64", "x86_64-pc-windows-msvc"),
        ("@openai", "codex-win32-arm64", "aarch64-pc-windows-msvc"),
    )
    for scope, pkg, triple in packages:
        for root in (base / "@openai" / "codex" / "node_modules", base):
            for subdir in ("codex", "bin"):
                native = root / scope / pkg / "vendor" / triple / subdir / "codex.exe"
                if _is_file(native):
                    return ResolvedCommand(native, (str(native),))
    return None


# Node 全局命令行常见的 Windows 安装位置（桌面端用 pythonw 启动、不跑 shell profile 时靠这里兜底发现）
_NODE_WINDOWS_ROOTS: tuple[str, ...] = (
    "${APPDATA}/npm",
    "<fnm>",
    "${VOLTA_HOME}/bin",
    "${LOCALAPPDATA}/Volta/bin",
    "${NVM_SYMLINK}",
    "${LOCALAPPDATA}/pnpm",
)

HARNESS_SPECS: dict[str, HarnessSpec] = {
    "claude-code": HarnessSpec(
        kind="claude-code",
        display_name="Claude Code",
        command_name="claude",
        login_hint="claude auth login",
        official_host="anthropic.com（本机 Claude Code 直连）",
        windows_roots=("~/.local/bin", *_NODE_WINDOWS_ROOTS),
        shim_rewriter=_rewrite_claude_shim,
    ),
    "antigravity": HarnessSpec(
        kind="antigravity",
        display_name="Antigravity",
        command_name="agy",
        login_hint="agy",
        official_host="googleapis.com（本机 Antigravity 直连）",
        windows_roots=("${LOCALAPPDATA}/agy/bin", "~/.local/bin", *_NODE_WINDOWS_ROOTS),
    ),
    "codex": HarnessSpec(
        kind="codex",
        display_name="Codex",
        command_name="codex",
        login_hint="codex login",
        official_host="openai.com（本机 Codex 直连）",
        windows_roots=("<windowsapps:OpenAI.Codex_>", *_NODE_WINDOWS_ROOTS, "~/.local/bin"),
        shim_rewriter=_rewrite_codex_shim,
    ),
    "deepseek-harness": HarnessSpec(
        kind="deepseek-harness",
        display_name="DeepSeek Harness",
        command_name="dsh",
        login_hint="dsh",
        official_host="deepseek.com（本机 DeepSeek Harness 直连）",
        windows_roots=("~/.dsh/bin", *_NODE_WINDOWS_ROOTS),
        posix_roots=("~/.dsh/bin", "~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin"),
    ),
    "custom-acp": HarnessSpec(
        kind="custom-acp",
        display_name="自定义 ACP",
        command_name="acp",
        login_hint="自定义命令（请先在终端完成该工具登录）",
        official_host="自定义 ACP 服务",
        windows_roots=(),
        posix_roots=(),
    ),
}

_CACHE_LOCK = threading.Lock()
_CACHE: dict[tuple[str, str], ResolvedCommand] = {}  # 只缓存找到的结果；「未找到」不缓存，装好 CLI 后刷新页面就能看到
_VERSION_LOCK = threading.Lock()
_VERSION_CACHE: dict[tuple[str, int], str] = {}


def clear_discovery_cache() -> None:
    """清空可执行文件发现与版本探测缓存（设置页「刷新本机 CLI 检测」和单元测试用）。"""
    with _CACHE_LOCK:
        _CACHE.clear()
    with _VERSION_LOCK:
        _VERSION_CACHE.clear()


def probe_harness_version(
    resolved: ResolvedCommand,
    env: Mapping[str, str] | None = None,
    *,
    timeout_s: float = 5.0,
) -> str:
    """安全探测本机 Harness CLI 版本号（--version），按路径与 mtime 缓存；失败返回空串，绝不外泄路径。"""
    try:
        mtime_ns = resolved.executable.stat().st_mtime_ns
    except OSError:
        mtime_ns = 0
    cache_key = (str(resolved.executable), mtime_ns)
    with _VERSION_LOCK:
        if cache_key in _VERSION_CACHE:
            return _VERSION_CACHE[cache_key]

    from .process import build_clean_env, run_cli_process

    version = ""
    try:
        work_dir = resolved.executable.parent
        proc = run_cli_process(
            resolved,
            ["--version"],
            cwd=work_dir if work_dir.is_dir() else Path.cwd(),
            env=dict(env) if env is not None else build_clean_env(),
            timeout_s=timeout_s,
        )
        if proc.returncode == 0:
            for line in (proc.stdout or proc.stderr or "").splitlines():
                compact = " ".join(line.split()).strip()
                if compact:
                    version = compact[:120]
                    break
    except (OSError, subprocess.SubprocessError):
        version = ""

    with _VERSION_LOCK:
        _VERSION_CACHE[cache_key] = version
    return version


def get_harness_spec(kind: str) -> HarnessSpec | None:
    return HARNESS_SPECS.get((kind or "").strip().lower())


def supported_harnesses() -> tuple[str, ...]:
    return tuple(HARNESS_SPECS)


def _version_sort_key(name: str) -> tuple[tuple[int, int | str], ...]:
    """按版本号数字感知倒序排列 fnm 版本目录。"""
    parts: list[tuple[int, int | str]] = []
    for token in _VERSION_TOKEN.findall(name):
        parts.append((0, int(token)) if token.isdigit() else (1, token.lower()))
    return tuple(parts)


def _find_windowsapps_codex(prefix: str) -> list[Path]:
    """从当前用户 AppModel 注册表读取微软商店版 Codex 的原生 codex.exe（毫秒级，不启子进程）。"""
    if os.name != "nt":
        return []
    import winreg

    reg_path = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
    matches: list[tuple[str, Path]] = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_path) as root:
            index = 0
            while True:
                try:
                    subkey_name = winreg.EnumKey(root, index)
                except OSError:
                    break
                index += 1
                if not subkey_name.startswith(prefix):
                    continue
                try:
                    with winreg.OpenKey(root, subkey_name) as sub:
                        folder, _ = winreg.QueryValueEx(sub, "PackageRootFolder")
                except OSError:
                    continue
                candidate = Path(str(folder)) / "app" / "resources" / "codex.exe"
                if _is_file(candidate):
                    matches.append((subkey_name, candidate))
    except OSError:
        return []
    matches.sort(key=lambda item: _version_sort_key(item[0]), reverse=True)
    return [path for _, path in matches]


def _fnm_directories(env: dict[str, str]) -> list[Path]:
    """返回 fnm 已安装的 Node 版本根目录（最新版本优先），桌面端脱离 shell profile 时也能找到全局 CLI。"""
    fnm_dir = env.get("FNM_DIR", "").strip()
    roots = [Path(fnm_dir) / "node-versions"] if fnm_dir else []
    appdata = env.get("APPDATA", "").strip()
    if appdata:
        roots.append(Path(appdata) / "fnm" / "node-versions")
    seen: set[Path] = set()
    dirs: list[Path] = []
    for root in roots:
        if root in seen or not root.is_dir():
            continue
        seen.add(root)
        try:
            versions = sorted((p for p in root.iterdir() if p.is_dir()),
                              key=lambda p: _version_sort_key(p.name), reverse=True)
        except OSError:
            continue
        for version_dir in versions:
            install = version_dir / "installation"
            if install.is_dir():
                dirs.append(install)
    return dirs


def _expand_root(template: str, env: dict[str, str]) -> Path | None:
    home = str(Path.home())
    text = template
    if text.startswith("~/") or text == "~":
        text = home + text[1:]
    for var in ("APPDATA", "LOCALAPPDATA", "USERPROFILE", "VOLTA_HOME", "NVM_SYMLINK"):
        token = f"${{{var}}}"
        if token in text:
            val = env.get(var, "").strip()
            if not val:
                return None
            text = text.replace(token, val)
    return Path(text)


def _is_copilot_shim(path: Path) -> bool:
    """VS Code 的 copilot-shim\\copilot.exe 只是未装 CLI 时的安装引导桩，不是真正的 Copilot ACP，发现时必须过滤。

    两个特征都过滤：路径里带 copilot-shim 目录；或者位于 VS Code 安装目录下的 copilot.exe（路径含 vs code 字样）。
    注意 path.parts 里的元素是完整文件名 "copilot.exe"，精确匹配 "copilot" 永远不命中，这里按文件名判断。
    """
    parts = [part.casefold() for part in path.parts]
    if "copilot-shim" in parts:
        return True
    lowered = str(path).casefold()
    return path.name.casefold() == "copilot.exe" and "vs code" in lowered


def _to_resolved(path: Path, spec: HarnessSpec) -> ResolvedCommand | None:
    """将命中的路径转为可运行命令：拒绝裸 .ps1 与 Copilot 引导桩，优先将 npm .cmd 改写为原生 .exe。"""
    if not _is_file(path):
        return None
    suffix = path.suffix.lower()
    if suffix == ".ps1":
        return None
    if _is_copilot_shim(path):
        return None
    if os.name == "nt" and spec.shim_rewriter is not None and suffix in (".cmd", ".bat"):
        rewritten = spec.shim_rewriter(path)
        if rewritten is not None:
            return rewritten
    is_batch = os.name == "nt" and suffix in (".cmd", ".bat")
    return ResolvedCommand(path, (str(path),), is_batch=is_batch)


def _probe_in_dir(directory: Path, command_name: str, spec: HarnessSpec) -> ResolvedCommand | None:
    exts = (".exe", ".cmd", ".bat") if os.name == "nt" else ("",)
    for ext in exts:
        resolved = _to_resolved(directory / f"{command_name}{ext}", spec)
        if resolved is not None:
            return resolved
    return None


def _resolve_explicit(command: str, spec: HarnessSpec) -> ResolvedCommand | None:
    """解析用户显式指定的 options.command；找不到时绝不静默回退到其他安装。"""
    path = Path(command).expanduser()
    if path.is_absolute() or "/" in command or "\\" in command:
        return _to_resolved(path, spec)
    found = shutil.which(command)
    return _to_resolved(Path(found), spec) if found else None


def resolve_harness_command(kind: str, explicit_command: str = "", *, use_cache: bool = True) -> ResolvedCommand | None:
    """按表驱动规则查找指定 Harness 的本机可执行文件。"""
    spec = get_harness_spec(kind)
    if spec is None:
        return None
    cmd = (explicit_command or "").strip()
    cache_key = (spec.kind, cmd)
    if use_cache:
        with _CACHE_LOCK:
            if cache_key in _CACHE:
                return _CACHE[cache_key]

    result = _discover_uncached(spec, cmd)
    if use_cache and result is not None:
        with _CACHE_LOCK:
            _CACHE[cache_key] = result
    return result


def _discover_uncached(spec: HarnessSpec, explicit_command: str) -> ResolvedCommand | None:
    if explicit_command:
        return _resolve_explicit(explicit_command, spec)
    # custom-acp 没有内置命令名：没填 command 时不做任何 PATH / 目录搜索，交给 check() 提示用户填写
    if spec.kind == "custom-acp":
        return None

    found = shutil.which(spec.command_name)
    if found:
        resolved = _to_resolved(Path(found), spec)
        if resolved is not None:
            return resolved

    env = {k.upper(): v for k, v in os.environ.items()}
    roots = spec.windows_roots if os.name == "nt" else spec.posix_roots
    for entry in roots:
        if entry.startswith("<windowsapps:") and entry.endswith(">"):
            prefix = entry[len("<windowsapps:") : -1]
            for exe in _find_windowsapps_codex(prefix):
                return ResolvedCommand(exe, (str(exe),))
            continue
        if entry == "<fnm>":
            for directory in _fnm_directories(env):
                resolved = _probe_in_dir(directory, spec.command_name, spec)
                if resolved is not None:
                    return resolved
            continue
        directory = _expand_root(entry, env)
        if directory is None:
            continue
        resolved = _probe_in_dir(directory, spec.command_name, spec)
        if resolved is not None:
            return resolved
    return None
