"""第三轮第 1 批 B1-5 测试：本地 ASR 进度回调、任务页耗时与失败日志查看、任务状态筛选、课程页费用账单与 lec cost 合计行。"""

from __future__ import annotations

import re
from pathlib import Path

from rich.console import Console
from typer.testing import CliRunner

from lecture_analyzer import cli, cli_common, cli_materials
from lecture_analyzer.asr import funasr_backend, qwen3_backend
from lecture_analyzer.cli import app
from lecture_analyzer.job_runner import log_path
from lecture_analyzer.jobs import JobStore
from lecture_analyzer.library import Library
from lecture_analyzer.llm import Usage
from lecture_analyzer.web.views import format_elapsed, read_job_log_tail

from .conftest import make_profile
from .test_pipeline_run import _run
from .test_web_analysis import _client


def test_b1_5_qwen3_backend_reports_batch_progress(tmp_path: Path, monkeypatch):
    """C-5：Qwen3 本地转写应按阶段和批次触发 notify 进度回调。"""
    fake_audio = list(range(16_000 * 10))
    monkeypatch.setattr(qwen3_backend, "read_wav_float32", lambda p: fake_audio)

    class FakeVad:
        def segment(self, audio):
            return [(0, 1000), (1000, 2000), (2000, 3000)]

    backend = qwen3_backend.Qwen3ASRBackend(size="0.6b", device="cpu", batch_size=2, vad=FakeVad())
    monkeypatch.setattr(
        backend,
        "_recognize",
        lambda clips, prompt: [{"transcription": f"句{i}", "language": "Chinese"} for i in range(len(clips))],
    )
    messages: list[str] = []
    backend.progress = messages.append

    segs = backend.transcribe(tmp_path / "a.wav")
    assert len(segs) == 3
    assert any("VAD" in m for m in messages)
    assert any("2/3" in m for m in messages)
    assert any("3/3" in m for m in messages)


def test_b1_5_funasr_backend_reports_stage_progress(tmp_path: Path, monkeypatch):
    """C-5：FunASR 本地转写应分阶段触发 notify 进度回调。"""
    monkeypatch.setattr(funasr_backend, "read_wav_float32", lambda p: [0.0] * 1600)

    class FakeModel:
        def generate(self, **kwargs):
            return [{"sentence_info": [{"start": 0, "end": 1000, "text": "你好"}]}]

    backend = funasr_backend.FunASRBackend(preset="paraformer", device="cpu")
    monkeypatch.setattr(backend, "_load_model", lambda: FakeModel())
    messages: list[str] = []
    backend.progress = messages.append

    segs = backend.transcribe(tmp_path / "a.wav")
    assert len(segs) == 1 and segs[0].text == "你好"
    assert any("加载" in m for m in messages)
    assert any("识别" in m for m in messages)
    assert any("共 1 句" in m for m in messages)


def test_b1_5_job_page_elapsed_and_safe_log_tail(m1_env):
    """C-5：任务详情页展示已耗时与失败任务折叠日志（按整数 ID 读末尾有限大小、HTML 转义），任务页提供状态筛选。"""
    db = m1_env.cfg.data_dir / "lecture.db"
    with Library(db) as library:
        course = library.course_by_id(m1_env.course_id)
        store = JobStore(library)
        job = store.add(course, "run", {"lectures": [m1_env.lecture_id], "force": []})
        store.start(job.id)
        store.fail(job.id, "模拟失败")

    # 写入包含 HTML 特殊字符且超过 64KB 的日志，验证截断与转义
    log_file = log_path(m1_env.cfg.data_dir, job.id)
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text(("A" * 70_000) + "\n最后一行 <script>alert(1)</script>\n", encoding="utf-8")

    # 直接测试读取安全边界：非法 ID / 布尔值不读任何文件
    assert read_job_log_tail(m1_env.cfg.data_dir, -1) == ("", False)
    assert read_job_log_tail(m1_env.cfg.data_dir, True) == ("", False)  # type: ignore[arg-type]
    tail, truncated = read_job_log_tail(m1_env.cfg.data_dir, job.id)
    assert truncated is True and len(tail.encode("utf-8")) <= 64 * 1024
    assert "<script>alert(1)</script>" in tail

    assert format_elapsed("2026-10-01T10:00:00", "2026-10-01T10:02:05") == "2 分 5 秒"

    client = _client(m1_env)
    html = client.get(f"/jobs/{job.id}").text
    assert 'id="job-elapsed"' in html
    assert "看详细记录，只有最后一段" in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "<script>alert(1)</script>" not in html

    jobs_html = client.get("/jobs").text
    assert 'id="job-' in jobs_html
    assert 'data-log-row="stop"' in jobs_html and "没做成" in jobs_html


def test_b1_5_course_cost_panel_and_cli_cost_total_row(m1_env, monkeypatch):
    """B-4(部分)：课程设置里「花了多少」列出本课费用，lec cost 表格末尾展示合计行。"""
    _run(m1_env)
    db = m1_env.cfg.data_dir / "lecture.db"
    p_priced = make_profile(name="claude", model="claude-opus-5-5", price_in=4.0, price_out=20.0)
    with Library(db) as library:
        course = library.course_by_id(m1_env.course_id)
        library.log_call(m1_env.lecture_id, "extract", p_priced, Usage(100_000, 20_000))
        library.log_call(None, "review", p_priced, Usage(50_000, 10_000), course_id=course.id)

    client = _client(m1_env)
    html = client.get(f"/courses/{m1_env.course_id}/settings").text
    start = html.index('id="costs"')
    cost_panel = html[start : html.index("</table>", start)]
    # _run(m1_env) 2 次调用（$0.00028）+ 新增 2 次调用（$1.2000）= 4 次调用、合计约 $1.20
    assert "一共用了 AI 4 次，约 1.20 美元" in cost_panel
    rows = [re.sub(r"<[^>]+>", "|", row) for row in re.findall(r"<tr>(.*?)</tr>", cost_panel)]
    cells = [[cell for cell in row.split("|") if cell] for row in rows]
    assert ["extract", "claude-opus-5-5", "1", "100,000", "20,000", "0.80 美元"] in cells
    assert ["review", "claude-opus-5-5", "1", "50,000", "10,000", "0.40 美元"] in cells

    console = Console(width=200)
    for module in (cli, cli_common, cli_materials):
        monkeypatch.setattr(module, "console", console)
    res = CliRunner().invoke(app, ["cost", "药理学", "--config", str(m1_env.cfg.root / "config.toml")])
    assert res.exit_code == 0, res.output
    total_line = next(line for line in res.output.splitlines() if "合计" in line)
    # 按列解析 Rich 表格合计行，精确断言每一列数值
    cells = [cell.strip() for cell in total_line.split("│") if cell.strip()]
    assert cells == ["合计", "-", "4", "150,020", "30,010", "1.2003"]
