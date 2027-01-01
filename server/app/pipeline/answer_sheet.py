"""只有参考答案、没有题目的文件（如「…-答案.docx」）：提取各题答案，填入对应的原卷，而不是把答案拆成题目。

1. maybe_sheet：文件名或开头像参考答案时，才请大模型判断（「试题答案」中也有不少是带答案的完整试卷）。
2. read_sheet：按印刷题号提取答案。答案必须能在原文中找到，找不到时改用原文，避免大模型改写。
3. link：按名称找到原卷，核对题号与题型，再由大模型复核是否为同一份试卷、逐题是否对得上，
   只填写空着的答案。填入后仍为草稿，由老师核对入库。
原卷与答案的上传顺序不限：答案识别后查找已有的原卷，原卷解析后查找已有的答案。
"""

import asyncio
import json
import logging
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Settings
from ..db import BankQuestion, DraftQuestion, ParseBlock, ParseJob, SessionLocal
from ..ai.llm import LLMError, prompt, structured
from .outputs import SheetKind, SheetMatch, SheetOutput
from .segment import COMPACT_ANSWER_RE, IMAGE_MARK, Q_START_RE, Unit, join_lines, split_inline_answer
from .typeset import canonical

log = logging.getLogger(__name__)

HEAD_UNITS = 12
_NO_ANSWER_RE = re.compile(r"[无没不][有含带附]?答案")
_NAME_RE = re.compile(r"答案|评分(?:标准|参考|细则|说明)|参考解答")
# 正文开头：不含「所有答案必须填在答题卡」这类考试说明，也不含解析版每题后的【答案】
_HEAD_RE = re.compile(r"参考答案|试题答案|答案(?:及|与|和)|评分(?:标准|参考|细则|说明)|参考解答|答案\s*$")

KIND_PROMPT = prompt("""下面是一份中小学试卷相关文件的文件名和开头内容。判断它是哪一种，只输出 JSON：{"answersOnly": true 或 false}
- true：只有参考答案、解析或评分标准，没有印出题目（看不到完整的题干和选项）。
- false：印有题目。题目后面附有答案或解析、答案写在题目的括号里，都属于 false。
文件名带有「答案」不代表只有答案，以内容为准。""", template=False)

READ_PROMPT = prompt("""你是中国中小学试卷的结构化助手。输入是一份参考答案（没有题目）按阅读顺序排列的版面单元（id、文本），
请提取每道题的答案，只输出 JSON：
{"answers":[{"no":1,"answer":"C","units":["u2"]},{"no":15,"answer":"热传递；熔点","units":["u8"]}]}
1. no 为答案中印出的题号。答案表格按列对应题号；一个单元中有多道题时分别列出。
2. answer 照抄原文，不要改写、计算或补充；多个空用「；」分隔，有小问时写成「（1）…；（2）…」；去掉「2分」等评分标注。
   选择题只写选项字母。解答题写各小问的最终结论。
3. units 为该题答案与解析所在的全部单元 id，按原顺序；[图] 单元紧跟在哪道题后面就属于哪道题。
4. 答案只有图片的题（如作图题）answer 写空字符串，不要猜测。""", template=False)

MATCH_PROMPT = prompt("""下面是一份试卷的题目，以及另一份文件中相同题号的参考答案。判断它们是不是同一份试卷，只输出 JSON：
{"same": true 或 false, "mismatched": [答案与题目对不上的题号]}
- 逐题核对答案是否在回答该题：填空的空数与所填内容、小问个数、物理量与单位、涉及的器材和情境是否一致；
  选择题检查所选选项是否明显错误。
- 学校、地区、年级、考试次数明显不同，或多数题对不上时 same 为 false。
- 题目文字可能不完整或缺少配图，不能确定时不要列入 mismatched。""", template=False)


@dataclass
class Paper:
    """参与匹配的一份文件（答案或原卷）。"""

    id: str
    file_name: str
    title: str


# ---------------- 识别与提取 ----------------

def maybe_sheet(file_name: str, units: list[Unit]) -> bool:
    if _NAME_RE.search(_NO_ANSWER_RE.sub("", Path(file_name).stem)):
        return True
    return any(_HEAD_RE.search(_NO_ANSWER_RE.sub("", u.text)) for u in units[:HEAD_UNITS] if len(u.text) <= 80)


async def is_sheet(file_name: str, units: list[Unit], settings: Settings) -> bool:
    if not settings.llm_enabled or not maybe_sheet(file_name, units):
        return False
    head = "\n".join(u.text[:200] for u in units[:60])[:4000]
    try:
        out = await structured(KIND_PROMPT, {"input": f"文件名：{file_name}\n\n{head}"}, SheetKind, settings,
                               purpose="answer_sheet")
    except LLMError as e:
        log.warning("参考答案判断失败，按试卷处理：%s", e)
        return False
    return out.answersOnly


def _table_keys(text: str) -> dict[int, str]:
    """答案表格：一组题号后跟同样数量的选项字母，可有多组。"""
    keys: dict[int, str] = {}
    nos: list[int] = []
    letters: list[str] = []

    def flush() -> None:
        if nos and len(nos) == len(letters):
            keys.update(zip(nos, letters))
        nos.clear()
        letters.clear()

    for tok in text.split():
        if tok.isdigit():
            if letters:
                flush()
            nos.append(int(tok))
        elif re.fullmatch(r"[A-H]{1,5}", tok):
            letters.append(tok)
    flush()
    return keys


def _choice_keys(units: list[Unit]) -> dict[int, str]:
    """能按规则确定的选择题答案：答案表格，以及「1-5 BCCAC」。"""
    keys: dict[int, str] = {}
    for u in units:
        if u.type == "table":
            keys.update(_table_keys(u.text))
            continue
        for m in COMPACT_ANSWER_RE.finditer(u.text):
            start, end, letters = int(m.group(1)), int(m.group(2)), re.findall(r"[A-H]", m.group(3))
            if end - start + 1 == len(letters):
                keys.update(zip(range(start, end + 1), letters))
    return keys


# 评分标注：（2分）、行末的「 2分」
_POINTS_RE = re.compile(r"[（(]\s*\d+(?:\.\d+)?\s*分\s*[)）]|\s\d+\s*分(?=\s|$)")


def _plain(text: str) -> str:
    """比对用：只留汉字、字母和数字。"""
    return re.sub(r"\\[a-zA-Z]+|[^0-9A-Za-z一-鿿]", "", unicodedata.normalize("NFKC", text))


def _faithful(answer: str, source: str) -> bool:
    src = _plain(source)
    parts = [_plain(p) for p in re.split(r"[；;\n]|[（(]\d+[)）]|[①-⑩]", answer)]
    return all(p in src for p in parts if p)


def _entry(no: int, answer: str, units: list[Unit], shared: set[str], keys: dict[int, str]) -> dict[str, Any]:
    image = any(u.type == "image" for u in units)
    if no in keys:
        return {"no": no, "answer": keys[no], "analysis": None, "image": False}
    own = [u for u in units if u.id not in shared and u.type != "image"]
    raw = join_lines([u.text for u in own])
    raw = _POINTS_RE.sub("", Q_START_RE.sub("", raw, count=1)).strip()
    answer = _POINTS_RE.sub("", answer).strip()
    if re.fullmatch(r"[A-H][\sA-H,，、]*", answer):
        answer = re.sub(r"[^A-H]", "", answer)
    if answer and not _faithful(answer, _POINTS_RE.sub("", "\n".join(u.text for u in units))):
        # 与原文对不上：整段照用原文；与其他题同在一段时无法分开，留给老师
        answer = raw
    inline, _, analysis = split_inline_answer(raw)
    if not analysis and len(_plain(inline)) > 1.5 * len(_plain(answer)):
        analysis = inline
    if not _plain(answer.replace(IMAGE_MARK, "")):
        answer = ""
    return {"no": no, "answer": answer or None, "analysis": analysis if answer else None, "image": image}


async def read_sheet(units: list[Unit], settings: Settings) -> list[dict[str, Any]]:
    """[{no, answer, analysis, image}]，按题号排列；image 为答案中有图片（系统只保存文字）。"""
    known = {u.id: u for u in units}
    alias = {f"u{i}": u.id for i, u in enumerate(units, 1)}
    payload = json.dumps([{"id": a, "t": known[i].text[:800]} for a, i in alias.items()], ensure_ascii=False)

    def check(out: SheetOutput) -> list[dict[str, Any]]:
        items = [(x.no, x.answer.strip(), [known[alias[i]] for i in x.units if i in alias]) for x in out.answers
                 if x.no is not None and 0 < x.no < 200]
        if not items:
            raise ValueError("没有提取到任何题号的答案")
        seen: set[str] = set()
        shared: set[str] = set()
        for _, _, us in items:
            for u in us:
                (shared if u.id in seen else seen).add(u.id)
        keys = _choice_keys(units)
        result: dict[int, dict[str, Any]] = {}
        for no, answer, us in items:
            result.setdefault(no, _entry(no, answer, us, shared, keys))
        for no, letters in keys.items():
            result.setdefault(no, _entry(no, letters, [], shared, keys))
        return [result[no] for no in sorted(result)]

    return await structured(READ_PROMPT, {"input": payload}, SheetOutput, settings, purpose="answer_sheet", check=check)


# ---------------- 查找原卷 ----------------

MIN_NAME_SCORE = 0.75
MAX_CANDIDATES = 3
_NAME_NOISE_RE = re.compile(
    r"精品解析|参考答案|试题答案|答案|评分标准|评分参考|解析版|原卷版|学生版|教师版|修改版|试题|试卷|练习卷|word版?|"
    r"[(（]\d+[)）]|(?:及|与|和)(?=$|[-_ ])|[^0-9A-Za-z一-鿿]", re.I)
_GRADES = {"初一": "7年级", "初二": "8年级", "初三": "9年级", "高一": "10年级", "高二": "11年级", "高三": "12年级"}
_CN_DIGITS = {c: str(i) for i, c in enumerate("一二三四五六七八九", 1)}


def name_key(name: str) -> str:
    name = unicodedata.normalize("NFKC", name)
    for k, v in _GRADES.items():
        name = name.replace(k, v)
    name = re.sub(r"(?<=\d)[^0-9A-Za-z一-鿿]+(?=\d)", "年", name)  # 「2025-2026」去掉连字符后不能连成一个数
    name = _NAME_NOISE_RE.sub("", name)
    return re.sub(r"[一二三四五六七八九]", lambda m: _CN_DIGITS[m.group()], name)


def _conflict(a: str, b: str) -> bool:
    """名称中的数字（年份、年级、第几周 / 次）或上下学期不一致。"""
    for pat in (r"\d+", r"(?<=[\d级期年])[上下]|[上下](?=学期|册)"):
        # 按个数比较：「九上第9周」与「九上第8周」都有 9，但各有对方没有的数字
        x, y = Counter(re.findall(pat, a)), Counter(re.findall(pat, b))
        if x - y and y - x:
            return True
    return False


def name_score(a: Paper, b: Paper) -> float:
    fa, fb = name_key(Path(a.file_name).stem), name_key(Path(b.file_name).stem)
    ta, tb = name_key(a.title), name_key(b.title)
    if _conflict(fa, fb) or _conflict(ta, tb):
        return 0.0
    best = 0.0
    for x, y in ((fa, fb), (ta, tb), (fa, tb), (ta, fb)):
        if len(x) >= 4 and len(y) >= 4 and not _conflict(x, y):
            m = SequenceMatcher(None, x, y, autojunk=False)
            if m.quick_ratio() > best:
                best = max(best, m.ratio())
    return best


def _candidates(job_id: str, exclude: set[str]) -> tuple[bool, list[str]]:
    """(本任务是否为参考答案, 名称相近的另一方任务，最相近的在前)。"""
    with SessionLocal() as s:
        job = s.get(ParseJob, job_id)
        if job is None:
            return False, []
        mine = Paper(job.id, job.file_name, (job.meta or {}).get("title") or "")
        subject = (job.meta or {}).get("subject") or ""
        is_answers = job.answer_sheet is not None
        rows = s.execute(select(ParseJob.id, ParseJob.file_name, ParseJob.meta).where(
            ParseJob.school_id == job.school_id, ParseJob.kind.is_(None), ParseJob.status == "done", ParseJob.id != job_id,
            ParseJob.answer_sheet.is_(None) if is_answers else ParseJob.answer_sheet.is_not(None),
        ).order_by(ParseJob.created_at.desc())).all()
    scored = []
    for i, file_name, meta in rows:
        meta = meta or {}
        if i in exclude or (subject and meta.get("subject") and meta["subject"] != subject):
            continue
        score = name_score(mine, Paper(i, file_name, meta.get("title") or ""))
        if score >= MIN_NAME_SCORE:
            scored.append((score, i))
    scored.sort(key=lambda x: -x[0])  # 稳定排序：分数相同时最近上传的在前
    return is_answers, [i for _, i in scored[:MAX_CANDIDATES]]


# ---------------- 核对与填入 ----------------

# 答案中能在原卷找到对应题的比例，以及题型不符、大模型认为对不上的比例上限
MIN_COVERAGE = 0.7
MAX_MISMATCH = 0.2


def printed_numbers(s: Session, qs: list[DraftQuestion]) -> dict[int, DraftQuestion]:
    """原卷印刷的题号 → 题。拆题漏题时系统编号会错位，不能用来对应答案。"""
    ids = [i for q in qs for i in (q.block_ids or [])]
    texts = dict(s.execute(select(ParseBlock.id, ParseBlock.content).where(ParseBlock.id.in_(ids))).all()) if ids else {}
    nos: list[int | None] = []
    for q in qs:
        m = next((m for i in (q.block_ids or [])[:4] if (m := Q_START_RE.match(texts.get(i) or ""))), None)
        nos.append(int(m.group(1)) if m else None)
    # 题号未识别到，但前后题号正好空出一个时可以确定
    for i in range(1, len(nos) - 1):
        if nos[i] is None and nos[i - 1] is not None and nos[i + 1] == nos[i - 1] + 2:
            nos[i] = nos[i - 1] + 1
    return {no: q for no, q in zip(nos, qs) if no is not None and nos.count(no) == 1}


def type_mismatch(q: DraftQuestion, answer: str) -> bool:
    letters = re.fullmatch(r"[A-H]+", answer)
    if q.type in ("单选题", "多选题"):
        return not letters or (q.type == "单选题" and len(answer) > 1) or \
            bool(q.options and any(ord(c) - 65 >= len(q.options) for c in answer))
    return False


Pairs = list[tuple[int, DraftQuestion, str]]


def pair_up(s: Session, answers: list[dict[str, Any]], paper_id: str) -> tuple[Pairs, set[int]] | None:
    """([(题号, 原卷的题, 答案)], 题型不符的题号)；题号或题型大多对应不上时为 None。"""
    qs = list(s.scalars(select(DraftQuestion).where(DraftQuestion.job_id == paper_id).order_by(DraftQuestion.no)))
    by_no = printed_numbers(s, qs)
    pairs = [(a["no"], by_no[a["no"]], a["answer"]) for a in answers if a["no"] in by_no and a["answer"]]
    found = sum(a["no"] in by_no for a in answers)
    wrong = {no for no, q, a in pairs if type_mismatch(q, a)}
    if not pairs or found < MIN_COVERAGE * len(answers) or len(wrong) > MAX_MISMATCH * len(pairs):
        return None
    return pairs, wrong


async def verify(sheet: Paper, paper: Paper, pairs: Pairs, wrong: set[int], settings: Settings) -> set[int] | None:
    """请大模型复核：返回对不上的题号（含题型不符的）；不是同一份试卷时为 None。"""
    rows = [{"no": no, "type": q.type, "q": q.stem[:240], "options": [str(o)[:40] for o in q.options or []],
             "answer": a[:160]} for no, q, a in pairs]
    payload = json.dumps({"试卷": [paper.file_name, paper.title], "答案": [sheet.file_name, sheet.title],
                          "questions": rows}, ensure_ascii=False)
    out = await structured(MATCH_PROMPT, {"input": payload}, SheetMatch, settings, purpose="answer_sheet")
    bad = wrong | (set(out.mismatched) & {no for no, _, _ in pairs})
    if not out.same or len(bad) > MAX_MISMATCH * len(pairs):
        log.info("参考答案「%s」与「%s」不是同一份试卷（对不上 %s）", sheet.file_name, paper.file_name, sorted(bad))
        return None
    return bad


def _fillable(q: DraftQuestion) -> bool:
    """缺少答案的草稿题；AI 给出的答案（包括已自动入库的）也由参考答案取代。"""
    return q.answer_source == "ai" or (q.status == "draft" and not (q.answer or "").strip())


def _fill(s: Session, q: DraftQuestion, sheet: dict[str, Any]) -> None:
    same = canonical(q.answer or "") == canonical(sheet["answer"])
    note = "参考答案中有图片，请对照原文件补充" if sheet["image"] else None
    if sheet["analysis"]:
        analysis, source = sheet["analysis"], "paper"
    elif q.analysis_source == "ai" and not same and q.type in ("单选题", "多选题"):
        analysis, source = None, None  # AI 讲解得出的是另一个选项
    else:
        analysis, source = q.analysis, q.analysis_source
        if source == "ai" and not same:
            note = note or "讲解由 AI 按自己的答案写成，请对照参考答案核对"
    rows = [q]
    if q.status == "saved":
        rows += s.scalars(select(BankQuestion).where(BankQuestion.source_draft_id == q.id))
    for row in rows:
        row.answer, row.answer_source, row.answer_note = sheet["answer"], "paper", note
        row.analysis, row.analysis_source = analysis, source
        if isinstance(row, BankQuestion) and not same:
            # 答案有变化：需重新审核，并尽快巡检补上讲解
            row.reviewed_at = row.reviewed_by = row.audited_at = None


async def _link(sheet_id: str, paper_id: str, settings: Settings) -> None:
    with SessionLocal() as s:
        sheet, paper = s.get(ParseJob, sheet_id), s.get(ParseJob, paper_id)
        if sheet is None or paper is None or not sheet.answer_sheet:
            return
        answers = {a["no"]: a for a in sheet.answer_sheet["answers"]}
        matched = pair_up(s, sheet.answer_sheet["answers"], paper_id)
        if matched is None:
            return
        pairs, wrong = matched
        todo = {no: q.id for no, q, _ in pairs if _fillable(q)}
        names = [Paper(j.id, j.file_name, (j.meta or {}).get("title") or "") for j in (sheet, paper)]
    if not todo:
        return
    bad = await verify(*names, pairs, wrong, settings)
    if bad is None:
        return
    with SessionLocal() as s:
        filled = []
        for no, qid in todo.items():
            q = s.get(DraftQuestion, qid, with_for_update=True)
            # 复核期间老师可能已填写、入库或删除
            if no in bad or q is None or not _fillable(q):
                continue
            _fill(s, q, answers[no])
            filled.append(no)
        sheet = s.get(ParseJob, sheet_id, with_for_update=True)
        if sheet is not None and sheet.answer_sheet:
            papers = [p for p in sheet.answer_sheet.get("papers", []) if p["jobId"] != paper_id]
            papers.append({"jobId": paper_id, "fileName": names[1].file_name, "filled": filled, "mismatched": sorted(bad)})
            sheet.answer_sheet = {**sheet.answer_sheet, "papers": papers}
        s.commit()
    log.info("参考答案「%s」填入「%s」%d 题", *(n.file_name for n in names), len(filled))


async def link(job_id: str, settings: Settings, exclude: set[str] | None = None) -> set[str]:
    """为参考答案查找原卷，或为缺少答案的原卷查找参考答案，并填入。返回已尝试的任务；失败只记日志，不影响解析结果。"""
    tried: set[str] = set()
    if not settings.llm_enabled:
        return tried
    try:
        is_answers, ids = await asyncio.to_thread(_candidates, job_id, exclude or set())
        for other in ids:
            tried.add(other)
            try:
                await _link(*((job_id, other) if is_answers else (other, job_id)), settings)
            except LLMError as e:
                log.warning("参考答案复核失败：%s", e)
    except Exception:  # noqa: BLE001
        log.exception("任务 %s 查找对应的原卷或参考答案失败", job_id)
    return tried
