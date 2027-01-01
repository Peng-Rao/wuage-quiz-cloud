"""审卷 Agent：拆题结果有疑点时（题号不连续、选择题没有选项、规则与大模型切分不一致等）复核并修正分组。

与拆题一样只调整「版面单元 → 题目」的归属，不改写任何文字：题目始终由原文重新生成。
修正后疑点变多或漏掉了内容时放弃修正，沿用原来的分组。没有疑点的试卷不调用大模型。
"""

import asyncio
import logging
from collections.abc import Callable

from pydantic import BaseModel, Field

from ..config import Settings
from ..ai.agent import Tool, ToolResult, run_agent
from ..ai.llm import LLMError
from .segment import QTYPES, BuildFn, Question, ReviewFn, Unit

log = logging.getLogger(__name__)

MAX_STEPS = 14
# 一次最多查看的单元数；单元原文过长时截断
READ_MAX = 60
READ_CHARS = 600
# 修正后题目覆盖的单元不少于原来的比例
MIN_KEPT = 0.95

_STRUCTURE_FLAGS = ("题号不连续", "选择题未识别到选项", "单选题选项数为", "规则与大模型切分不一致", "大模型分组有误")

SYSTEM = """你是中国中小学试卷的审卷员。一份试卷已被自动拆成题目，但有些地方可疑，请核对并修正。
试卷由按阅读顺序排列的版面单元组成（u 加序号）；每道题由若干单元组成，题目文字由单元原文生成，你只能调整单元的归属，不能改写文字。

拆题规则：
- 一道题包含题号、题干、选项、全部小问（（1）（2）等）和题内的图、表；小问不要拆成单独的题。
- 试卷标题、考试说明、大题标题（如「一、选择题：…」）、页眉页脚不属于任何题。
- 参考答案、解析的单元放在 answer_units，不放在 units。

工作方法：
1. 先看「疑点」，用 read_units 查看相关单元的原文；文字看不明白时用 view_page 查看原卷页面（如果提供了该工具）。
2. 用 update_question 修正题目，用 add_question 补上漏掉的题，用 delete_question 删去误识别的题（如把说明当成题）。
   同一个单元只能属于一道题：把单元加入某题时，会自动从其他题中移出。
3. 疑点不一定都是错误：原卷本身如此（如题号确实不连续）时不要改动。
4. 处理完后调用 finish。不要改动没有疑点的题。"""


class ReadUnits(BaseModel):
    start: int = Field(description="起始单元序号，如 12 表示 u12")
    end: int = Field(description=f"结束单元序号（含），一次最多 {READ_MAX} 个")


class ViewPage(BaseModel):
    page: int = Field(description="原卷页码，从 1 开始")


class AddQuestion(BaseModel):
    units: list[str] = Field(description="题目的单元，如 [\"u12\", \"u13\"]")
    answer_units: list[str] = Field(default=[], description="答案与解析的单元")
    type: str = Field(default="", description="单选题 / 多选题 / 填空题 / 解答题，不确定时留空")


class UpdateQuestion(AddQuestion):
    id: str = Field(description="题目编号，如 q3")


class DeleteQuestion(BaseModel):
    id: str = Field(description="题目编号，如 q3")


class Finish(BaseModel):
    summary: str = Field(default="", description="一句话说明修正了什么；没有修正时留空")


def issues(questions: list[Question]) -> list[str]:
    """需要复核的疑点；为空时不必调用 Agent。"""
    out = []
    nos = [q.printed_no for q in questions if q.printed_no is not None]
    for i, q in enumerate(questions, 1):
        flags = [f for f in q.flags if f.startswith(_STRUCTURE_FLAGS)]
        # 完形填空等没有题干但有选项，不算
        if "题干过短" in q.flags and not q.options:
            flags.append("题干过短")
        if q.printed_no is not None and nos.count(q.printed_no) > 1:
            flags.append(f"题号 {q.printed_no} 重复")
        if flags:
            out.append(f"q{i}（印刷题号 {q.printed_no or '无'}）：{'、'.join(flags)}")
    if nos and (missing := sorted(set(range(min(nos), max(nos) + 1)) - set(nos))):
        out.append(f"没有题号为 {'、'.join(map(str, missing[:20]))} 的题")
    return out


def reviewer(settings: Settings, page_image: Callable[[int], str | None] | None, *,
             on_note: Callable[[str], None] = lambda _: None) -> ReviewFn:
    """生成拆题复核函数，传给 segment()。page_image 按页码返回页面图地址；没有看图模型时传 None。"""

    async def review(units: list[Unit], groups: list[dict], build: BuildFn) -> tuple[list[dict], str] | None:
        found = issues(build(groups))
        if not found:
            return None
        on_note("Agent 正在复核拆题结果…")
        try:
            return await _review(units, groups, build, found, settings, page_image)
        except LLMError as e:
            log.warning("拆题复核未完成，沿用原结果：%s", e)
            return None

    return review


async def _review(units: list[Unit], groups: list[dict], build: BuildFn, found: list[str], settings: Settings,
                  page_image: Callable[[int], str | None] | None) -> tuple[list[dict], str] | None:
    by_alias = {f"u{i}": u for i, u in enumerate(units)}
    alias = {u.id: a for a, u in by_alias.items()}
    order = {u.id: i for i, u in enumerate(units)}
    # 题目编号在整个过程中不变，新增的题接着编号
    current: dict[str, dict] = {f"q{i}": {**g, "units": list(g["units"]), "answer_units": list(g["answer_units"])}
                                for i, g in enumerate(groups, 1)}
    counter = len(current)
    edits = 0

    def ordered() -> list[tuple[str, dict]]:
        return sorted(((k, g) for k, g in current.items() if g["units"]), key=lambda x: order[x[1]["units"][0]])

    def describe(key: str, q: Question, g: dict) -> str:
        span = ",".join(alias[i] for i in g["units"])
        ans = f"，答案单元 {','.join(alias[i] for i in g['answer_units'])}" if g["answer_units"] else ""
        flags = f"，疑点：{'、'.join(q.flags)}" if q.flags else ""
        return f"{key}｜题号 {q.printed_no or '无'}｜{q.type}｜选项 {len(q.options)} 个｜单元 {span}{ans}{flags}｜{q.stem[:40]}"

    def overview() -> str:
        pairs = ordered()
        lines = [describe(k, q, g) for (k, g), q in zip(pairs, build([g for _, g in pairs]))]
        used = {i for _, g in pairs for i in g["units"] + g["answer_units"]}
        free = [f"{a}（第 {u.page} 页）：{u.text[:50]}" for a, u in by_alias.items() if u.id not in used]
        return "题目：\n" + "\n".join(lines) + "\n\n未归入任何题的单元：\n" + ("\n".join(free[:80]) or "无")

    def pick(names: list[str]) -> list[str]:
        unknown = [n for n in names if n not in by_alias]
        if unknown:
            raise ValueError(f"没有单元 {'、'.join(unknown[:5])}")
        return sorted({by_alias[n].id for n in names}, key=order.__getitem__)

    def assign(key: str, args: AddQuestion, old: dict | None) -> ToolResult:
        nonlocal edits
        ids, ans = pick(args.units), pick(args.answer_units)
        if not ids:
            raise ValueError("units 不能为空")
        if set(ids) & set(ans):
            raise ValueError("同一个单元不能同时在 units 和 answer_units 中")
        if args.type and args.type not in QTYPES:
            raise ValueError(f"type 只能是 {'、'.join(QTYPES)}")
        for k, g in current.items():
            if k != key:
                for name in ("units", "answer_units"):
                    g[name] = [i for i in g[name] if i not in ids and i not in ans]
        current[key] = {"type": args.type or (old or {}).get("type"), "score": (old or {}).get("score"), "units": ids,
                        "answer_units": ans}
        edits += 1
        pairs = ordered()
        built = dict(zip([k for k, _ in pairs], build([g for _, g in pairs])))
        q = built[key]
        text = q.stem + "".join(f"\n{'ABCDEFGH'[i]}．{o}" for i, o in enumerate(q.options[:8]))
        rest = issues(list(built.values()))
        return ToolResult(f"已更新：{describe(key, q, current[key])}\n题目内容：\n{text[:800]}\n\n"
                          f"目前的疑点：{'；'.join(rest) or '无'}")

    async def read(args: ReadUnits, _: bool) -> ToolResult:
        rows = [f"{a}｜第 {u.page} 页｜{u.text[:READ_CHARS]}" for a, u in list(by_alias.items())[
            max(0, args.start):max(0, args.start) + min(READ_MAX, args.end - max(0, args.start) + 1)]]
        return ToolResult("\n".join(rows) or "没有这些单元")

    async def view(args: ViewPage, _: bool) -> ToolResult:
        url = await asyncio.to_thread(page_image, args.page) if page_image else None
        return ToolResult(f"第 {args.page} 页见图片", [url]) if url else ToolResult(f"没有第 {args.page} 页的图片")

    async def add(args: AddQuestion, _: bool) -> ToolResult:
        nonlocal counter
        counter += 1
        return assign(f"q{counter}", args, None)

    async def update(args: UpdateQuestion, _: bool) -> ToolResult:
        if args.id not in current:
            raise ValueError(f"没有题目 {args.id}")
        old = current[args.id]
        if not args.answer_units:  # 没有给出答案单元时保留原来的
            args.answer_units = [alias[i] for i in old["answer_units"] if alias[i] not in args.units]
        return assign(args.id, args, old)

    async def delete(args: DeleteQuestion, _: bool) -> ToolResult:
        nonlocal edits
        if current.pop(args.id, None) is None:
            raise ValueError(f"没有题目 {args.id}")
        edits += 1
        return ToolResult(f"已删除 {args.id}\n\n{overview()}")

    async def finish(args: Finish, _: bool) -> ToolResult:
        return ToolResult("", final=args.summary.strip())

    tools = [Tool("read_units", "查看一段版面单元的完整原文", ReadUnits, read)]
    if page_image is not None:
        tools.append(Tool("view_page", "查看原卷某一页的图片", ViewPage, view))
    tools += [
        Tool("update_question", "修改一道题包含的单元（给出完整的单元列表）", UpdateQuestion, update),
        Tool("add_question", "补上一道漏掉的题", AddQuestion, add),
        Tool("delete_question", "删去误识别的题，其单元变为未归属", DeleteQuestion, delete),
        Tool("finish", "核对完成", Finish, finish, final=True),
    ]
    run = await run_agent(SYSTEM, f"疑点：\n{chr(10).join(found)}\n\n{overview()}", tools, settings,
                          purpose="agent_segment", max_steps=MAX_STEPS)
    if not edits:
        return None
    fixed = [g for _, g in ordered()]
    before = {i for g in groups for i in g["units"] + g["answer_units"]}
    after = {i for g in fixed for i in g["units"] + g["answer_units"]}
    remaining = issues(build(fixed)) if fixed else found
    if not fixed or len(before & after) < MIN_KEPT * len(before) or len(remaining) > len(found):
        log.info("拆题复核的修正未采用：疑点 %d → %d，保留单元 %d/%d", len(found), len(remaining), len(before & after), len(before))
        return None
    note = f"Agent 复核拆题：调整 {edits} 处" + (f"（{run.result[:80]}）" if run.result else "")
    return fixed, note
