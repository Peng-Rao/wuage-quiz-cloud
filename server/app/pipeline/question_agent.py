"""题目 Agent：拆题后逐题精修，减少人工核对。每道题一个 Agent，可以查看原卷图片与上下文、计算，完成后提交：

1. 排版：公式转为 LaTeX，小问分行，补上漏切的选项，去掉页眉页脚。只改排版，内容由 typeset.changed_content 核对，
   数字、运算符或文字有出入时退回重做；始终不合格则保留原题面。看过原卷图片后才可以修正识别错误。
2. 解答：原卷有答案时核对答案并沿用；没有答案时作答，再由另一次看不到该答案的独立作答复核，不一致时请 Agent 重新检查。
3. 讲解：【分析】【详解】【易错】分段写清思路、步骤与易错点。
4. 判断题目是否完整、答案是否可靠：答案有疑问时写明原因（answer_note），随题入库并由巡检优先复查；题目不完整的不自动入库。

精修前的内容保存在 agent.original，老师可以对照并恢复。

每日巡检（app/bank/audit.py）用同一个 Agent 复查已入库的题：现有讲解没有问题时不重写；老师审核或修改过的题只整理排版，
答案有疑问时只加提示、不替换。
"""

import asyncio
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import select

from ..ai import status as ai_status
from ..config import Settings, get_settings
from ..db import BankQuestion, DraftQuestion, ParseBlock, ParseJob, SessionLocal
from ..ai.agent import Tool, ToolResult, run_agent
from .answer import EXPLAIN_RULES
from ..ai.calculator import calculate
from ..ai.llm import LLMError, describe, prompt, structured
from .outputs import AnswerOutput, Lenient
from .segment import QTYPES
from .typeset import canonical, changed_content, lint, same_content, tidy
from .vision import image_inputs, region_inputs

log = logging.getLogger(__name__)

LETTERS = "ABCDEFGH"
CHOICE = ("单选题", "多选题")
# 排版被退回几次后保留原题面
MAX_LAYOUT_REJECTS = 2
# 题目完整、答案经过核对时的置信度；不完整时不高于 INCOMPLETE_CONFIDENCE。置信度只用于安排巡检的先后
VERIFIED_CONFIDENCE = 0.92
INCOMPLETE_CONFIDENCE = 0.6
# 查看上下文时前后各最多几个单元
CONTEXT_MAX = 12
_FIGURE_OPTION_RE = re.compile(r"图\s*[A-H]")

SYSTEM = """你是经验丰富的中国{stage}{grade}{subject}教师，负责把试卷中识别出的一道题整理好并写出讲解，整理后的题会直接存入题库给老师和学生使用。
题目清楚、没有疑点时直接解题并提交，不要例行查看原文；有疑点时才使用工具，几个工具可以同时调用。确认无误后调用 submit 提交；提交后系统会检查，不合格时按提示修改后重新提交。

一、排版（stem、options）
- 只调整排版，不改写、不增删内容，数字、符号、文字与原题一致。本来就没有问题时 stem 留空、options 留空列表。
- 数学、物理、化学的公式和含上下标的符号用 LaTeX，行内公式写成 $...$，独立成行的写成 $$...$$；公式内不要换行。化学式用 \\mathrm，如 $\\mathrm{{H_2O}}$。
- 每个小问（1）（2）另起一行；填空处用 ____；段落之间用一个换行。页面不支持 Markdown，不要用 **、#、表格线。
- 选项放在 options 中，不带「A．」前缀；题干中不要重复选项。选项为空、内容在配图中时写「图 A」「图 B」等，保持选项个数。
- 题干混入页眉页脚、水印时删去，并把删去的原文逐字写入 removed。
- 识别错误（漏字、公式错乱、[公式]、乱码）要先用 view_original 看原卷，再按原卷改正；看不到原卷时不要猜。

二、答案（answer、paper_answer）
- 先独立解题；数字较复杂的计算用 calculate 核对，口算能确定的不必使用。
- 原卷给出答案时与之比较：一致则 paper_answer 填 agree；确信原卷答案有误时填 disagree，并在 problem 中说明理由。原卷没有答案时填 none。
- {answer_rule}

三、讲解（analysis）
{explain}

四、检查（complete、problem）
- 题干不完整、缺少作答必需的图表或材料、混入了其他题的内容时，complete 填 false，并在 problem 中用一句话说明。
- problem 只写确实影响作答或答案可靠性的问题；没有时留空，不要写解释或备注。
- 怀疑漏掉了内容时，用 read_source 查看原文和前后文。"""

ANSWER_RULE = ("answer 写最终答案：单选题只写一个字母，多选题按字母顺序写全部字母；填空题按空的顺序用「；」分隔；"
               "解答题写各小问的最终结论，如「（1）…；（2）…」。")
NO_ANSWER_RULE = "本卷设置为不处理答案：answer、analysis 留空，paper_answer 填 none。"

CHECK_SYSTEM = """你是中国{stage}{grade}{subject}教师，请独立解答下面这道题，仔细演算后只输出 JSON：
{{"answer": "...", "uncertain": false, "reason": ""}}
单选题 answer 只写一个字母；多选题按字母顺序写全部正确选项；填空题按空的顺序用「；」分隔；解答题只写各小问的最终结论。
条件不足、依赖看不到的图片或无法确定时 uncertain 填 true，并在 reason 中说明。"""
CHECK_PROMPT = prompt(CHECK_SYSTEM)

SAME_SYSTEM = """判断同一道题的两份答案是否等价（表达方式、单位写法、顺序不同但结论相同算等价；开放性题目两者都合理算等价）。
只输出 JSON：{{"same": true}}"""
SAME_PROMPT = prompt(SAME_SYSTEM)


AUDIT_RULES = """

这道题已在题库中，本次是定期复查：找出并修正排版、答案、讲解中的错误，没有问题的部分不要改动。
现有讲解正确、清楚且按【分析】【详解】分段时 analysis 留空；有错误、缺步骤或与答案不符时重写。"""


class ReadSource(BaseModel):
    around: int = Field(default=4, description=f"前后各多看几个单元，最多 {CONTEXT_MAX}")


class ViewOriginal(BaseModel):
    pass


class Calculate(BaseModel):
    expression: str = Field(description="算式，如 (3+5)*2/7、sqrt(2)*3、sin(rad(30))、C(5,2)；也可以比较，如 3**5 > 200")


class Submit(BaseModel):
    stem: str = Field(default="", description="排版后的完整题干；不需要改动时留空")
    options: list[str] = Field(default=[], description="排版后的全部选项，不带 A．前缀；不需要改动时留空列表")
    type: str = Field(default="", description="题型有误时填正确的题型：单选题 / 多选题 / 填空题 / 解答题；否则留空")
    removed: list[str] = Field(default=[], description="从题干或选项中删去的页眉页脚、水印原文")
    answer: str = Field(default="", description="最终答案")
    analysis: str = Field(default="", description="讲解")
    paper_answer: Literal["agree", "disagree", "none"] = Field(default="none", description="与原卷答案比较的结果")
    complete: bool = Field(default=True, description="题目内容是否完整、没有混入其他内容")
    problem: str = Field(default="", description="题目不完整或答案存疑的原因；没有问题时留空")


class SameOutput(Lenient):
    same: bool = False


@dataclass
class Item:
    """交给 Agent 的一道题（脱离数据库会话）。"""

    id: str
    type: str
    score: float
    stem: str
    material: str | None
    options: list[str]
    answer: str | None
    analysis: str | None
    images: list[str]
    regions: list[dict[str, Any]]
    block_ids: list[str]
    flags: list[str] = field(default_factory=list)
    # 现有答案是 AI 给出的，可以重新作答；否则（原卷、老师填写）以现有答案为准
    ai_answer: bool = False
    # 老师审核或修改过：只整理排版，不修正文字、不改题型与答案
    locked: bool = False
    # 现有讲解须保留（老师写的）
    keep_analysis: bool = False


@dataclass
class Refined:
    """精修结果：为 None 的字段保留原内容。"""

    stem: str | None = None
    options: list[str] | None = None
    type: str | None = None
    answer: str | None = None
    # 只有 AI 作答时为 "ai"；整理原有答案的排版不改变来源
    answer_source: str | None = None
    analysis: str | None = None
    note: str | None = None
    complete: bool = True
    # 答案经过核对：与原卷答案一致，或两次独立作答一致
    verified: bool = False
    changes: list[str] = field(default_factory=list)
    trace: list[str] = field(default_factory=list)


@dataclass
class Summary:
    done: int = 0
    failed: int = 0
    typeset: int = 0
    explained: int = 0
    verified: int = 0
    # 大模型额度用完或 Key 无效而中止
    stopped: bool = False

    def note(self) -> str:
        parts = [f"精修 {self.done} 题"]
        parts += [f"{label} {n}" for label, n in (("排版", self.typeset), ("补充讲解", self.explained),
                                                  ("核对答案", self.verified), ("未完成", self.failed)) if n]
        return " · ".join(parts)


def question_text(qtype: str, stem: str, options: list[str], material: str | None) -> str:
    lines = [f"阅读材料：\n{material}"] if material else []
    lines += [f"题型：{qtype}", f"题干：{stem}"]
    if options:
        lines += ["选项：", *(f"{LETTERS[i]}．{o}" for i, o in enumerate(options[:8]))]
    return "\n".join(lines)


def choice_letters(answer: str) -> str:
    return "".join(sorted(set(re.findall(r"[A-H]", answer.upper()))))


def choice_error(qtype: str, options: list[str], answer: str) -> str | None:
    """选择题答案不符合题型时的说明。"""
    letters = choice_letters(answer)
    if re.sub(r"[A-H\s,，、]", "", answer.upper()) or not letters:
        return "选择题的 answer 只能写选项字母"
    if options and any(LETTERS.index(c) >= len(options) for c in letters):
        return f"answer 中的选项超出了范围（共 {len(options)} 个选项）"
    if qtype == "单选题" and len(letters) != 1:
        return "单选题只能有一个答案；如果确有多个正确选项，请把 type 改为多选题"
    return None


class QuestionAgent:
    def __init__(self, job_id: str, item: Item, meta: dict[str, Any], settings: Settings, *, with_answer: bool,
                 audit: bool = False):
        self.job_id, self.item, self.s, self.with_answer = job_id, item, settings, with_answer
        self.audit = audit
        # 须以它为准的答案；AI 给出的答案不算
        self.given = "" if item.ai_answer else (item.answer or "").strip()
        self.who = {"subject": meta.get("subject") or "", "stage": meta.get("stage") or "", "grade": meta.get("grade") or ""}
        self.figures: list[str] = []
        # 本题在原卷上的图片；没有页面图（如未安装 LibreOffice 的 Word 试卷）时为空，不提供 view_original
        self.original: list[str] = []
        self.saw_original = False
        # 与 Agent 同时进行的独立作答：(题面, 任务)
        self.early: tuple[str, asyncio.Task[str | None]] | None = None
        self.layout_rejects = 0
        self.challenged = False

    async def run(self) -> Refined:
        q = self.item
        if self.s.vision_enabled and q.images:
            try:
                self.figures = await asyncio.to_thread(image_inputs, q.images, self.s)
            except Exception as e:  # noqa: BLE001 — 读图失败时按看不到图片处理
                log.warning("第 %s 题配图读取失败：%s", q.id, describe(e))
        if self.s.vision_enabled and q.regions:
            try:
                self.original = await asyncio.to_thread(region_inputs, self.job_id, q.regions)
            except Exception as e:  # noqa: BLE001
                log.warning("第 %s 题原图读取失败：%s", q.id, describe(e))
        system = SYSTEM.format(**self.who, explain=EXPLAIN_RULES if self.with_answer else "analysis 留空。",
                               answer_rule=ANSWER_RULE if self.with_answer else NO_ANSWER_RULE)
        if self.audit:
            system += AUDIT_RULES
        if self.with_answer and self.s.agent_verify and not self.given and not self._blind and q.stem.strip():
            # 复核看不到 Agent 的答案，可以同时进行；题面有改动时作废，按新题面重做
            text = question_text(q.type, q.stem, q.options, q.material)
            self.early = (text, asyncio.create_task(self._check(text)))
        try:
            run = await run_agent(system, self._intro(), self._tools(), self.s, purpose="audit" if self.audit else "agent",
                                  max_steps=self.s.agent_max_steps, images=self.figures or None,
                                  time_limit=self.s.agent_time_limit)
        finally:
            if self.early is not None:
                self.early[1].cancel()
        out: Refined = run.result
        out.trace = run.trace
        return out

    def _intro(self) -> str:
        q = self.item
        lines = [question_text(q.type, q.stem or "（空）", q.options, q.material), f"分值：{q.score:g}"]
        if self.with_answer:
            lines.append(f"原卷答案：{self.given or '（无）'}")
            if q.ai_answer and q.answer:
                lines.append(f"此前 AI 给出的答案（可能有误，请独立核对，不要直接采用）：{q.answer}")
            if q.analysis:
                lines.append(f"{'现有讲解' if self.audit else '原卷解析'}：{q.analysis}")
        if self.figures:
            lines.append(f"配图 {len(self.figures)} 张附在后面，会自动显示在题干下方，不必在文字中说明。")
        elif q.images:
            lines.append(f"本题有 {len(q.images)} 张配图，但你看不到。")
        if q.flags:
            lines.append(f"自动识别时的疑点：{'、'.join(q.flags)}")
        return "\n".join(lines)

    def _tools(self) -> list[Tool]:
        tools = [Tool("read_source", "查看本题在原卷中的识别原文，以及前后相邻的内容", ReadSource, self._read_source)]
        if self.original:
            tools.append(Tool("view_original", "查看本题在原卷上的图片，用于核对识别结果、看清公式和图形", ViewOriginal,
                              self._view_original))
        return [*tools, Tool("calculate", "精确计算算式，用于核对结果", Calculate, self._calculate),
                Tool("submit", "提交整理好的题目、答案与讲解", Submit, self._submit, final=True)]

    # ---------------- 工具 ----------------

    async def _read_source(self, args: ReadSource, _: bool) -> ToolResult:
        def read() -> str:
            mine = set(self.item.block_ids)
            with SessionLocal() as s:
                rows = list(s.execute(select(ParseBlock.id, ParseBlock.seq, ParseBlock.type, ParseBlock.content).where(
                    ParseBlock.job_id == self.job_id).order_by(ParseBlock.seq)))
            at = [i for i, r in enumerate(rows) if r.id in mine]
            if not at:
                return "没有找到原文"
            n = max(0, min(CONTEXT_MAX, args.around))
            return "\n".join(f"{'●' if r.id in mine else '　'} {'[图] ' if r.type == 'image' else ''}{r.content[:800]}"
                             for r in rows[max(0, at[0] - n):at[-1] + n + 1])

        return ToolResult("● 为本题内容，其余为前后文：\n" + await asyncio.to_thread(read))

    async def _view_original(self, _args: ViewOriginal, _: bool) -> ToolResult:
        if self.saw_original:
            return ToolResult("原卷图片已在前面给出")
        self.saw_original = True
        return ToolResult(f"原卷中本题所在区域见图片（{len(self.original)} 张）", self.original)

    async def _calculate(self, args: Calculate, _: bool) -> ToolResult:
        return ToolResult(calculate(args.expression))

    async def _submit(self, args: Submit, last: bool) -> ToolResult:
        """校验提交的结果：题面、答案、讲解分别检查，把所有问题一次告诉 Agent。"""
        q, out = self.item, Refined()
        problems: list[str] = []
        qtype = args.type if args.type in QTYPES and not q.locked else q.type
        stem, options = tidy(args.stem) or q.stem, [tidy(o) for o in args.options] or list(q.options)

        layout = self._layout_problems(stem, options, qtype, args)
        if layout:
            self.layout_rejects += 1
            if last or self.layout_rejects > MAX_LAYOUT_REJECTS:
                stem, options, qtype = q.stem, list(q.options), q.type  # 保留原题面，其余结果仍可用
            else:
                problems += layout

        answer, analysis = tidy(args.answer), tidy(args.analysis)
        if self.with_answer:
            problems += self._answer_problems(qtype, options, answer, analysis, args)
        if problems and not last:
            log.info("第 %s 题提交被退回：%s", q.id, "；".join(problems))
            return ToolResult("提交未通过，请修改后重新提交：\n" + "\n".join(f"- {p}" for p in problems))

        if stem != q.stem or options != q.options:
            out.stem, out.options = stem, options
            out.changes.append("排版")
        if qtype != q.type:
            out.type = qtype
            out.changes.append("题型")
        out.complete = args.complete
        notes = [args.problem.strip()] if args.problem.strip() and not args.complete else []

        if self.with_answer:
            retry = await self._settle_answer(out, qtype, stem, options, answer, args, notes, last)
            if retry:
                return ToolResult(retry)
            if analysis and analysis != q.analysis and not q.keep_analysis and not lint(analysis):
                out.analysis = analysis
                out.changes.append("讲解")
        out.note = "；".join(dict.fromkeys(notes)) or None
        return ToolResult("", final=out)

    # ---------------- 校验 ----------------

    def _layout_problems(self, stem: str, options: list[str], qtype: str, args: Submit) -> list[str]:
        q = self.item
        problems = []
        if (stem, options) != (q.stem, q.options):
            # 选项是图片时识别为空，补上的「图 A」不算改动
            named = [o for i, o in enumerate(options) if not (
                i < len(q.options) and not q.options[i].strip() and _FIGURE_OPTION_RE.fullmatch(o))]
            why = changed_content("\n".join([q.stem, *q.options]), "\n".join([stem, *named]), removed=args.removed,
                                  relaxed=self.saw_original and not q.locked)
            if why:
                hint = "" if self.saw_original or not self.original else "；确有识别错误时先用 view_original 查看原卷"
                problems.append(f"题面：{why}{hint}")
            problems += [f"题面：{p}" for p in lint("\n".join([stem, *options]))]
        if qtype in CHOICE:
            if len(options) < len(q.options):
                problems.append(f"options：原有 {len(q.options)} 个选项，不能减少")
            if len(options) > len(LETTERS) or (
                    any(not o for o in options) and all(o.strip() for o in q.options)):
                problems.append("options：选项不能为空，也不能超过 8 个")
        return problems

    def _answer_problems(self, qtype: str, options: list[str], answer: str, analysis: str, args: Submit) -> list[str]:
        problems = []
        has_paper = bool(self.given)
        if not answer:
            problems.append("answer 不能为空" + ("，无法确定时写出最可能的答案，并在 problem 中说明" if args.complete else ""))
        elif qtype in CHOICE and (why := choice_error(qtype, options, answer)):
            problems.append(why)
        else:
            problems += [f"answer：{p}" for p in lint(answer)]
        if has_paper and args.paper_answer == "none":
            problems.append("原卷已有答案，paper_answer 须填 agree 或 disagree")
        if args.paper_answer == "agree" and qtype in CHOICE and has_paper and answer \
                and choice_letters(answer) != choice_letters(self.given):
            problems.append(f"paper_answer 填了 agree，但 answer 与原卷答案「{self.given}」不同")
        if self.item.keep_analysis or (self.audit and not analysis and self._analysis_fits(qtype, answer)):
            return problems
        if len(analysis) < 20:
            problems.append("analysis 过短，请写出完整的讲解")
        elif "【详解】" not in analysis:
            problems.append("analysis 须按【分析】【详解】【易错】分段")
        problems += [f"analysis：{p}" for p in lint(analysis)]
        return problems

    def _analysis_fits(self, qtype: str, answer: str) -> bool:
        """巡检时现有讲解可以沿用：分段完整、能正确显示，且答案没有改变。"""
        old, q = self.item.analysis or "", self.item
        same = choice_letters(answer) == choice_letters(q.answer or "") if qtype in CHOICE else \
            bool(self.given) or canonical(answer) == canonical(q.answer or "")
        return "【详解】" in old and not lint(old) and same

    # ---------------- 答案 ----------------

    async def _settle_answer(self, out: Refined, qtype: str, stem: str, options: list[str], answer: str, args: Submit,
                             notes: list[str], last: bool) -> str | None:
        """确定最终答案与可信程度；需要 Agent 重新检查时返回说明。"""
        paper = self.given
        blind = self._blind
        text = question_text(qtype, stem, options, self.item.material)
        if paper:
            # 原卷答案只整理排版，不替换；文字有任何出入都保留原样
            if answer != paper and same_content(paper, answer) and not lint(answer):
                out.answer = answer
                if "排版" not in out.changes:
                    out.changes.append("排版")
            if args.paper_answer == "agree":
                out.verified = not blind
                return None
            check = await self._check(text)
            if check and await self._same(qtype, text, check, paper):
                if not self.challenged and not last:
                    self.challenged = True
                    return (f"另一位老师独立作答的结果与原卷答案「{paper[:200]}」一致，请重新检查你的解答。"
                            "如果原卷答案正确，请据此修改讲解后重新提交。")
            notes.append(f"AI 解出的答案为「{answer[:80]}」，与原卷答案不一致" + (f"：{args.problem.strip()}" if args.problem.strip() else ""))
            return None

        if not answer:
            return None
        if qtype in CHOICE and not choice_error(qtype, options, answer):
            answer = choice_letters(answer)
        if canonical(answer) != canonical(self.item.answer or ""):
            out.answer, out.answer_source = answer, "ai"
            out.changes.append("答案")
        if blind:
            notes.append("题目含图，AI 未看到图片，答案可能不准确")
            return None
        if args.problem.strip():
            notes.append(args.problem.strip())
        if not self.s.agent_verify:
            notes.append("AI 作答，未经复核")
            return None
        check = await self._first_check(text)
        if check and await self._same(qtype, text, check, answer):
            out.verified = not args.problem.strip()
            return None
        if check and not self.challenged and not last:
            self.challenged = True
            return (f"另一位老师独立作答得到「{check[:300]}」，与你的答案不同。请重新审题、逐步核对"
                    "（可以查看原卷、使用计算器），确认后重新提交；如果你仍认为自己正确，保持原答案即可。")
        notes.append(f"AI 两次作答不一致（另一次为「{check[:80]}」），请核对" if check else "AI 答案未能复核，请核对")
        return None

    @property
    def _blind(self) -> bool:
        """题目有配图但看不到。"""
        return bool(self.item.images) and not self.figures

    async def _first_check(self, text: str) -> str | None:
        """第一次复核使用提前开始的独立作答；整理后的题面与原来不只是排版不同时重新作答。"""
        early, self.early = self.early, None
        if early is None:
            return await self._check(text)
        old, new = (canonical(_FIGURE_OPTION_RE.sub(" ", t)) for t in (early[0], text))
        if old != new:
            early[1].cancel()
            return await self._check(text)
        return await early[1]

    @property
    def check_purpose(self) -> str:
        return "audit_check" if self.audit else "agent_check"

    async def _check(self, text: str) -> str | None:
        """独立作答一次；无法确定或调用失败时为 None。"""
        try:
            out = await structured(CHECK_PROMPT, {**self.who, "input": text}, AnswerOutput, self.s, purpose=self.check_purpose,
                                   images=self.figures or None)
        except LLMError as e:
            log.warning("第 %s 题答案复核失败：%s", self.item.id, describe(e))
            return None
        answer = tidy(out.answer)
        return None if out.uncertain or not answer else answer

    async def _same(self, qtype: str, text: str, a: str, b: str) -> bool:
        if qtype in CHOICE:
            return bool(choice_letters(a)) and choice_letters(a) == choice_letters(b)
        if canonical(a) == canonical(b):
            return True
        try:
            out = await structured(SAME_PROMPT, {"input": f"{text}\n\n答案一：{a}\n\n答案二：{b}"}, SameOutput, self.s,
                                   purpose=self.check_purpose)
        except LLMError:
            return False
        return out.same


# ---------------- 写入 ----------------

ORIGINAL_FIELDS = ("type", "stem", "options", "answer", "answer_source", "answer_note", "analysis", "analysis_source")


def write(q: DraftQuestion | BankQuestion, out: Refined) -> None:
    """把精修结果写入题目（不含 agent 记录）。"""
    if out.stem is not None:
        q.stem, q.options = out.stem, out.options or []
    q.type = out.type or q.type
    if out.answer is not None:
        q.answer, q.answer_source = out.answer, out.answer_source or q.answer_source or "paper"
    if out.analysis is not None:
        q.analysis, q.analysis_source = out.analysis, "ai"
    q.answer_note = out.note


def record(q: DraftQuestion | BankQuestion, out: Refined) -> dict[str, Any]:
    """精修记录；须在 write 之前调用，以保存原内容。"""
    return {"original": {k: getattr(q, k) for k in ORIGINAL_FIELDS}, "changes": out.changes,
            "verified": out.verified and not out.note, "complete": out.complete, "trace": out.trace}


def apply(q: DraftQuestion, out: Refined) -> None:
    q.agent = record(q, out)
    write(q, out)
    if not out.complete:
        q.confidence = min(q.confidence, INCOMPLETE_CONFIDENCE)
    elif out.verified and not out.note:
        q.confidence = max(q.confidence, VERIFIED_CONFIDENCE)


def restore(q: DraftQuestion | BankQuestion) -> bool:
    """恢复为精修前的内容；没有可恢复的内容时返回 False。老师恢复过的题不再巡检。"""
    original = (q.agent or {}).get("original")
    if not original:
        return False
    for k in ORIGINAL_FIELDS:
        setattr(q, k, original.get(k))
    q.agent = {"restored": True}
    return True


def _load(job_id: str) -> tuple[dict[str, Any], list[Item]]:
    with SessionLocal() as s:
        job = s.get(ParseJob, job_id)
        qs = s.scalars(select(DraftQuestion).where(DraftQuestion.job_id == job_id).order_by(DraftQuestion.no))
        return dict((job.meta if job else None) or {}), [
            Item(q.id, q.type, q.score, q.stem, q.material, list(q.options), q.answer, q.analysis, list(q.images),
                 list(q.regions), list(q.block_ids)) for q in qs]


async def refine_job(job_id: str, *, flags: dict[str, list[str]], with_answer: bool,
                     on_progress: Callable[[int, int], None] = lambda done, total: None) -> Summary:
    """逐题精修本卷的草稿题。单题失败时保留原结果；大模型额度用完或 Key 无效时停止，其余题不再尝试。"""
    settings = get_settings()
    meta, items = await asyncio.to_thread(_load, job_id)
    sem = asyncio.Semaphore(max(1, settings.agent_concurrency))
    total = Summary()

    async def one(item: Item) -> None:
        async with sem:
            if total.stopped:
                total.failed += 1
                return
            item.flags = flags.get(item.id, [])
            try:
                out = await QuestionAgent(job_id, item, meta, settings, with_answer=with_answer).run()
            except LLMError as e:
                log.warning("第 %s 题精修失败：%s", item.id, describe(e))
                total.failed += 1
                total.stopped = await asyncio.to_thread(ai_status.is_down, settings)
            except Exception:  # noqa: BLE001 — 单题异常不影响整份试卷
                log.exception("第 %s 题精修异常", item.id)
                total.failed += 1
            else:
                with SessionLocal() as s:
                    q = s.get(DraftQuestion, item.id)
                    if q is not None:
                        apply(q, out)
                        s.commit()
                total.done += 1
                total.typeset += "排版" in out.changes
                total.explained += "讲解" in out.changes
                total.verified += out.verified and not out.note
            on_progress(total.done + total.failed, len(items))

    await asyncio.gather(*(one(i) for i in items))
    return total
