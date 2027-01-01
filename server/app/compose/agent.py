"""组卷 Agent。

- 主 Agent 与老师对话：整理蓝图（plan）、检查整份试卷，按要求检索、换题、增删、调分，最后提交说明；
  继续对话时在现有试卷上修改，老师没有提到的题保持不变。
- plan 时每个大题交给一个选题 Agent，各大题同时进行：在程序初选的基础上阅读题目、检索更合适的题，提交该大题的选题。
  某个选题 Agent 失败时，该大题沿用程序初选的结果，不影响其他大题。
- 所有修改都经过 draft.Draft：题目只能来自题库、不重复、总分准确。
"""

import asyncio
import logging
import re
from collections.abc import Callable
from typing import Literal

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..ai.agent import Tool, ToolResult, run_agent
from ..ai.llm import LLMError, describe
from ..bank.knowledge_tree import PATH_SEP
from ..config import Settings
from ..db import BankQuestion
from ..pipeline.outputs import Lenient
from ..schemas import QUESTION_TYPES, ComposeRequest
from .blueprint import MAX_QUESTIONS, Blueprint, parse_blueprint
from .draft import Draft, Pool
from .selection import Sections, allowed, by_difficulty, duplicated, find_gaps, select_questions

log = logging.getLogger(__name__)

Progress = Callable[[str], None]
QType = Literal["单选题", "多选题", "填空题", "解答题"]

MAIN_STEPS, MAIN_SECONDS = 14, 150
SECTION_STEPS, SECTION_SECONDS = 5, 50
SHORTLIST = 24
# 主 Agent 最多检索几次：题库确实没有合适的题时，避免换着条件反复检索
MAX_SEARCHES = 8
VIEW_MAX, VIEW_CHARS = 6, 900

MAIN_SYSTEM = """你是经验丰富的中国{stage}{subject}教研员，正在帮老师从校本题库中组一份试卷。你通过工具工作，最后调用 submit 提交。

做法：
1. 还没有试卷，或老师要求整体重组（换范围、题型结构大改）时，调用 plan 给出蓝图。各大题的选题由助手同时完成，返回整份试卷。
2. 已有试卷时，只改老师提到的地方，其余题目保持不变：用 search 找题，再用 replace、add、remove、set_scores 修改。
   「第 N 题」指试卷上全卷连续的题号。老师要求整体变难、变简单时，优先替换难度不合适的几道题。
3. plan 之后通读试卷：范围是否符合要求，难度和考查点是否合理，有没有考法重复的题。有明显问题才换题，一般不超过 3 道，没有问题就直接提交。
4. 拿不准题目内容时用 view 查看全文。题库中确实没有合适的题时如实告诉老师，不要反复检索。
5. 老师只是提问时不必修改试卷，直接在 submit 的 reply 中回答。

plan 的要求：
- total 为总分，difficulty 为平均难度（0–1，越高越难：0.3 以下容易，0.3–0.6 适中，0.6 以上较难）。默认沿用老师的当前设置，对话中另有要求时以对话为准。
- sections 为各题型题量，题型只能从可用题型中选，合计不超过 {max_questions} 道。requirement 写明对该大题选题的具体要求，没有则留空。
- focus 为重点知识点编号及权重 1–3（学生的薄弱点、老师点名的知识点权重高）；老师没有提到具体知识点时留空，表示覆盖全部知识点。
- avoid 为老师明确不考的知识点编号。

submit 的 reply 用两三句话向老师说明组卷思路或这次改了什么（提到题目时用题号），不要出现 q12、k3 这样的编号。

各题型可用题数：{types}
可用的知识点（编号：路径（题数））：
{catalog}"""

MAIN_USER = """老师的当前设置：总分 {total} 分，平均难度 {difficulty:.2f}。

现有试卷：
{paper}

对话：
{conversation}

以老师最后一条消息为准，同时保留此前对话中仍然有效的要求。"""

SECTION_SYSTEM = """你是{stage}{subject}教研员，负责为一份试卷挑选其中的{qtype}，共 {count} 道，其他大题由别人负责。

挑选标准：
- 符合老师的要求和重点知识点，平均难度接近目标；
- 题目完整、能独立作答，没有明显残缺；
- 考查点和考法尽量不重复；
- 难度有梯度：有明显低于目标的基础题，也有高于目标的提高题，整体平均仍接近目标。程序初选的题难度往往过于集中，需要调整。
程序已经初选了 {count} 道（清单中标有 *），合适就保留，不合适的从清单中换；清单中没有合适的再用 search 检索。看不全题干时用 view 查看。
尽快完成：多数情况下看完清单就可以直接调用 submit 提交恰好 {count} 道题的编号。"""

SECTION_USER = """试卷：{title}，目标平均难度 {difficulty:.2f}
重点知识点：{focus}
对本大题的要求：{requirement}

老师的对话：
{conversation}

候选题（编号｜难度｜知识点｜题干）：
{candidates}"""


class SectionPlan(Lenient):
    type: QType
    count: int = Field(ge=1, description="题量")
    requirement: str = Field(default="", description="对该大题选题的具体要求")


class FocusPlan(Lenient):
    id: str = Field(description="知识点编号，如 k3")
    weight: int = Field(default=2, description="权重 1–3")


class PlanArgs(Lenient):
    title: str = Field(default="", description="试卷标题")
    total: int | None = Field(default=None, description="总分")
    difficulty: float | None = Field(default=None, description="目标平均难度 0–1")
    sections: list[SectionPlan] = Field(min_length=1, description="各题型题量")
    focus: list[FocusPlan] = []
    avoid: list[str] = Field(default=[], description="不考的知识点编号")


class SearchArgs(Lenient):
    type: QType | None = Field(default=None, description="题型")
    knowledge: str = Field(default="", description="知识点编号或名称")
    min_difficulty: float = 0.0
    max_difficulty: float = 1.0
    keyword: str = Field(default="", description="题干中的关键词，多个用空格分开，须同时出现")


class SectionSearchArgs(Lenient):
    knowledge: str = Field(default="", description="知识点名称")
    min_difficulty: float = 0.0
    max_difficulty: float = 1.0
    keyword: str = Field(default="", description="题干中的关键词，多个用空格分开，须同时出现")


class ViewArgs(Lenient):
    ids: list[str] = Field(min_length=1, description=f"题目编号，如 q12，一次最多 {VIEW_MAX} 道")


class ReplaceArgs(Lenient):
    no: int = Field(description="要换掉的题号")
    id: str = Field(description="换成的题目编号，如 q12")


class AddArgs(Lenient):
    ids: list[str] = Field(min_length=1, description="加入试卷的题目编号")


class RemoveArgs(Lenient):
    nos: list[int] = Field(min_length=1, description="要删除的题号")


class ScoreItem(Lenient):
    no: int = Field(description="题号")
    score: int = Field(ge=1, le=300, description="分值")


class ScoreArgs(Lenient):
    total: int | None = Field(default=None, ge=10, le=300, description="新的总分，不变则留空")
    items: list[ScoreItem] = Field(default=[], description="指定分值的题，其余题由程序重新分配")


class SubmitArgs(Lenient):
    reply: str = Field(description="给老师的说明")
    title: str = Field(default="", description="需要修改时的新标题")
    difficulty: float | None = Field(default=None, description="老师要求改变难度时，新的目标平均难度")

    @field_validator("reply")
    @classmethod
    def _reply(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("reply 不能为空")
        return v.strip()


class SectionSubmit(Lenient):
    ids: list[str] = Field(description="选定的题目编号")
    note: str = Field(default="", description="一句话说明选题思路或不足")


_CODE_RE = re.compile(r"(?<![A-Za-z0-9])[qk]\d+(?![A-Za-z0-9])")


def _tool(name: str, description: str, args: type[BaseModel], run: Callable, final: bool = False) -> Tool:
    async def call(a: BaseModel, last: bool) -> ToolResult:
        out = run(a, last)
        out = await out if asyncio.iscoroutine(out) else out
        return ToolResult(out) if isinstance(out, str) else out
    return Tool(name, description, args, call, final)


class ComposeAgent:
    def __init__(self, s: Session, pool: Pool, req: ComposeRequest, settings: Settings, conversation: str,
                 draft: Draft | None, progress: Progress):
        self.s, self.pool, self.req, self.settings = s, pool, req, settings
        self.conversation = conversation
        self.draft = draft
        self.progress = progress
        # 本次是否重新组过整份试卷：中途失败时，已组好的试卷仍然可用
        self.planned = False

    # ---------------- 共用 ----------------

    def _view(self, ids: list[str]) -> str:
        picked = [self.pool.get(i) for i in ids[:VIEW_MAX]]
        full = {q.id: q for q in self.s.execute(select(
            BankQuestion.id, BankQuestion.material, BankQuestion.options, BankQuestion.answer, BankQuestion.images,
        ).where(BankQuestion.id.in_([q.id for q in picked])))}
        self.s.commit()  # 归还连接
        out = []
        for q in picked:
            f = full.get(q.id)
            if f is None:
                continue
            text = "\n".join(x for x in ((f.material or "")[:VIEW_CHARS], q.stem, *(str(o) for o in f.options or [])) if x)
            out.append(f"{self.pool.code(q)}（{q.type}，难度 {q.coef:.2f}{f'，含 {len(f.images)} 张图' if f.images else ''}）\n"
                       f"{text[:VIEW_CHARS * 2]}\n答案：{(f.answer or '（无）')[:300]}")
        return "\n\n".join(out) or "题目已不存在"

    def _search(self, a: SearchArgs | SectionSearchArgs, qtype: str | None, bp: Blueprint | None, exclude: set[str]) -> str:
        found, total = self.pool.find(
            qtype=qtype, knowledge=a.knowledge, low=a.min_difficulty, high=a.max_difficulty, keyword=a.keyword, exclude=exclude,
            target=bp.difficulty if bp and a.min_difficulty <= bp.difficulty <= a.max_difficulty else None)
        topic = next((t.name for t in self.pool.catalog if t.code == a.knowledge.strip()), a.knowledge.split(PATH_SEP)[-1])
        what = " · ".join(x for x in (qtype, topic, a.keyword) if x) or "全部题目"
        if found:
            self.progress(f"检索「{what}」，找到 {total} 道")
        else:
            wider = self.pool.find(qtype=qtype, knowledge=a.knowledge, keyword=a.keyword, exclude=exclude, limit=1)[1]
            return (f"这个难度范围内没有，不限难度时有 {wider} 道" if wider
                    else "题库中没有其他符合条件的题，不限难度也没有；请换相近的知识点，不要重复检索")
        return f"共 {total} 道，列出 {len(found)} 道：\n" + "\n".join(self.pool.line(q) for q in found)

    # ---------------- 选题 Agent ----------------

    async def _pick_section(self, bp: Blueprint, qtype: str, first: list[BankQuestion], requirement: str) -> tuple[list[BankQuestion], str]:
        """为一个大题选题；返回选定的题与说明。"""
        want = len(first)
        candidates = self.pool.shortlist(bp, qtype, first, max(SHORTLIST, want + 8))
        if len(candidates) <= want:
            return first, ""  # 没有可换的题
        starred = {q.id for q in first}

        def submit(a: SectionSubmit, last: bool) -> ToolResult:
            picked: list[BankQuestion] = []
            problems: list[str] = []
            for code in dict.fromkeys(a.ids):
                try:
                    q = self.pool.get(code)
                except ValueError as e:
                    problems.append(str(e))
                    continue
                if q.type != qtype:
                    problems.append(f"{code} 是{q.type}，本大题只要{qtype}")
                elif not allowed(q, bp):
                    problems.append(f"{code} 属于老师不考的知识点")
                elif duplicated(q, picked):
                    problems.append(f"{code} 与已选的另一道题几乎相同")
                else:
                    picked.append(q)
            if len(picked) != want:
                problems.append(f"需要恰好 {want} 道，合格的有 {len(picked)} 道")
            if problems and not last:
                return ToolResult("未通过：" + "；".join(problems))
            # 最后一步放宽：多的去掉，少的用初选的题补足
            picked = picked[:want]
            picked += [q for q in first if q not in picked and not duplicated(q, picked)][:want - len(picked)]
            return ToolResult("已提交", final=(picked, a.note.strip()[:120]))

        tools = [
            _tool("search", f"在题库中检索{qtype}", SectionSearchArgs, lambda a, _: self._search(a, qtype, bp, starred)),
            _tool("view", "查看题目全文、选项与答案", ViewArgs, lambda a, _: self._view(a.ids)),
            _tool("submit", "提交本大题的选题", SectionSubmit, submit, final=True),
        ]
        system = SECTION_SYSTEM.format(stage=self.req.stage, subject=self.req.subject, qtype=qtype, count=want)
        user = SECTION_USER.format(
            title=bp.title, difficulty=bp.difficulty, focus="、".join(k.split(PATH_SEP)[-1] for k in bp.focus) or "不限，尽量覆盖面广",
            requirement=requirement or "无", conversation=self.conversation,
            candidates="\n".join(("* " if q.id in starred else "") + self.pool.line(q) for q in candidates))
        self.progress(f"{qtype}：正在从 {len(candidates)} 道候选中挑选 {want} 道")
        try:
            run = await run_agent(system, user, tools, self.settings, purpose="compose", max_steps=SECTION_STEPS,
                                  time_limit=SECTION_SECONDS)
        except LLMError as e:
            log.warning("组卷：%s选题失败，沿用程序初选：%s", qtype, describe(e))
            self.progress(f"{qtype}：已按程序初选的 {want} 道确定")
            return first, ""
        picked, note = run.result
        changed = sum(1 for q in picked if q.id not in starred)
        self.progress(f"{qtype}：已选好 {len(picked)} 道" + (f"，替换了初选中的 {changed} 道" if changed else ""))
        return picked, note

    def _merge(self, first: Sections, picked: list[list[BankQuestion]]) -> Sections:
        """合并各大题；不同大题选到几乎相同的题时，后面的换回初选的题，仍重复则去掉。"""
        chosen: list[BankQuestion] = []
        out: Sections = []
        for (qtype, backup), qs in zip(first, picked):
            kept: list[BankQuestion] = []
            for q in [*qs, *(b for b in backup if b not in qs)]:
                if len(kept) < len(qs) and not duplicated(q, [*chosen, *kept]):
                    kept.append(q)
            chosen += kept
            if kept:
                out.append((qtype, by_difficulty(kept)))
        return out

    # ---------------- 主 Agent 的工具 ----------------

    async def _plan(self, a: PlanArgs, _: bool) -> str:
        bp = parse_blueprint(a.model_dump(exclude_none=True), self.req, self.pool.catalog, self.pool.available)
        n = sum(bp.counts.values())
        if bp.total < n:
            raise ValueError(f"总分 {bp.total} 分不足以给 {n} 道题每题至少 1 分，请提高总分或减少题量")
        focus = "、".join(k.split(PATH_SEP)[-1] for k in bp.focus)
        self.progress("组卷方案：" + "、".join(f"{t} {c} 道" for t, c in bp.counts.items())
                      + f"，难度 {bp.difficulty:.2f}" + (f"，重点：{focus}" if focus else ""))
        first = select_questions(self.pool.questions, bp)
        if not first:
            raise ValueError("按这个范围没有可用的题，请放宽知识点范围")
        needs = {sec.type: sec.requirement.strip() for sec in a.sections}
        results = await asyncio.gather(*(self._pick_section(bp, t, qs, needs.get(t, "")) for t, qs in first))
        self.draft = Draft(bp, self._merge(first, [qs for qs, _ in results]))
        self.planned = True
        self.progress("正在检查整份试卷")
        notes = [f"{t}：{note}" for (t, _), (_, note) in zip(first, results) if note]
        gaps = find_gaps(self.draft.sections, bp, self.pool.questions)
        return "\n".join([self.draft.table(self.pool), *(["选题说明：" + "；".join(notes)] if notes else []),
                          *(["缺口：" + "；".join(gaps)] if gaps else [])])

    def _need(self) -> Draft:
        if self.draft is None:
            raise ValueError("还没有试卷，请先调用 plan")
        return self.draft

    def _replace(self, a: ReplaceArgs, _: bool) -> str:
        draft, q = self._need(), self.pool.get(a.id)
        old = draft.replace(a.no, q)
        self.progress(f"更换第 {a.no} 题（难度 {old.coef:.2f} → {q.coef:.2f}）")
        return f"已更换第 {a.no} 题，实际平均难度 {draft.actual_difficulty:.2f}"

    def _add(self, a: AddArgs, _: bool) -> str:
        draft = self._need()
        draft.add([self.pool.get(i) for i in dict.fromkeys(a.ids)])
        self.progress(f"加入 {len(set(a.ids))} 道题")
        return "题号与分值已重新排列、分配；老师指定过分值的题请重新用 set_scores 设置。\n" + draft.table(self.pool)

    def _remove(self, a: RemoveArgs, _: bool) -> str:
        draft = self._need()
        draft.remove(a.nos)
        self.progress("删除第 " + "、".join(str(n) for n in sorted(set(a.nos))) + " 题")
        return "题号与分值已重新排列、分配；老师指定过分值的题请重新用 set_scores 设置。\n" + draft.table(self.pool)

    def _set_scores(self, a: ScoreArgs, _: bool) -> str:
        draft = self._need()
        draft.set_scores({i.no: i.score for i in a.items}, a.total)
        self.progress(f"调整分值，总分 {draft.bp.total} 分")
        return draft.table(self.pool)

    def _submit(self, a: SubmitArgs, last: bool) -> ToolResult:
        draft = self._need()
        if _CODE_RE.search(a.reply):
            if not last:
                return ToolResult("reply 中不要出现 q12、k3 这样的编号，提到题目时用「第 N 题」，请修改后重新提交")
            a.reply = _CODE_RE.sub("", a.reply)
        if a.title.strip():
            draft.bp.title = a.title.strip()[:40]
        if a.difficulty is not None:
            draft.bp.difficulty = round(min(0.9, max(0.1, a.difficulty)), 2)
        return ToolResult("已提交", final=a.reply[:600])

    async def run(self) -> str:
        """执行到提交为止，返回给老师的说明；试卷在 self.draft。"""
        searches = 0

        def main_search(a: SearchArgs, _: bool) -> str:
            nonlocal searches
            searches += 1
            if searches > MAX_SEARCHES:
                return "检索次数已用完，请用已有的检索结果完成修改并提交；没有合适的题时在 reply 中说明"
            used = {q.id for q in self.draft.questions} if self.draft else set()
            return self._search(a, a.type, self.draft.bp if self.draft else None, used)

        tools = [
            _tool("plan", "按蓝图组出整份试卷（会替换现有试卷）", PlanArgs, self._plan),
            _tool("search", "在题库中检索，不含已在试卷中的题", SearchArgs, main_search),
            _tool("view", "查看题目全文、选项与答案", ViewArgs, lambda a, _: self._view(a.ids)),
            _tool("replace", "换一道题，题号与分值不变", ReplaceArgs, self._replace),
            _tool("add", "加入题目", AddArgs, self._add),
            _tool("remove", "删除题目", RemoveArgs, self._remove),
            _tool("set_scores", "修改总分或指定部分题的分值", ScoreArgs, self._set_scores),
            _tool("submit", "提交试卷与给老师的说明", SubmitArgs, self._submit, final=True),
        ]
        pool = self.pool
        system = MAIN_SYSTEM.format(
            stage=self.req.stage, subject=self.req.subject, max_questions=MAX_QUESTIONS,
            types="，".join(f"{t} {pool.available[t]} 道" for t in QUESTION_TYPES if pool.available[t]),
            catalog="\n".join(f"{t.code}：{t.key}（{t.count}）" for t in pool.catalog) or "（题目尚未标注知识点）")
        paper = self.draft.table(pool) if self.draft else "（还没有）"
        # 老师在页面上直接改了总分或难度：对话中看不出来，单独说明
        if self.draft and self.req.total != self.draft.bp.total:
            paper += f"\n（老师已把总分设置改为 {self.req.total} 分，请用 set_scores 调整）"
        if self.draft and abs(self.req.difficulty - self.draft.bp.difficulty) > 0.01:
            paper += f"\n（老师已把目标平均难度改为 {self.req.difficulty:.2f}，请相应换题，并在 submit 中填写 difficulty）"
        user = MAIN_USER.format(total=self.req.total, difficulty=self.req.difficulty, conversation=self.conversation, paper=paper)
        self.progress("正在理解要求")
        run = await run_agent(system, user, tools, self.settings, purpose="compose", max_steps=MAIN_STEPS, time_limit=MAIN_SECONDS)
        return run.result
