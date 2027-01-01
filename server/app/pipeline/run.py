"""解析流水线：归一化 → 文档解析（ocr）→ 试卷分类 → 拆题 → Agent 精修 → 知识点 → 难度 → 查重。"""

import asyncio
import logging
import uuid
from typing import Any

from sqlalchemy import delete

from ..ai import status as ai_status
from ..config import get_settings
from ..db import DraftQuestion, ParseBlock, ParseJob, SessionLocal
from ..bank.library import auto_commit
from ..bank.similar import dedupe_job
from ..files.storage import ObjectStore, get_store
from ..ai.usage import current_job
from . import answer_sheet, difficulty, question_agent, structure_agent
from .classify import classify
from .docx_pdf import docx_to_pdf, locate_blocks
from ..files.original_pdf import cache_key as original_cache_key
from .files import normalize, pdf_page_count, render_pages
from .knowledge import tag_job
from .ir import Block
from ..ai.llm import LLMError
from .parsers.router import AllParsersFailed, build_parser, parse_with_fallback
from .segment import segment, units_from_blocks
from .vision import page_input

log = logging.getLogger(__name__)

# 各阶段在总进度中的区间
SPAN = {"ocr": (0, 35), "classify": (35, 40), "segment": (40, 55), "agent": (55, 88), "knowledge": (88, 92),
        "difficulty": (92, 94), "dedupe": (94, 100)}


class UserFacingError(Exception):
    """可直接展示给用户的失败原因。"""


class JobContext:
    def __init__(self, job_id: str):
        self.job_id = job_id

    def update(self, **fields: Any) -> None:
        with SessionLocal() as s:
            job = s.get(ParseJob, self.job_id)
            if job is None:
                raise UserFacingError("任务已被删除")
            for k, v in fields.items():
                setattr(job, k, v)
            s.commit()

    def stage(self, stage: str, status: str, note: str | None = None) -> None:
        with SessionLocal() as s:
            job = s.get(ParseJob, self.job_id)
            assert job is not None
            stages = [dict(x) for x in job.stages]
            for x in stages:
                if x["stage"] == stage:
                    x["status"] = status
                    x["note"] = note
            job.stages = stages
            lo, hi = SPAN[stage]
            job.progress = max(job.progress, hi if status in ("done", "skipped") else lo)
            s.commit()

    def progress(self, stage: str, fraction: float) -> None:
        lo, hi = SPAN[stage]
        pct = int(lo + (hi - lo) * max(0.0, min(1.0, fraction)))
        with SessionLocal() as s:
            job = s.get(ParseJob, self.job_id)
            if job and pct > job.progress:
                job.progress = pct
                s.commit()


def _union(boxes: list[list[float]]) -> list[float]:
    return [min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)]


def _regions(block_ids: list[str], blocks: dict[str, Block]) -> list[dict]:
    by_page: dict[int, list[list[float]]] = {}
    for bid in block_ids:
        b = blocks[bid]
        by_page.setdefault(b.page, []).append(list(b.bbox))
    return [{"page": p, "bbox": [round(v, 4) for v in _union(bs)]} for p, bs in sorted(by_page.items())]


def _meta_note(meta: dict) -> str:
    parts = [meta.get("stage"), meta.get("subject"), (meta.get("paper_type") or "").replace("考试", "")]
    return " · ".join(p for p in parts if p) or "未识别"


# 同时上传的文件数（对象存储为网络请求，逐个上传较慢）
PUT_CONCURRENCY = 8
PAGE_BATCH = 4


async def put_all(store: ObjectStore, items: list[tuple[str, bytes]]) -> None:
    """在线程中保存文件，不阻塞事件循环（Worker 心跳等在同一事件循环中）。"""
    sem = asyncio.Semaphore(PUT_CONCURRENCY)

    async def one(key: str, data: bytes) -> None:
        async with sem:
            await asyncio.to_thread(store.put, key, data)

    await asyncio.gather(*(one(k, d) for k, d in items))


async def run_job(job_id: str) -> None:
    settings = get_settings()
    store = get_store()
    ctx = JobContext(job_id)
    with SessionLocal() as s:
        job = s.get(ParseJob, job_id)
        if job is None or job.status in ("cancelled", "done"):
            return  # 排队期间被取消，或重启恢复时已完成
        files_info = list(job.file_keys)
        options = dict(job.options)
        kind = job.kind
        file_type = job.file_type
        file_name = job.file_name
    ctx.update(status="running", error=None, progress=0, answer_sheet=None)
    warnings: list[str] = []

    # ---- ocr：文档解析 ----
    ctx.stage("ocr", "running")
    files = [(f["name"], await asyncio.to_thread(store.get, f["key"])) for f in files_info]
    src = await asyncio.to_thread(normalize, files)
    del files  # 图片合成 PDF 后，不再保留整组原图。

    async def on_progress(frac: float) -> None:
        ctx.progress("ocr", frac * 0.9)

    async def ocr(exclude: tuple[str, ...] = ()) -> tuple[Any, list[str], dict[str, Block], str]:
        """解析文档并保存版面单元、配图与页面图。exclude 中的引擎跳过（本地解析无法识别时改用 MinerU）。"""
        names = settings.docx_parser_chain if src.kind == "docx" else settings.parser_chain
        parsers = [build_parser(n, settings) for n in names if n not in exclude] if exclude else None
        if parsers == []:
            raise UserFacingError("没有可用的解析引擎")
        try:
            doc, parser, w = await parse_with_fallback(
                src, ocr=options.get("ocr", True) or file_type == "image", settings=settings,
                on_progress=on_progress, parsers=parsers,
            )
        except AllParsersFailed as e:
            raise UserFacingError(str(e)) from e
        warnings.extend(w)
        if doc.pdf is None and src.kind == "docx":
            # 本地解析的 Word 没有版面：转成 PDF 供查看原图，并按文字定位各单元的实际页码与区域
            pdf = await asyncio.to_thread(docx_to_pdf, src.data)
            if pdf:
                await asyncio.to_thread(locate_blocks, pdf, doc.blocks)
                doc.pdf, doc.page_count = pdf, await asyncio.to_thread(pdf_page_count, pdf)
                # 保存转换后的 PDF，试卷库中预览原卷时直接使用
                await put_all(store, [(original_cache_key(job_id), pdf)])
        page_count = doc.page_count or (pdf_page_count(doc.pdf) if doc.pdf else 0)

        block_ids = [f"b{job_id}_{b.seq}" for b in doc.blocks]
        blocks_by_id = dict(zip(block_ids, doc.blocks))
        image_keys = {bid: f"jobs/{job_id}/blocks/{bid}.{b.image_ext}" for bid, b in blocks_by_id.items() if b.image}
        # 先保存图片再写入版面单元：题目引用的配图一定已存在
        await put_all(store, [(image_keys[bid], blocks_by_id[bid].image) for bid in image_keys])
        with SessionLocal() as s:
            s.execute(delete(DraftQuestion).where(DraftQuestion.job_id == job_id))
            s.execute(delete(ParseBlock).where(ParseBlock.job_id == job_id))
            for bid, b in blocks_by_id.items():
                s.add(ParseBlock(id=bid, job_id=job_id, seq=b.seq, page=b.page, bbox=list(b.bbox), type=b.type,
                                 content=b.content, image_key=image_keys.get(bid), score=b.score))
            s.commit()
        if doc.pdf:
            if "解析结果不含原始 PDF，无法查看原图" in warnings:
                warnings.remove("解析结果不含原始 PDF，无法查看原图")
            pdf_pages = await asyncio.to_thread(pdf_page_count, doc.pdf)
            for start in range(0, pdf_pages, PAGE_BATCH):
                pages = await asyncio.to_thread(render_pages, doc.pdf, settings.page_dpi, start, start + PAGE_BATCH)
                await put_all(store, [(f"jobs/{job_id}/pages/{i}.png", png)
                                      for i, png in enumerate(pages, start + 1)])
                del pages  # 每批上传完释放 PNG，避免后续渲染时保留上一批。
        elif "解析结果不含原始 PDF，无法查看原图" not in warnings:
            warnings.append("解析结果不含原始 PDF，无法查看原图")
        ctx.update(parser=parser, page_count=page_count)
        ctx.stage("ocr", "done", f"识别 {page_count} 页")
        return doc, block_ids, blocks_by_id, parser

    doc, block_ids, blocks_by_id, parser = await ocr()

    # ---- classify：试卷分类 ----
    ctx.stage("classify", "running")
    head = "\n".join(b.text for b in doc.blocks if b.page == 1 and b.type in ("text", "title"))[:3000]
    scope = options.get("subject")
    meta, w = await classify(head, settings, file_name=file_name, scope=scope or "")
    warnings += w
    if scope and meta.subject and meta.subject != scope:
        raise UserFacingError(f"识别学科为{meta.subject}，与上传学科{scope}不一致，请切换学科后上传")
    if scope and not meta.subject:
        meta.subject = scope
    meta_dict = meta.model_dump()
    ctx.update(meta=meta_dict)
    ctx.stage("classify", "done", _meta_note(meta_dict))

    # ---- segment：拆题 ----
    ctx.stage("segment", "running")
    units = units_from_blocks(doc.blocks, block_ids)
    if kind != "eval" and await answer_sheet.is_sheet(file_name, units, settings):
        # 只有参考答案：不拆题，提取答案后填入对应的原卷
        try:
            answers = await answer_sheet.read_sheet(units, settings)
        except LLMError as e:
            log.warning("任务 %s 提取参考答案失败：%s", job_id, e)
            raise UserFacingError("识别为参考答案，但未能提取出各题答案，请重试") from e
        ctx.update(answer_sheet={"answers": answers, "papers": []})
        ctx.stage("segment", "done", f"参考答案 · {len(answers)} 题")
        for st in ("agent", "knowledge", "difficulty", "dedupe"):
            ctx.stage(st, "skipped")
        await answer_sheet.link(job_id, settings)
        ctx.update(status="done", progress=100, warnings=warnings)
        return
    use_agent = settings.agent_enabled and settings.llm_enabled and options.get("agent", True)
    review = structure_agent.reviewer(
        settings, (lambda page: page_input(job_id, page)) if settings.vision_enabled else None,
        on_note=lambda note: ctx.stage("segment", "running", note)) if use_agent else None
    seg = await segment(units, settings, with_answer=options.get("answer", True), review=review)
    if not seg.questions and parser == "docx":
        # 本地解析的内容识别不出题目（如排版特殊、题号是图片）：改用解析链中的其他引擎（MinerU）重新识别
        log.info("任务 %s 本地 Word 解析未识别到题目，改用其他解析引擎", job_id)
        warnings.append("本地 Word 解析未识别到题目，已改用 MinerU 识别")
        ctx.stage("ocr", "running")
        doc, block_ids, blocks_by_id, parser = await ocr(exclude=("docx",))
        ctx.stage("segment", "running")
        units = units_from_blocks(doc.blocks, block_ids)
        seg = await segment(units, settings, with_answer=options.get("answer", True), review=review)
    warnings += seg.warnings
    if not seg.questions:
        # AI 不可用时规则拆不出题，不代表文件有问题：标为未完成，恢复后可重试
        raise UserFacingError(ai_status.UNFINISHED_ERROR if ai_status.is_down(settings)
                              else "未识别到题目，请确认上传的是试卷，或检查题号格式")
    coefs = difficulty.estimate(seg.questions)
    flags: dict[str, list[str]] = {}
    with SessionLocal() as s:
        for i, (q, coef) in enumerate(zip(seg.questions, coefs), 1):
            # 阅读材料的配图排在题目配图之前；原图区域先题目后材料（页码取题目所在页）
            regions = _regions(q.unit_ids, blocks_by_id) + _regions(q.material_unit_ids, blocks_by_id)
            images = [f"jobs/{job_id}/blocks/{bid}.{blocks_by_id[bid].image_ext}"
                      for bid in q.material_unit_ids + q.unit_ids if blocks_by_id[bid].image]
            qid = "q" + uuid.uuid4().hex[:20]
            flags[qid] = q.flags
            s.add(DraftQuestion(
                id=qid, job_id=job_id, no=i, type=q.type, score=q.score,
                page=regions[0]["page"] if regions else 1, stem=q.stem, material=q.material, options=q.options,
                answer=q.answer,
                answer_source="paper" if q.answer else None, analysis_source="paper" if q.analysis else None,
                analysis=q.analysis, knowledge_points=[], coef=coef, difficulty_source="baseline", confidence=q.confidence,
                block_ids=q.unit_ids, regions=regions, images=images, duplicate_of=None, status="draft",
            ))
        s.commit()
    ctx.stage("segment", "done", f"{len(seg.questions)} 道题" + ("" if seg.used_llm else "（规则）"))

    # ---- agent：逐题精修（排版、核对答案、讲解）；放在知识点、查重之前，后续步骤使用整理好的题目 ----
    if not options.get("agent", True) or not settings.agent_enabled:
        ctx.stage("agent", "skipped")
    elif not settings.llm_enabled:
        ctx.stage("agent", "skipped", "未配置大模型")
    elif not seg.used_llm:
        # 规则拆题的结果未经核对（多为大模型不可用），逐题精修没有意义
        ctx.stage("agent", "skipped", "拆题未经大模型核对")
    else:
        ctx.stage("agent", "running", f"0 / {len(seg.questions)} 题")

        def on_question(done: int, total: int) -> None:
            ctx.stage("agent", "running", f"{done} / {total} 题")
            ctx.progress("agent", done / total)

        refined = await question_agent.refine_job(job_id, flags=flags, with_answer=options.get("answer", True),
                                                  on_progress=on_question)
        ctx.stage("agent", "done", refined.note())
        if refined.failed:
            warnings.append(f"{refined.failed} 道题未完成 Agent 精修，已保留原识别结果")

    # ---- knowledge：知识点标注（同一次调用给出难度评估） ----
    ai_difficulty: dict[str, float] | None = None
    if not options.get("knowledge", True):
        ctx.stage("knowledge", "skipped")
    elif not settings.llm_enabled:
        ctx.stage("knowledge", "skipped", "未配置大模型")
    else:
        ctx.stage("knowledge", "running")
        r = await tag_job(job_id)
        ai_difficulty = r.difficulty
        note = f"{r.kinds} 个知识点" if r.tagged else "未能标注"
        if r.tree_name:
            note += f" · {r.tree_name}" + (f"（{r.unmatched} 个不在知识树中）" if r.unmatched else "")
        ctx.stage("knowledge", "done", note)
        if r.tagged < len(seg.questions):
            warnings.append(f"{len(seg.questions) - r.tagged} 道题未能标注知识点，可在核对页重新标注")

    # ---- difficulty：难度评估（大模型 + 基线，可校准） ----
    ctx.stage("difficulty", "running")
    if ai_difficulty is None and settings.llm_enabled:
        with SessionLocal() as s:
            meta_now = dict(s.get(ParseJob, job_id).meta or {})  # type: ignore[union-attr]
        ai_difficulty = await difficulty.estimate_ai(job_id, meta_now)
    n_ai = difficulty.apply(job_id, ai_difficulty or {})
    ctx.stage("difficulty", "done", f"AI 评估 {n_ai} 题" if n_ai else "基线估计")

    # ---- dedupe：与校本题库查重（评测任务不查重） ----
    if options.get("dedupe", True) and kind != "eval":
        ctx.stage("dedupe", "running")
        with SessionLocal() as s:
            dup = await dedupe_job(s, job_id)
        ctx.stage("dedupe", "done", f"{dup} 道疑似重复" if dup else "未发现重复")
    else:
        ctx.stage("dedupe", "skipped")

    # ---- 自动入库：可以使用的题直接保存到题库，存疑的由每日巡检复查（评测任务不入库） ----
    if settings.auto_commit and kind != "eval":
        try:
            with SessionLocal() as s:
                job = s.get(ParseJob, job_id)
                res = auto_commit(s, job, settings.auto_commit_require_answer, settings.auto_commit_rule_only)
                s.commit()
            warnings.append(res.note())
        except Exception:  # noqa: BLE001 — 自动入库失败不影响解析结果，题目仍可人工入库
            log.exception("任务 %s 自动入库失败", job_id)
            warnings.append("自动入库失败，请人工入库")
    # 以前上传过本卷的参考答案时填入。完成后再查一次：答案可能正好在此期间识别完（那时本卷还未完成，对方找不到）
    tried = await answer_sheet.link(job_id, settings) if kind != "eval" else set()
    ctx.update(status="done", progress=100, warnings=warnings)
    if kind != "eval":
        await answer_sheet.link(job_id, settings, exclude=tried)


async def run_job_safely(job_id: str) -> None:
    ctx = JobContext(job_id)
    # 本任务内的大模型 / MinerU 调用都记到该任务名下
    current_job.set(job_id)
    try:
        await run_job(job_id)
    except UserFacingError as e:
        _fail(ctx, str(e))
    except ValueError as e:  # 文件格式校验等
        _fail(ctx, str(e))
    except Exception:
        log.exception("解析任务 %s 异常", job_id)
        _fail(ctx, "解析服务内部错误，请稍后重试")


def _fail(ctx: JobContext, message: str) -> None:
    with SessionLocal() as s:
        job = s.get(ParseJob, ctx.job_id)
        if job is None:
            return
        job.status = "failed"
        job.error = message
        job.stages = [dict(x, status="failed") if x["status"] == "running" else dict(x) for x in job.stages]
        s.commit()


async def run_knowledge_task(job_id: str) -> None:
    """为已解析的试卷补标知识点（如解析时未启用大模型）。进度体现在 knowledge 阶段的状态上。"""
    current_job.set(job_id)
    ctx = JobContext(job_id)
    try:
        r = await tag_job(job_id, only_missing=True)
        note = f"补标 {r.tagged} 题 · {r.kinds} 个知识点" if r.tagged else "未能标注"
        if r.tree_name:
            note += f" · {r.tree_name}"
        ctx.stage("knowledge", "done", note)
    except Exception:
        log.exception("知识点标注任务 %s 异常", job_id)
        ctx.stage("knowledge", "failed", "标注失败，请重试")
