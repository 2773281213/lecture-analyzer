"""资料入库：展开文件 / 文件夹 / 压缩包 → 复制到 data/materials/<编号>/ → 拆页 → 逐页识别。

- 导入可以安全地重做：已经导入过的同一份文档沿用原来的资料，中断留下的残缺资料删掉重导。
- 拆页在本机完成：页面图片存为 pages/<页码>.png，抽取的文字存为 pages.json；Office 文档先转成 PDF。
- 逐页识别调用模型（[steps] page_digest），按批并发，每批完成就写入书库：中断后再运行只识别还没识别的页。
- 课件类资料导入或删除后，这门课自动匹配的讲标记为"待重新匹配"，下次运行时重新匹配课件
  （匹配结果没变就不重新整理笔记）。
"""

from __future__ import annotations

import contextvars
import json
import shutil
import tempfile
from contextlib import contextmanager
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

from ..archive import FoundDocument, expand, safe_relative
from ..config import AppConfig
from ..documents import DocPage, images_to_pdf, iter_pages
from ..library import Course, Library, LibraryError, PageRef
from ..llm import ModelProfile, Usage, create_provider
from ..locks import hold, material_lock, materials_lock
from ..materials import PAGE_KINDS, Material, MaterialStore
from ..schemas import PageDigest
from .page_digest import digest_pages

Report = Callable[[str], None]


@dataclass
class ImportResult:
    materials: list[Material] = field(default_factory=list)  # 这次的全部资料，含之前已导入、沿用的
    skipped: list[tuple[str, str]] = field(default_factory=list)  # （位置，原因）
    reused: int = 0  # 之前已导入过、这次沿用的份数


def material_dir(data_dir: Path, material_id: int) -> Path:
    return data_dir / "materials" / str(material_id)


def page_file(data_dir: Path, material_id: int, page_no: int) -> Path:
    """页面图片应该在的位置；文件不一定还在。"""
    return material_dir(data_dir, material_id) / "pages" / f"{page_no}.png"


def page_image(data_dir: Path, material: Material, page_no: int) -> Path | None:
    """页面图片的位置；纯文本资料或页码不存在时返回 None。"""
    if not 1 <= page_no <= material.page_count:
        return None
    path = page_file(data_dir, material.id, page_no)
    return path if path.is_file() else None


# ---------- 导入 ----------


def import_materials(
    library: Library, data_dir: Path, course: Course, inputs: Sequence[Path], kind: str,
    title: str = "", report: Report = print,
) -> ImportResult:
    """导入文件、文件夹或压缩包：每个文档成为一份资料，复制进书库目录并拆页（不调用模型）。

    同一门课、同一类型、同一来源、内容没变的文档已经导入过时沿用原来的资料，不重复导入：
    导入任务被暂停、取消或书架被关闭后再继续、重试，只导入还没导入的文档。
    导入期间拿着这门课的资料导入锁（见 locks.py），不和删除资料同时进行。"""
    with hold(materials_lock(data_dir, course.id), on_wait=lambda: report("等这门课的资料删除操作结束…")):
        store = MaterialStore(library)
        staging_root = data_dir / "work" / "import"
        staging_root.mkdir(parents=True, exist_ok=True)
        result = ImportResult()
        with tempfile.TemporaryDirectory(dir=staging_root) as staging:
            expanded = expand([Path(item) for item in inputs], Path(staging))
            result.skipped = expanded.skipped
            if not expanded.documents:
                reasons = "；".join(f"{source}：{reason}" for source, reason in expanded.skipped[:5])
                raise LibraryError("没有找到可以导入的文档" + (f"（{reasons}）" if reasons else ""))
            for document in expanded.documents:
                material = _imported_before(library, data_dir, course, kind, document)
                if material is not None:
                    result.reused += 1
                    report(f"「{material.title}」之前已导入，沿用原来的（{material.page_count} 页）")
                else:
                    name = title if title and len(expanded.documents) == 1 else document.title
                    # 重新读取课程：删掉残缺资料可能改了课程的课件状态
                    material = _import_one(store, data_dir, library.course_by_id(course.id), kind, name, document)
                    report(f"已导入「{material.title}」：{material.page_count} 页")
                result.materials.append(material)
        if kind in PAGE_KINDS and result.reused < len(result.materials):  # 全是沿用的，课件没变，不用重新匹配
            mark_rematch(library, store, course)
    return result


def _imported_before(library: Library, data_dir: Path, course: Course, kind: str,
                     document: FoundDocument) -> Material | None:
    """这门课里同一类型、同一来源、内容没变的已导入资料；没有时返回 None。

    上次导入被中断（进程被结束，来不及撤销）留下的、没拆完页的残缺资料先删掉，再照常重新导入；
    来源文件改过（与书库里的副本大小不同）的当作新资料导入，原来那份保留。
    书架里的导入任务在重任务队列里一个个执行；同一时间用命令行往同一门课导入同一份文档时，
    正在拆页的那份会被当作残缺资料删掉，不要这样做。"""
    found = None
    for material in MaterialStore(library).list(course, [kind]):
        if material.source != document.source:
            continue
        if material.step_state("pages") != "done":
            remove_material(library, data_dir, material.id)
        elif found is None and _same_file(data_dir, material, document):
            found = material
    return found


def _same_file(data_dir: Path, material: Material, document: FoundDocument) -> bool:
    """书库里的副本和来源文件大小相同（几张图片合成的资料没有单个原文件，只按来源判断）。"""
    if document.is_images and len(document.paths) > 1:
        return True
    try:
        return (data_dir / material.path).stat().st_size == document.paths[0].stat().st_size
    except OSError:
        return False


def _import_one(
    store: MaterialStore, data_dir: Path, course: Course, kind: str, title: str, document: FoundDocument
) -> Material:
    material = store.add(course, kind, title, document.source)
    folder = material_dir(data_dir, material.id)
    try:
        stored = _store_file(document, folder)
        count = split_pages(stored, folder)
    except Exception:  # 导入失败时撤销这份资料，再照常抛出
        store.remove(material.id)
        shutil.rmtree(folder, ignore_errors=True)
        raise
    store.set_file(material.id, stored.relative_to(data_dir).as_posix(), count)
    store.set_step(material.id, "pages", "done", f"{count} 页")
    return store.get(material.id)


def _store_file(document: FoundDocument, folder: Path) -> Path:
    """复制进资料目录；几张图片先合成一份 PDF。"""
    folder.mkdir(parents=True, exist_ok=True)
    if document.is_images and len(document.paths) > 1:
        name = safe_relative(f"{document.title}.pdf") or Path("images.pdf")
        return images_to_pdf(document.paths, folder / name.name)
    source = document.paths[0]
    name = safe_relative(source.name) or Path(f"document{source.suffix.lower()}")
    destination = folder / name.name
    shutil.copyfile(source, destination)
    return destination


def split_pages(path: Path, folder: Path) -> int:
    """拆页：页面图片存为 pages/<页码>.png，文字存为 pages.json；返回页数。"""
    pages_dir = folder / "pages"
    pages_dir.mkdir(parents=True, exist_ok=True)
    texts = []
    for page in iter_pages(path, folder / "converted"):
        if page.image_png is not None:
            (pages_dir / f"{page.page_no}.png").write_bytes(page.image_png)
        texts.append({"page_no": page.page_no, "text": page.text, "has_images": page.has_images})
    (folder / "pages.json").write_text(json.dumps(texts, ensure_ascii=False), encoding="utf-8")
    return len(texts)


def cached_pages(folder: Path, page_nos: Sequence[int]) -> list[DocPage]:
    """读回拆页结果（只读需要的页）。"""
    wanted = set(page_nos)
    texts = json.loads((folder / "pages.json").read_text(encoding="utf-8"))
    pages = []
    for item in texts:
        if item["page_no"] in wanted:
            image = folder / "pages" / f"{item['page_no']}.png"
            png = image.read_bytes() if image.is_file() else None
            pages.append(DocPage(item["page_no"], item["text"], png, item["has_images"]))
    return pages


def mark_rematch(library: Library, store: MaterialStore, course: Course) -> list[int]:
    """课件类资料变了：这门课自动匹配（不是手动指定）的讲，下次运行时重新匹配课件。"""
    marked = []
    for lecture in library.lectures(course):
        if any(page.source == "manual" for page in store.lecture_pages(lecture.id)):
            continue
        if lecture.step_state("slides"):
            library.reset_steps(lecture.id, ["slides"])
            marked.append(lecture.id)
    return marked


def remove_material(library: Library, data_dir: Path, material_id: int) -> Material:
    store = MaterialStore(library)
    material = store.get(material_id)
    store.remove(material_id)
    shutil.rmtree(material_dir(data_dir, material_id), ignore_errors=True)
    return material


def pin_lecture_pages(library: Library, lecture_id: int, material: Material) -> None:
    """把这一讲固定对应到这份资料的全部页（`lec lecture add --slides` 用）。"""
    refs = [PageRef(material.id, page_no) for page_no in range(1, material.page_count + 1)]
    MaterialStore(library).set_lecture_pages(lecture_id, refs, "manual")
    library.reset_steps(lecture_id, ["slides"])


# ---------- 逐页识别 ----------


@dataclass
class DigestOutcome:
    pages: int = 0  # 本次识别的页数
    usage: Usage = field(default_factory=Usage)


def digest_material(cfg: AppConfig, library: Library, material: Material, report: Report = print) -> DigestOutcome:
    """识别还没识别的页（按批并发）；每批完成就写入书库。有批次失败时，其余批次照常保存，最后抛出第一个错误。"""
    store = MaterialStore(library)
    done = {digest.page_no for digest in store.pages(material.id)}
    pending = [page_no for page_no in range(1, material.page_count + 1) if page_no not in done]
    outcome = DigestOutcome()
    if not pending:
        store.set_step(material.id, "digest", "done", f"{material.page_count} 页")
        return outcome
    profile = cfg.profile_for_step("page_digest")
    folder = material_dir(cfg.data_dir, material.id)
    size = max(cfg.materials.digest_batch, 1)
    batches = [pending[i : i + size] for i in range(0, len(pending), size)]
    subject = library.course_by_id(material.course_id).settings.subject
    errors: list[BaseException] = []
    models: dict[str, None] = {}  # 实际作答的型号（主模型拒答时含备用型号）
    with ThreadPoolExecutor(max_workers=max(cfg.materials.digest_workers, 1)) as pool:
        # 线程池不继承 ContextVar；复制提交者上下文，让 job_id 等取消上下文随任务进入线程。
        futures = [
            pool.submit(contextvars.copy_context().run, _digest_batch, cfg, folder, batch, subject)
            for batch in batches
        ]
        for future in as_completed(futures):  # 谁先完成就先落库并回报进度，不被前面慢批次阻塞
            digests, calls = _result_or_error(future, errors)
            for used, usage in calls:  # 失败批次已花掉的用量也要记账（书库连接不能跨线程，所以在主线程写）
                library.log_call(None, "page_digest", used, usage, course_id=material.course_id)
                models.setdefault(used.model)
                outcome.usage = outcome.usage + usage
            if digests is None:
                continue
            store.save_pages(material.id, digests)
            outcome.pages += len(digests)
            report(f"「{material.title}」已识别 {len(done) + outcome.pages}/{material.page_count} 页")
    if errors:
        store.set_step(material.id, "digest", "failed", f"{type(errors[0]).__name__}: {errors[0]}")
        raise errors[0]
    store.set_step(material.id, "digest", "done", f"{material.page_count} 页（{'、'.join(models) or profile.model}）")
    return outcome


Calls = list[tuple[ModelProfile, Usage]]


def _digest_batch(cfg: AppConfig, folder: Path, batch: Sequence[int], subject: str) -> tuple[list[PageDigest], Calls]:
    """在线程里识别一批页；每批单独创建适配器，不在线程之间共用连接。返回结果和各次调用的（计费档案，用量）。"""
    provider = create_provider(cfg.profile_for_step("page_digest"))
    pages = cached_pages(folder, batch)
    calls: Calls = []
    try:
        digests, _ = digest_pages(provider, pages, subject=subject, batch_size=len(pages),
                                  effort=cfg.effort_for_step("page_digest"),
                                  on_call=lambda used, usage: calls.append((used, usage)))
    except Exception as exc:
        # 批次失败时把已收集的调用用量挂到异常上带回主线程记账
        exc.calls = calls  # type: ignore[attr-defined]
        raise
    return digests, calls


def _result_or_error(
    future: Future[tuple[list[PageDigest], Calls]], errors: list[BaseException]
) -> tuple[list[PageDigest] | None, Calls]:
    try:
        digests, calls = future.result()
    except Exception as exc:  # 记下错误，先保存其他批次的结果，并带出本批已花的用量
        errors.append(exc)
        return None, getattr(exc, "calls", [])
    return digests, calls


def digest_pending(
    cfg: AppConfig, library: Library, course: Course, kinds: Sequence[str] | None = None, report: Report = print
) -> list[Material]:
    """识别这门课里还没识别完的资料（kinds 限定类型），返回本次处理过的资料。"""
    return digest_materials(cfg, library, MaterialStore(library).list(course, kinds), report)


def digest_materials(
    cfg: AppConfig, library: Library, materials: Sequence[Material], report: Report = print
) -> list[Material]:
    """识别其中还没识别完的资料，返回本次处理过的资料。"""
    processed = []
    for listed in materials:
        if listed.step_state("digest") == "done":
            continue
        with material_held(cfg, library, listed, report) as material:
            if material is None or material.step_state("digest") == "done":
                continue
            report(f"识别资料「{material.title}」（{material.page_count} 页）…")
            digest_material(cfg, library, material, report)
            processed.append(material)
    return processed


@contextmanager
def material_held(cfg: AppConfig, library: Library, material: Material, report: Report) -> Iterator[Material | None]:
    """拿着这份资料的资料锁处理它（见 locks.py），给出重新读取的资料；等锁期间资料被删除了时给出 None。"""
    with hold(material_lock(cfg.data_dir, material.id),
              on_wait=lambda: report(f"等「{material.title}」的其他操作结束…")):
        found = MaterialStore(library).existing([material.id])
        yield found[0] if found else None
