"""第四/五轮第 5 组「可靠性与透明」：数据库热备与恢复、版本与诊断、隐私提示、社区入口。"""

from __future__ import annotations

import io
import json
import os
import sqlite3
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient
from rich.console import Console
from typer.testing import CliRunner

from lecture_analyzer import __version__, backup, cli, cli_backup, cli_common, cli_diagnostics, dataflow, desktop
from lecture_analyzer import doctor
from lecture_analyzer.cli import app
from lecture_analyzer.config import AppConfig, load_config
from lecture_analyzer.jobs import JobStore
from lecture_analyzer.library import Library
from lecture_analyzer.library_schema import SCHEMA_VERSION
from lecture_analyzer.web import create_app
from lecture_analyzer.web import settings_page as settings_module

from .conftest import REPO_ROOT, make_profile
from .test_pipeline_run import _run
from .test_web import _post

runner = CliRunner()


@pytest.fixture(autouse=True)
def wide_console(monkeypatch):
    """测试里放宽 rich 的宽度，表格内容不换行，便于断言。"""
    console = Console(width=220)
    for module in (cli, cli_common, cli_backup, cli_diagnostics):
        monkeypatch.setattr(module, "console", console)


def _make_db(path: Path, rows: list[str] | None = None) -> sqlite3.Connection:
    """建一个 WAL 模式的测试库并返回仍然打开的连接（不 checkpoint）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("CREATE TABLE t (value TEXT)")
    conn.executemany("INSERT INTO t VALUES (?)", [(row,) for row in rows or []])
    conn.commit()
    return conn


# ---------- R-2 数据库在线热备 ----------


def test_backup_contains_uncheckpointed_wal_data(tmp_path: Path) -> None:
    db = tmp_path / "lecture.db"
    conn = _make_db(db, ["还没有 checkpoint 到主库的数据"])
    try:
        assert (tmp_path / "lecture.db-wal").exists()
        info = backup.create_backup(db, tmp_path)
    finally:
        conn.close()
    assert info.path.name.startswith("lecture-") and info.path.suffix == ".db"
    assert not (info.path.parent / (info.path.name + "-wal")).exists()  # 备份是单文件，不需要一起拷 -wal
    with sqlite3.connect(info.path) as restored:
        assert restored.execute("SELECT value FROM t").fetchall() == [("还没有 checkpoint 到主库的数据",)]


def test_backup_rolling_keeps_latest_seven_and_pre_restore_copies(tmp_path: Path) -> None:
    db = tmp_path / "lecture.db"
    conn = _make_db(db, ["seed"])
    try:
        start = datetime(2026, 1, 1, 8, 0, 0)
        for index in range(9):
            backup.create_backup(db, tmp_path, now=start + timedelta(minutes=index))
        names = [item.name for item in backup.list_backups(tmp_path)]
        assert len(names) == backup.KEEP_BACKUPS
        assert names[0].endswith("080800.db") and names[-1].endswith("080200.db")
        saved = backup.archive_current(db, tmp_path, now=start + timedelta(days=1))
        # pre-restore 副本不参与滚动删除
        backup.create_backup(db, tmp_path, now=start + timedelta(days=2))
        assert saved.path.is_file()
        assert saved.name.startswith("pre-restore-")
    finally:
        conn.close()


def test_backup_due_after_24_hours(tmp_path: Path) -> None:
    db = tmp_path / "lecture.db"
    conn = _make_db(db, [])
    try:
        assert backup.due_for_backup(tmp_path)
        first = backup.create_backup(db, tmp_path, now=datetime(2026, 1, 1, 9, 0, 0))
        assert not backup.due_for_backup(tmp_path, now=datetime(2026, 1, 2, 8, 59, 0))
        assert backup.due_for_backup(tmp_path, now=datetime(2026, 1, 2, 9, 0, 0))
        assert first.created_text == "2026-01-01 09:00:00"
    finally:
        conn.close()


def test_backup_failure_does_not_block_startup(m1_env, monkeypatch, caplog) -> None:
    def refuse(*args, **kwargs):
        raise OSError("磁盘满了")

    monkeypatch.setattr(backup, "create_backup", refuse)
    with caplog.at_level("WARNING", logger="lecture_analyzer.backup"):
        with TestClient(create_app(m1_env.cfg), base_url="http://127.0.0.1") as client:
            response = client.get("/")
    assert response.status_code == 200
    assert "自动备份书库失败" in caplog.text


def test_restore_refuses_when_shelf_or_jobs_running(example_config: Path, monkeypatch) -> None:
    cfg = load_config(example_config)
    with Library(cfg.data_dir / "lecture.db") as library:
        pass
    info = backup.create_backup(cfg.data_dir / "lecture.db", cfg.data_dir)

    from lecture_analyzer.job_runner import RunnerLock, log_path

    lock = RunnerLock(log_path(cfg.data_dir, 0).with_name("runner.lock"))
    assert lock.acquire()
    try:
        result = runner.invoke(app, ["backup", "restore", info.name, "--yes", "--config", str(cfg.source)])
    finally:
        lock.release()
    assert result.exit_code == 1 and "书架或后台任务正在运行" in result.output

    with Library(cfg.data_dir / "lecture.db") as library:
        JobStore(library).add(None, "download_models", {"spec": "paraformer"})
    result = runner.invoke(app, ["backup", "restore", info.name, "--yes", "--config", str(cfg.source)])
    assert result.exit_code == 1 and "后台任务没结束" in result.output


def test_restore_saves_current_database_first(tmp_path: Path) -> None:
    db = tmp_path / "lecture.db"
    conn = _make_db(db, ["备份时的旧数据"])
    try:
        info = backup.create_backup(db, tmp_path)
        conn.execute("DELETE FROM t")
        conn.execute("INSERT INTO t VALUES ('恢复前的新数据')")
        conn.commit()
    finally:
        conn.close()
    saved = backup.restore_backup(info, db, tmp_path)
    assert saved.name.startswith("pre-restore-")
    with sqlite3.connect(saved.path) as archive:
        assert archive.execute("SELECT value FROM t").fetchall() == [("恢复前的新数据",)]
    with sqlite3.connect(db) as current:
        assert current.execute("SELECT value FROM t").fetchall() == [("备份时的旧数据",)]


def test_cli_backup_now_list_and_restore(example_config: Path) -> None:
    cfg = load_config(example_config)
    with Library(cfg.data_dir / "lecture.db") as library:
        pass
    now = runner.invoke(app, ["backup", "now", "--config", str(cfg.source)])
    assert now.exit_code == 0 and "已备份" in now.output
    names = [item.name for item in backup.list_backups(cfg.data_dir)]
    assert names
    listed = runner.invoke(app, ["backup", "list", "--config", str(cfg.source)])
    assert listed.exit_code == 0 and names[0] in listed.output

    with Library(cfg.data_dir / "lecture.db") as library:
        from lecture_analyzer.course import CourseSettings

        library.add_course("备份之后添加的课程", CourseSettings())
    restored = runner.invoke(app, ["backup", "restore", names[0], "--yes", "--config", str(cfg.source)])
    assert restored.exit_code == 0 and "已恢复" in restored.output and "恢复前的数据库已另存为" in restored.output
    with Library(cfg.data_dir / "lecture.db") as library:
        assert library.courses() == []


def test_cli_restore_works_when_current_db_is_corrupt(example_config: Path) -> None:
    cfg = load_config(example_config)
    with Library(cfg.data_dir / "lecture.db"):
        pass
    info = backup.create_backup(cfg.data_dir / "lecture.db", cfg.data_dir)
    (cfg.data_dir / "lecture.db").write_bytes(b"not a sqlite database")
    result = runner.invoke(app, ["backup", "restore", info.name, "--yes", "--config", str(cfg.source)])
    assert result.exit_code == 0, result.output
    with Library(cfg.data_dir / "lecture.db") as library:
        assert library.courses() == []


# ---------- R-1 版本号、doctor 与诊断包 ----------


def test_doctor_report_covers_all_required_items(example_config: Path) -> None:
    report = doctor.run_doctor(example_config)
    keys = {check.key for check in report.checks}
    assert keys == {"python", "ffmpeg", "seven_zip", "config", "profiles", "storage", "harness", "sync", "local_asr",
                    "database", "notes"}
    assert all(check.status in doctor.STATUS_LABELS for check in report.checks)
    text = doctor.format_report(report)
    assert "环境体检" in text and "Python" in text and "ffmpeg" in text and "7-Zip" in text
    assert "配置文件" in text and "模型档案" in text and "书库与磁盘空间" in text and "本机 Harness 进程池" in text
    assert "云同步文件夹" in text and "本地语音识别" in text and "数据库与备份" in text
    assert "笔记完整性" in text
    assert "不会自动发送" in text


def test_doctor_default_key_envs_include_new_and_old_zhipu_names():
    assert "ZHIPUAI_API_KEY" in doctor._DEFAULT_KEY_ENVS
    assert "ZHIPU_API_KEY" in doctor._DEFAULT_KEY_ENVS


def test_bundle_doctor_report_is_redacted(tmp_path: Path) -> None:
    home = str(Path.home())
    report = doctor.DoctorReport(
        (doctor.Check("python", "Python 与运行方式", doctor.STATUS_OK,
                      f"配置文件 {home}\\Documents\\课程书架\\config.toml"),),
        None, None,
    )
    with zipfile.ZipFile(io.BytesIO(doctor.bundle_bytes(report))) as bundle:
        text = bundle.read("doctor.txt").decode("utf-8")
    assert home not in text and "config.toml" in text


def test_cli_doctor_prints_report_and_writes_bundle(example_config: Path, tmp_path: Path, monkeypatch) -> None:
    cfg = load_config(example_config)
    fake = doctor.DoctorReport(
        (doctor.Check("python", "Python 与运行方式", doctor.STATUS_OK, "Python 3.12（源码运行）"),),
        cfg, cfg.source,
    )
    monkeypatch.setattr(cli_diagnostics, "run_doctor", lambda *args, **kwargs: fake)
    target = tmp_path / "诊断包.zip"
    result = runner.invoke(app, ["doctor", "--config", str(cfg.source), "--bundle", str(target)])
    assert result.exit_code == 0, result.output
    assert "正常" in result.output and "诊断包已生成" in result.output
    assert target.is_file()
    with zipfile.ZipFile(target) as bundle:
        assert "doctor.txt" in bundle.namelist()


def test_doctor_online_uses_existing_probe(example_config: Path, monkeypatch) -> None:
    cfg = load_config(example_config)
    cfg.models["fake"] = make_profile(name="fake", adapter="anthropic", model="fake-model", api_key_env="FAKE_API_KEY")
    cfg.steps["qa"] = "fake"
    monkeypatch.setenv("FAKE_API_KEY", "sk-test-key")
    from lecture_analyzer.llm import probe as probe_module

    monkeypatch.setattr(probe_module, "ping", lambda profile: (True, "0.1s，输入 3 / 输出 1 token"))
    monkeypatch.setattr(probe_module, "check_capabilities", lambda profile: [])
    check = doctor._profile_check(cfg, online=True)
    assert "fake 探活：可用" in check.detail


def test_redaction_handles_real_oserror_and_toml_path_forms(tmp_path: Path) -> None:
    home = Path.home()
    real = f"FileNotFoundError: [WinError 2] 系统找不到指定的文件。: '{home}\\Documents\\课程书架\\药理学\\第1讲.mp4'"
    redacted = doctor.redact_text(real)
    assert str(home) not in redacted and "课程书架" not in redacted and "第1讲.mp4" in redacted

    double = repr(str(Path("D:/课程/病毒学/第3讲 录音.m4a")))
    assert "课程" not in doctor.redact_text(double) and "第3讲 录音.m4a" in doctor.redact_text(double)

    unc = r"\\NAS01\share\张三\课程\病毒学\第2讲.mp4"
    assert "NAS01" not in doctor.redact_text(unc) and "第2讲.mp4" in doctor.redact_text(unc)

    forward = "转换 D:/课程/病毒学/第4讲.mp4 失败，WindowsPath('D:/课程/病毒学/第5讲.mp4')"
    cleaned = doctor.redact_text(forward)
    assert "D:/课程" not in cleaned and "第4讲.mp4" in cleaned and "第5讲.mp4" in cleaned

    multiple = r"ffmpeg -i D:\课程\病毒学\第6讲.mp4 -y E:\导出\药理学\第6讲.wav"
    cleaned = doctor.redact_text(multiple)
    assert "D:\\" not in cleaned and "E:\\" not in cleaned
    assert "第6讲.mp4" in cleaned and "第6讲.wav" in cleaned

    import tomlkit

    doc = tomlkit.parse("[asr]\n")
    doc["asr"]["model_dir"] = r"D:\张三的模型\asr"
    config = doctor.redact_config_text(tomlkit.dumps(doc), AppConfig(root=tmp_path))
    assert "张三" not in config and 'model_dir = "asr"' in config


def test_redaction_handles_json_dict_and_authorization_forms() -> None:
    cases = [
        '{"api_key": "unknownsecret_DEF456"}',
        "{'api_key': 'unknownsecret_ABC123'}",
        '{"Authorization": "Basic YWxpY2U6cDRzc3cwcmQ="}',
        "Authorization: rawkeyvalue123456",
        "x-api-key: rawkeyvalue123456",
    ]
    for raw in cases:
        cleaned = doctor.redact_text(raw)
        assert "unknownsecret" not in cleaned and "rawkeyvalue" not in cleaned
        assert "YWxpY2U" not in cleaned
    url = doctor.redact_text("socks5://carol:s0cksPass@proxy.example.com:1080")
    assert "carol" not in url and "s0cksPass" not in url and "proxy.example.com" in url


def test_bundle_refuses_when_residual_sensitive_content_remains(tmp_path: Path, monkeypatch) -> None:
    report = doctor.DoctorReport(
        (doctor.Check("python", "Python", doctor.STATUS_OK, f"用户 {Path.home().name}"),), None, None,
    )
    monkeypatch.setattr(doctor, "scrub_residual", lambda text, **kwargs: text)
    with pytest.raises(doctor.BundleError):
        doctor.bundle_bytes(report)


def test_restore_works_when_current_database_is_corrupt_or_missing(tmp_path: Path) -> None:
    db = tmp_path / "lecture.db"
    conn = _make_db(db, ["good"])
    try:
        info = backup.create_backup(db, tmp_path)
    finally:
        conn.close()
    db.write_bytes(b"not a sqlite database")
    result = backup.restore_backup(info, db, tmp_path)
    assert result.saved is not None and result.saved.raw is True
    restored_conn = sqlite3.connect(db)
    try:
        assert restored_conn.execute("SELECT value FROM t").fetchall() == [("good",)]
    finally:
        restored_conn.close()

    db.unlink()
    result = backup.restore_backup(info, db, tmp_path)
    assert result.saved is None and db.is_file()


def test_restore_asks_before_taking_runner_lock(example_config: Path, monkeypatch) -> None:
    cfg = load_config(example_config)
    with Library(cfg.data_dir / "lecture.db"):
        pass
    info = backup.create_backup(cfg.data_dir / "lecture.db", cfg.data_dir)

    from lecture_analyzer.job_runner import RunnerLock, log_path
    from lecture_analyzer.locks import is_free

    lock_path = log_path(cfg.data_dir, 0).with_name("runner.lock")
    seen: list[bool] = []

    def refuse(message: str) -> bool:
        seen.append(is_free(lock_path))
        return False

    monkeypatch.setattr(cli_backup.typer, "confirm", refuse)
    result = runner.invoke(app, ["backup", "restore", info.name, "--config", str(cfg.source)])
    assert result.exit_code == 1 and seen == [True]  # 确认时还没有拿着执行器锁
    lock = RunnerLock(lock_path)
    assert lock.acquire()
    lock.release()


def test_backup_clock_rollback_keeps_new_file_and_future_backup_triggers_due(tmp_path: Path) -> None:
    db = tmp_path / "lecture.db"
    conn = _make_db(db, ["seed"])
    try:
        start = datetime(2026, 11, 20, 15, 0, 0)
        for index in range(backup.KEEP_BACKUPS):
            backup.create_backup(db, tmp_path, now=start - timedelta(hours=6 - index))
        new = backup.create_backup(db, tmp_path, now=start - timedelta(hours=8))
        assert new.path.is_file()
        assert len(backup.list_backups(tmp_path)) == backup.KEEP_BACKUPS
        future = backup.create_backup(db, tmp_path, now=datetime(2027, 1, 1))
        assert backup.due_for_backup(tmp_path, now=datetime(2026, 1, 2)) is True
        assert future.created_at > datetime(2026, 1, 2)
    finally:
        conn.close()


def test_backup_oserror_is_wrapped_as_backup_error(tmp_path: Path) -> None:
    db = tmp_path / "lecture.db"
    conn = _make_db(db, ["seed"])
    try:
        (tmp_path / "backups").write_text("不是目录", encoding="utf-8")
        with pytest.raises(backup.BackupError):
            backup.create_backup(db, tmp_path)
    finally:
        conn.close()


def test_doctor_handles_non_utf8_config_and_env(tmp_path: Path) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_bytes("# 课程书架\n[paths]\ndata_dir = \"data\"\n".encode("gbk"))
    (tmp_path / ".env").write_bytes("KEY=值\n".encode("gbk"))
    report = doctor.run_doctor(cfg)
    config_check = next(check for check in report.checks if check.key == "config")
    assert config_check.status == doctor.STATUS_PROBLEM
    assert "UTF-8" in config_check.detail


def test_redaction_functions_remove_keys_paths_and_relay_paths(tmp_path: Path) -> None:
    home = str(Path.home())
    raw = (
        f"密钥 sk-live-abcdefgh12345678，Google AIzaSyABCDEFGHIJKLMNOPQRSTUVWXYZ012345\n"
        f"Authorization: Bearer abc.def.ghi\n"
        f"课程在 {home}\\Documents\\课程书架\\药理学3.m4a，资料在 D:\\课件\\病毒学\\ch1.pdf\n"
        "接口 https://relay.example.com/v1/chat?token=abc"
    )
    redacted = doctor.redact_text(raw, secrets=["sk-live-abcdefgh12345678"])
    assert "sk-live" not in redacted and "AIza" not in redacted and "abc.def.ghi" not in redacted
    assert home not in redacted and "药理学3.m4a" in redacted and "ch1.pdf" in redacted
    assert "https://relay.example.com" in redacted and "/v1/chat" not in redacted and "token=abc" not in redacted
    assert "D:\\课件" not in redacted

    config_text = (
        "[models.relay]\n"
        'adapter = "openai_compat"\n'
        'api_key_env = "RELAY_API_KEY"\n'
        'base_url = "https://relay.example.com/v1"\n'
        'options = { Authorization = "Bearer sk-live-abcdefgh12345678" }\n'
        'data_dir = "C:\\Users\\someone\\课程书架\\data"\n'
    )
    cfg = AppConfig(root=tmp_path, source=tmp_path / "config.toml")
    cfg.models["relay"] = make_profile(name="relay")
    redacted_config = doctor.redact_config_text(config_text, cfg)
    assert 'base_url = "https://relay.example.com"' in redacted_config
    assert 'api_key_env = "RELAY_API_KEY"' in redacted_config
    assert "sk-live" not in redacted_config and "Bearer" not in redacted_config
    assert "C:\\Users\\someone" not in redacted_config


def test_bundle_has_expected_files_and_no_secrets(example_config: Path, tmp_path: Path, monkeypatch) -> None:
    cfg_path = example_config
    text = cfg_path.read_text(encoding="utf-8")
    cfg_path.write_text(text.replace(
        '[models.claude]\n', '[models.relay]\nadapter = "openai_compat"\nmodel = "relay-model"\n'
        'api_key_env = "RELAY_API_KEY"\nbase_url = "https://relay.example.com/v1"\n\n[models.claude]\n'
    ), encoding="utf-8")
    (cfg_path.parent / ".env").write_text("RELAY_API_KEY=sk-live-abcdefgh12345678\n", encoding="utf-8")
    cfg = load_config(cfg_path)
    with Library(cfg.data_dir / "lecture.db") as library:
        pass
    jobs = cfg.data_dir / "work" / "jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    (jobs / "job-7.log").write_text(
        "调用失败：Authorization: Bearer sk-live-abcdefgh12345678\n"
        f"文件 {Path.home()}\\Documents\\课程书架\\药理学3.m4a\n",
        encoding="utf-8",
    )
    desktop_log = Path(os.environ["APPDATA"]) / "LectureAnalyzer" / "desktop.log"
    desktop_log.parent.mkdir(parents=True, exist_ok=True)
    desktop_log.write_text("启动失败 sk-live-abcdefgh12345678\n", encoding="utf-8")

    report = doctor.run_doctor(cfg_path)
    target = doctor.write_bundle(report, tmp_path / "诊断包.zip")
    assert target.is_file()
    with zipfile.ZipFile(target) as bundle:
        names = set(bundle.namelist())
        assert {"doctor.txt", "config.redacted.toml", "env.keys.txt", "desktop.log.tail.txt", "system.txt",
                "database.txt", "README.txt"} <= names
        assert "logs/job-7.log" in names
        all_text = "\n".join(bundle.read(name).decode("utf-8", "replace") for name in names)
        assert "sk-live-abcdefgh12345678" not in all_text
        assert "relay.example.com/v1" not in all_text
        assert str(Path.home()) not in all_text
        readme = bundle.read("README.txt").decode("utf-8")
        assert "脱敏" in readme and "自行检查" in readme
        assert f"schema 版本：{SCHEMA_VERSION}" in bundle.read("database.txt").decode("utf-8")
        assert "- course: 0" in bundle.read("database.txt").decode("utf-8")
        assert "RELAY_API_KEY" in bundle.read("env.keys.txt").decode("utf-8")


def test_settings_page_shows_version_dataflow_backup_and_feedback(m1_env) -> None:
    cfg = m1_env.cfg
    cfg.models["relay"] = make_profile(name="relay", model="relay-model",
                                       base_url="https://relay.example.com/v1")
    cfg.steps["qa"] = "relay"
    with TestClient(create_app(cfg), base_url="http://127.0.0.1") as client:
        page = client.get("/settings").text
    assert f"v{__version__}" in page  # 底部状态栏删掉以后，版本号只在设置页
    assert "看我的内容会发给谁" in page and "（中转站）" in page and "relay.example.com" in page
    assert "在本机处理，不外发" in page
    assert "文件会发给 AI 看" not in page  # 设置页不显示问答页提示
    assert "备份全部课程" in page and "lec backup restore" in page and "lec backup list" in page
    assert "打包出错记录" in page
    assert 'action="/settings/diagnostics/bundle"' in page
    assert 'action="/settings/backup' not in page  # 不在网页上提供一键恢复
    assert "https://github.com/2773281213/lecture-analyzer/issues/new/choose" in page
    assert "discussions" not in page.lower()
    assert "内容会经过中转站" in page


def test_desktop_log_survives_rollover_failure_and_concurrent_writes(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "desktop.log"
    stream = desktop.rotating_log_stream(path, max_bytes=120, backup_count=1)
    try:
        def broken_rollover() -> None:
            raise PermissionError("文件被占用")

        monkeypatch.setattr(stream.handler, "doRollover", broken_rollover)
        for index in range(20):
            stream.write(f"第 {index} 行 " + "y" * 20 + "\n")  # 不抛异常，失败后继续追加
        assert path.is_file() and path.stat().st_size > 0

        import threading

        monkeypatch.setattr(stream.handler, "doRollover", stream.handler.__class__.doRollover.__get__(stream.handler))
        threads = [threading.Thread(target=lambda n=n: [stream.write(f"并发 {n}-{i}\n") for i in range(20)])
                   for n in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        stream.flush()
    finally:
        stream.handler.close()
    assert "并发" in path.read_text(encoding="utf-8", errors="replace") or (tmp_path / "desktop.log.1").exists()


def test_settings_shows_course_level_llm_asr(m1_env) -> None:
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        library.update_course(course.id, asr="llm:gemini")
    page = TestClient(create_app(m1_env.cfg), base_url="http://127.0.0.1").get("/settings").text
    assert "录音转文字（课程：药理学）" in page
    assert "在本机处理，不外发" not in page


def test_settings_page_shows_refusal_fallback_host(m1_env) -> None:
    cfg = m1_env.cfg
    main = make_profile(name="main", adapter="anthropic", model="claude-x", base_url="https://api.anthropic.com")
    backup_profile = make_profile(name="backup", model="gpt-x", base_url="https://relay.example.com/v1")
    cfg.models["main"] = main.model_copy(update={"fallback_profile": backup_profile})
    cfg.models["backup"] = backup_profile
    cfg.steps["extract"] = "main"
    page = TestClient(create_app(cfg), base_url="http://127.0.0.1").get("/settings").text
    assert "被拒绝时改发给" in page and "backup（relay.example.com，中转站）" in page


def test_settings_bundle_download_has_csrf_and_zip(m1_env, monkeypatch) -> None:
    def fake_report(*args, **kwargs):
        return doctor.DoctorReport((doctor.Check("python", "Python", doctor.STATUS_OK, "正常"),), m1_env.cfg,
                                   m1_env.cfg.source)

    monkeypatch.setattr(settings_module, "run_doctor", fake_report)
    client = TestClient(create_app(m1_env.cfg), base_url="http://127.0.0.1")
    denied = client.post("/settings/diagnostics/bundle", data={"csrf": "bad"})
    assert denied.status_code == 403
    response = _post(client, "/settings/diagnostics/bundle")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/zip")
    assert "filename*=UTF-8''" in response.headers["content-disposition"]
    assert quote("出错记录") in response.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(response.content)) as bundle:
        assert "doctor.txt" in bundle.namelist()


def test_desktop_log_rotates_by_size(tmp_path: Path) -> None:
    path = tmp_path / "desktop.log"
    stream = desktop.rotating_log_stream(path, max_bytes=300, backup_count=2)
    try:
        for index in range(30):
            stream.write(f"第 {index:02d} 行 " + "x" * 40 + "\n")
        stream.flush()
    finally:
        stream.handler.close()
    assert path.is_file() and (tmp_path / "desktop.log.1").is_file()
    assert len(list(tmp_path.glob("desktop.log*"))) == 3  # 当前 + 2 份轮转
    assert "第 29 行" in path.read_text(encoding="utf-8")


# ---------- P-1 / P-2 数据流向与导出脱敏 ----------


def test_dataflow_fallbacks_course_asr_and_sdk_env_hosts(tmp_path: Path, monkeypatch) -> None:
    cfg = AppConfig(root=tmp_path, source=tmp_path / "config.toml")
    main = make_profile(name="main", adapter="anthropic", model="claude-x", base_url="https://api.anthropic.com")
    backup_profile = make_profile(name="backup", model="gpt-x", base_url="https://relay.example.com/v1")
    main = main.model_copy(update={"fallback_profile": backup_profile})
    cfg.models.update({"main": main, "backup": backup_profile})
    cfg.steps = {"extract": "main"}
    row = next(item for item in dataflow.data_flow_rows(cfg) if item.step == "extract")
    assert row.relay is False and len(row.fallbacks) == 1
    assert row.fallbacks[0].name == "backup" and row.fallbacks[0].relay is True
    assert "老师说的全部" in dataflow.STEP_CONTENT["extract"]
    assert "你带的文件" in dataflow.STEP_CONTENT["qa_retrieve"]

    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://relay3.example.com/v1")
    anthro = make_profile(name="anthro", adapter="anthropic", model="claude-x")
    assert dataflow.endpoint_host(anthro) == "relay3.example.com" and dataflow.is_relay(anthro)
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", "https://relay4.example.com/")
    gemini = make_profile(name="gemini", adapter="gemini", model="gemini-x")
    assert dataflow.endpoint_host(gemini) == "relay4.example.com" and dataflow.is_relay(gemini)

    cfg.asr.backend = "llm:backup"
    assert dataflow.asr_row(cfg).profile == "backup"
    course = type("Course", (), {"name": "病毒学", "asr": "llm:backup"})()
    rows = dataflow.course_asr_rows(cfg, [course])
    assert rows[0].label == "录音转文字（课程：病毒学）" and rows[0].profile == "backup"
    assert dataflow.local_asr_row(cfg, [course]) is None


def test_dataflow_local_endpoint_is_not_called_out_as_no_upload(tmp_path: Path) -> None:
    cfg = AppConfig(root=tmp_path, source=tmp_path / "config.toml")
    local = make_profile(name="local", model="qwen", base_url="http://127.0.0.1:3000/v1")
    cfg.models["local"] = local
    cfg.asr.backend = "llm:local"
    row = dataflow.asr_row(cfg)
    assert row.local is True and "录音切片" in row.content
    assert "不外发" not in row.content


def test_qa_page_hint_lists_retrieval_and_answer_hosts(m1_env) -> None:
    _run(m1_env)
    cfg = m1_env.cfg
    cfg.models["qa_relay"] = make_profile(name="qa_relay", model="qa-model",
                                          base_url="https://relay.example.com/v1")
    cfg.models["answer"] = make_profile(name="answer", adapter="anthropic", model="claude-x",
                                        base_url="https://api.anthropic.com")
    cfg.steps["qa_retrieve"] = "qa_relay"
    cfg.steps["qa"] = "answer"
    page = TestClient(create_app(cfg), base_url="http://127.0.0.1").get(
        f"/courses/{m1_env.course_id}/qa"
    ).text
    assert "文件会发给 AI 看" in page and "找内容由" in page
    assert "relay.example.com" in page and "api.anthropic.com" in page


def test_public_name_keeps_exclamation_in_real_file_names() -> None:
    from lecture_analyzer.books import public_name

    assert public_name(r"D:\课件\重要!期末复习.pdf") == "重要!期末复习.pdf"
    assert public_name(r"D:\课件\Hello!.pdf") == "Hello!.pdf"
    assert public_name("bundle.7z!病毒学/ch1.pdf", archive_entry=True) == "ch1.pdf"


def test_community_links_use_issues_only() -> None:
    from lecture_analyzer import community

    assert community.NEW_ISSUE_URL.endswith("/issues/new/choose")
    assert not hasattr(community, "DISCUSSIONS_URL")
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    config = (REPO_ROOT / ".github" / "ISSUE_TEMPLATE" / "config.yml").read_text(encoding="utf-8")
    assert "discussions" not in readme.lower() and "discussions" not in config.lower()
    assert "https://github.com/2773281213/lecture-analyzer/issues" in config


def test_issue_template_has_separate_bundle_attachment_field() -> None:
    text = (REPO_ROOT / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml").read_text(encoding="utf-8")
    assert "id: doctor" in text and "render: text" in text
    assert "id: bundle" in text
    assert text.index("id: doctor") < text.index("id: bundle")


def test_public_name_and_no_debug_files_left() -> None:
    assert not (REPO_ROOT / "tmp_settings.html").exists()


def test_dataflow_rows_are_built_from_config(tmp_path: Path) -> None:
    cfg = AppConfig(root=tmp_path, source=tmp_path / "config.toml")
    cfg.models["official"] = make_profile(name="official", model="claude-x", base_url="https://api.anthropic.com")
    cfg.models["relay"] = make_profile(name="relay", model="gpt-x", base_url="https://relay.example.com/v1")
    cfg.models["local"] = make_profile(name="local", model="qwen", base_url="http://127.0.0.1:11434/v1")
    cfg.steps = {"extract": "official", "integrate": "relay", "review": "local", "qa": "relay"}
    rows = dataflow.data_flow_rows(cfg)
    by_step = {row.step: row for row in rows}
    assert by_step["extract"].relay is False and by_step["extract"].endpoint == "api.anthropic.com"
    assert by_step["integrate"].relay is True and by_step["integrate"].endpoint == "relay.example.com"
    assert by_step["review"].local is True and by_step["review"].relay is False
    assert by_step["qa"].content.startswith("问题")
    assert by_step["page_digest"].profile == "未配置"

    cfg.asr.backend = "llm"
    cfg.asr.llm_profile = "relay"
    assert dataflow.asr_row(cfg).content == "录音切片（MP3）"
    cfg.asr.backend = "auto"
    assert dataflow.asr_row(cfg) is None
    assert dataflow.local_asr_row(cfg).content == "在本机处理，不外发"


def test_book_export_does_not_contain_absolute_paths(m1_env) -> None:
    _run(m1_env)
    from lecture_analyzer.books import export_course
    from lecture_analyzer.materials import MaterialStore

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.courses()[0]
        MaterialStore(library).add(course, "slides", "课件", "F:/课件/病毒学/ch1.pdf")
        export_course(library, m1_env.cfg.data_dir, course)
    lecture_json = (m1_env.cfg.data_dir / "books" / "药理学" / "第03讲" / "lecture.json").read_text(encoding="utf-8")
    book_json = (m1_env.cfg.data_dir / "books" / "药理学" / "book.json").read_text(encoding="utf-8")
    for text in (lecture_json, book_json):
        assert str(m1_env.tmp_path) not in text
        assert str(Path.home()) not in text
        assert "F:/课件" not in text and "F:\\课件" not in text
    data = json.loads(lecture_json)
    assert data["lecture"]["parts"][0]["media_path"] == m1_env.media.name
    assert json.loads(book_json)["materials"][0]["source"] == "ch1.pdf"


def test_qa_page_shows_attachment_privacy_hint(m1_env) -> None:
    _run(m1_env)
    page = TestClient(create_app(m1_env.cfg), base_url="http://127.0.0.1").get(
        f"/courses/{m1_env.course_id}/qa"
    ).text
    assert "文件会发给 AI 看" in page and "截图前先遮住姓名和学号" in page


# ---------- 接手复核补充回归测试（K1/K2/K4/K5/K6/K7/K8/K9/K10/K13/K14/K15/K16） ----------


def test_redaction_handles_spaces_in_home_unc_and_slashes_after_path(tmp_path: Path, monkeypatch) -> None:
    from lecture_analyzer import credentials

    home = Path.home()
    spaced_home = (
        f"FileNotFoundError: [Errno 2] No such file: '{home}\\OneDrive - 某某大学\\药理学\\第2讲 录音.m4a'\n"
        r"FileNotFoundError: [Errno 2] No such file: 'C:\\Users\\张三\\OneDrive - 某某大学\\病毒学\\第1讲 录音.m4a'"
    )
    cleaned = doctor.redact_text(spaced_home)
    assert "OneDrive" not in cleaned and "某某大学" not in cleaned
    assert "药理学" not in cleaned and "病毒学" not in cleaned and "张三" not in cleaned
    assert "第2讲 录音.m4a" in cleaned and "第1讲 录音.m4a" in cleaned

    unc_mixed = (
        r"打开 '\\\\NAS01\\share\\张三\\课程 2026\\病毒学\\第2讲 录音.mp4' 失败，"
        "WindowsPath('//NAS01/share/张三/课程/第3讲.mp4')"
    )
    cleaned_unc = doctor.redact_text(unc_mixed)
    assert "NAS01" not in cleaned_unc and "课程 2026" not in cleaned_unc and "张三" not in cleaned_unc
    assert "第2讲 录音.mp4" in cleaned_unc and "第3讲.mp4" in cleaned_unc

    trailing_slash = r"转换 D:/课程/病毒学/第4讲.mp4 失败 (1/3)，原件 \\NAS01\share\张三\第4讲.mp4"
    cleaned_line = doctor.redact_text(trailing_slash)
    assert "转换 第4讲.mp4 失败 (1/3)" in cleaned_line
    assert "NAS01" not in cleaned_line and "病毒学" not in cleaned_line

    conf = (
        "[paths]\n"
        f'data_dir = "{str(home / "2026秋-药理学" / "data").replace(chr(92), chr(92) * 2)}"\n'
        r"# 迁移自 D:\张三的课程\药理学\data" + "\n"
    )
    redacted_conf = doctor.redact_config_text(conf, AppConfig(root=tmp_path))
    assert "2026秋-药理学" not in redacted_conf and "张三的课程" not in redacted_conf
    assert 'data_dir = "data"' in redacted_conf

    # 配置语法损坏（cfg is None）且凭据管理器与进程环境并存时，诊断包仍收集并抹掉各来源密钥
    broken_root = tmp_path / "broken"
    broken_root.mkdir()
    (broken_root / "config.toml").write_text('api_key_env = "RELAY_API_KEY"\n[models\nx =', encoding="utf-8")
    (broken_root / ".env").write_text("ENV_FILE_SECRET=envsecret_value_1111\n", encoding="utf-8")
    monkeypatch.setenv("RELAY_API_KEY", "procenv_secret_2222")
    monkeypatch.setattr(credentials, "stored",
                        lambda name: "keyring_secret_3333" if name == "RELAY_API_KEY" else None)
    desktop_log = Path(os.environ["APPDATA"]) / "LectureAnalyzer" / "desktop.log"
    desktop_log.parent.mkdir(parents=True, exist_ok=True)
    desktop_log.write_text(
        "泄露测试 envsecret_value_1111 procenv_secret_2222 keyring_secret_3333\n", encoding="utf-8"
    )
    broken_report = doctor.run_doctor(broken_root / "config.toml")
    assert broken_report.cfg is None
    with zipfile.ZipFile(io.BytesIO(doctor.bundle_bytes(broken_report))) as bundle:
        tail = bundle.read("desktop.log.tail.txt").decode("utf-8")
        env_names = bundle.read("env.keys.txt").decode("utf-8")
    assert "envsecret_value_1111" not in tail
    assert "procenv_secret_2222" not in tail
    assert "keyring_secret_3333" not in tail
    assert "ENV_FILE_SECRET" in env_names


def test_redaction_handles_non_bearer_auth_and_relative_url_query_keys() -> None:
    raw = (
        "Authorization: Token custom_tok_987654\n"
        "Authorization: ApiKey raw_secret_654321\n"
        '{"Authorization": "Basic YWxpY2U6cDRzc3cwcmQ="}\n'
        "POST /v1beta/models/gemini:generateContent?key=CustomGeminiKey999&alt=sse HTTP/1.1\n"
        "GET /ws?token=WsSecret888&v=1\n"
    )
    cleaned = doctor.redact_text(raw)
    assert "custom_tok_987654" not in cleaned and "raw_secret_654321" not in cleaned
    assert "CustomGeminiKey999" not in cleaned and "WsSecret888" not in cleaned
    assert '{"Authorization": "***"}' in cleaned
    assert "alt=sse" in cleaned and "v=1" in cleaned


def test_restore_keeps_current_db_if_replace_fails_and_missing_db_output_not_duplicated(
    example_config: Path, monkeypatch
) -> None:
    cfg = load_config(example_config)
    db = cfg.data_dir / "lecture.db"
    conn = _make_db(db, ["old"])
    try:
        info = backup.create_backup(db, cfg.data_dir)
        conn.execute("DELETE FROM t")
        conn.execute("INSERT INTO t VALUES ('current-must-survive')")
        conn.commit()
    finally:
        conn.close()

    real_replace = backup.os.replace

    def fail_db_replace(src, dst):
        if Path(dst) == db:
            raise PermissionError("模拟替换瞬间被占用")
        return real_replace(src, dst)

    monkeypatch.setattr(backup.os, "replace", fail_db_replace)
    with pytest.raises(backup.BackupError, match="当前数据库被占用"):
        backup.restore_backup(info, db, cfg.data_dir)
    assert db.is_file()
    check_conn = sqlite3.connect(db)
    try:
        assert check_conn.execute("SELECT value FROM t").fetchall() == [("current-must-survive",)]
    finally:
        check_conn.close()
    monkeypatch.setattr(backup.os, "replace", real_replace)

    db.unlink()
    for suffix in ("-wal", "-shm"):
        Path(str(db) + suffix).unlink(missing_ok=True)
    result = runner.invoke(app, ["backup", "restore", info.name, "--yes", "--config", str(cfg.source)])
    assert result.exit_code == 0, result.output
    assert result.output.count("当前数据库不存在") == 1


def test_backup_prune_preserves_user_copied_db_files(tmp_path: Path) -> None:
    db = tmp_path / "lecture.db"
    conn = _make_db(db, ["seed"])
    try:
        base = datetime(2026, 11, 1, 9, 0, 0)
        first = backup.create_backup(db, tmp_path, now=base)
        user_copy = first.path.with_name(first.path.stem + " - 副本.db")
        user_copy.write_bytes(first.path.read_bytes())
        old_ts = (base - timedelta(days=30)).timestamp()
        os.utime(user_copy, (old_ts, old_ts))
        for index in range(1, backup.KEEP_BACKUPS + 2):
            backup.create_backup(db, tmp_path, now=base + timedelta(days=index))
        assert user_copy.is_file()
    finally:
        conn.close()


def test_restore_refuses_on_unopenable_db_but_allows_empty_corrupt_db(
    example_config: Path, monkeypatch
) -> None:
    cfg = load_config(example_config)
    db = cfg.data_dir / "lecture.db"
    with Library(db):
        pass
    info = backup.create_backup(db, cfg.data_dir)

    # 0 字节空文件（截断损坏，无 job 表）允许恢复
    db.write_bytes(b"")
    ok = runner.invoke(app, ["backup", "restore", info.name, "--yes", "--config", str(cfg.source)])
    assert ok.exit_code == 0, ok.output

    # 数据库文件被锁或无法打开时，_unfinished_jobs 必须拒绝恢复
    def broken_connect(*args, **kwargs):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(cli_backup.sqlite3, "connect", broken_connect)
    denied = runner.invoke(app, ["backup", "restore", info.name, "--yes", "--config", str(cfg.source)])
    assert denied.exit_code == 1 and "打不开任务表" in denied.output


def test_desktop_main_checks_single_instance_before_opening_log_and_non_utf8_env_raises_config_error(
    tmp_path: Path, monkeypatch
) -> None:
    from lecture_analyzer.config import ConfigError

    opened: list[bool] = []
    if hasattr(desktop.ctypes, "windll"):
        monkeypatch.setattr(desktop, "already_running", lambda: True)
        monkeypatch.setattr(desktop, "_log_to_file", lambda: opened.append(True))
        desktop.main()
        assert opened == []

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text('[paths]\ndata_dir = "data"\n', encoding="utf-8")
    (tmp_path / ".env").write_bytes("RELAY_API_KEY=中文值\n".encode("gbk"))
    with pytest.raises(ConfigError, match="UTF-8"):
        load_config(cfg_path)


def test_dataflow_same_host_qa_hint_sdk_endpoint_label_local_gateway_and_public_name_default(
    m1_env, monkeypatch
) -> None:
    from lecture_analyzer.books import public_name

    _run(m1_env)
    cfg = m1_env.cfg
    shared = make_profile(name="shared", model="m-x", base_url="https://relay.example.com/v1")
    unconfigured_compat = make_profile(name="missing_url", model="m-y", base_url="", api_key_env="OTHER_KEY")
    cfg.models["shared"] = shared.model_copy(update={"fallback_profile": unconfigured_compat})
    cfg.models["missing_url"] = unconfigured_compat
    cfg.steps["qa_retrieve"] = "shared"
    cfg.steps["qa"] = "shared"

    qa_html = TestClient(create_app(cfg), base_url="http://127.0.0.1").get(
        f"/courses/{m1_env.course_id}/qa"
    ).text
    assert "找内容" in qa_html and "回答" in qa_html and "relay.example.com" in qa_html

    cfg.steps["qa_retrieve"] = "missing_url"
    cfg.steps["qa"] = "missing_url"
    assert "api.openai.com" not in dataflow.qa_hosts(cfg)
    assert dataflow.profile_fallbacks(cfg.models["shared"])[0].endpoint == "还没填地址"
    assert "老师的话" in dataflow.STEP_CONTENT["qa"]

    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://anthro-relay.example.com")
    anthro = make_profile(name="claude_env", adapter="anthropic", model="claude-x", base_url="")
    assert "anthro-relay.example.com" in anthro.endpoint_label()
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", "https://gemini-relay.example.com")
    gemini = make_profile(name="gemini_env", adapter="gemini", model="gemini-x", base_url="")
    assert "gemini-relay.example.com" in gemini.endpoint_label()

    cfg.models["local_gw"] = make_profile(name="local_gw", model="qwen", base_url="http://127.0.0.1:3000/v1")
    cfg.asr.backend = "llm:local_gw"
    settings_html = TestClient(create_app(cfg), base_url="http://127.0.0.1").get("/settings").text
    assert "这台电脑上的服务（它自己转发的话，内容还是会出去）" in settings_html
    assert "本机（不外发）" not in settings_html
    assert "在本机处理，不外发" not in settings_html

    assert public_name(r"C:\Users\me\资料.zip!ch1.pdf") == "ch1.pdf"
    assert public_name(r"D:\课件\重要!期末复习.pdf") == "重要!期末复习.pdf"
    assert public_name(r"D:\录音\a.zip!b.m4a", archive_entry=False) == "a.zip!b.m4a"




