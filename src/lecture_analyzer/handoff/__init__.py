"""把一门课交给本机 AI（Claude Code / Antigravity，或 CodexHost 里的任意 harness）整理，再把成品收回书库。

流程：导出交接包（package.py）→ 拉起对应 harness 的窗口或会话（runners.py、codexhost.py）→ 用户在那边看过程、
提意见 → 代理运行交接包里的「入库.cmd」→ 核对出处和强考试提示（document.py、check.py）→ 入库（importer.py、
store.py）→ 打开课程书架的结果页（shelf.py）。

设计说明、查因记录和核对办法的边界见 docs/HANDOFF.md。
"""
