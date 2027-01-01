"""排版校验：Agent 可以重新排版题目，但不能改动内容。

- canonical()：把文本化为只剩数字、运算符、字母、汉字的序列，去掉排版差异（空白、标点、全半角、LaTeX 命令、上下标写法），
  「x²」「x^2」「$x^{2}$」得到相同结果。
- changed_content()：比较排版前后的 canonical，数字或运算符有出入、文字相差较多时说明原因；Agent 据此修正后重新提交。
- same_content()：内容完全相同，没有丢失上下标、根号等，用于不允许改写的原卷答案。
- lint()：页面（KaTeX + 纯文本）无法正确显示的写法：$ 不成对、花括号不配对、公式没有用 $ 包裹、Markdown 标记等。
"""

import re
import unicodedata
from collections import Counter
from difflib import SequenceMatcher

_GREEK = {
    "alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ", "epsilon": "ε", "varepsilon": "ε", "eta": "η",
    "theta": "θ", "lambda": "λ", "mu": "μ", "nu": "ν", "xi": "ξ", "pi": "π", "rho": "ρ", "sigma": "σ", "tau": "τ",
    "phi": "φ", "varphi": "φ", "omega": "ω", "Omega": "Ω", "Phi": "Φ", "Sigma": "Σ", "Theta": "Θ", "Lambda": "Λ",
}
_OPS = {"times": "×", "div": "÷", "le": "≤", "leq": "≤", "leqslant": "≤", "ge": "≥", "geq": "≥", "geqslant": "≥",
        "ne": "≠", "neq": "≠", "pm": "±", "lt": "<", "gt": ">"}
_FUNCS = {"sin", "cos", "tan", "cot", "log", "ln", "lg", "lim", "max", "min"}
_LATEX = {**_GREEK, **_OPS, **{f: f for f in _FUNCS}}

_OPTION_LABEL_RE = re.compile(r"(?<![A-Za-z0-9])[A-H]\s*[.．、](?!\d)")
_ENV_RE = re.compile(r"\\(?:begin|end)\s*\{[a-zA-Z*]+\}(?:\{[lcr| ]+\})?")
_COMMAND_RE = re.compile(r"\\([a-zA-Z]+)")
_TOKEN_RE = re.compile(r"\d+(?:\.\d+)?|[+\-=<>×÷≤≥≠±]|[^\W\d_]")
_NUMBER_OR_OP = re.compile(r"^(?:\d+(?:\.\d+)?|[+\-=<>×÷≤≥≠±])$")

# 允许删去的内容：页眉页脚、密封线、水印等，不属于题目
NOISE_RE = re.compile(r"第\s*\d+\s*页|共\s*\d+\s*页|^\s*\d{1,3}\s*(?:/\s*\d{1,3}\s*)?$|学科网|组卷网|菁优网|公众号|扫码|"
                      r"https?://|www\.|密封线|装订线|准考证号|考场号|座位号|姓\s*名")

# 不改动内容时的最低相似度；看过原卷图片后可以修正识别错误，放宽
STRICT_RATIO = 0.94
RELAXED_RATIO = 0.7


def canonical(text: str) -> list[str]:
    t = _ENV_RE.sub(" ", text or "")
    t = _COMMAND_RE.sub(lambda m: f" {_LATEX.get(m.group(1), '')} ", t)
    t = _OPTION_LABEL_RE.sub(" ", t)
    t = unicodedata.normalize("NFKC", t)
    t = re.sub(r"[−–—―‐‑]", "-", t)
    t = re.sub(r"-{2,}", " ", t)  # 破折号
    # Δ 与 △ 常互相误用，都不参与比较
    t = re.sub(r"[Δ△∆]", " ", t)
    return _TOKEN_RE.findall(t)


def _diff(a: Counter, b: Counter) -> str:
    lost, added = list((a - b).elements()), list((b - a).elements())
    parts = [f"少了 {'、'.join(lost[:8])}"] if lost else []
    return "，".join(parts + ([f"多了 {'、'.join(added[:8])}"] if added else []))


def changed_content(before: str, after: str, *, removed: list[str] | None = None, relaxed: bool = False) -> str | None:
    """排版后内容有改动时返回说明，没有时为 None。removed 为有意删去的页眉页脚等，须是原文片段。"""
    for part in removed or []:
        if not part.strip():
            continue
        if part not in before:
            return f"removed 中的「{part[:30]}」不是原文片段"
        if len(part) > 60 or not NOISE_RE.search(part):
            return f"「{part[:30]}」不像页眉页脚或水印，不能删去"
        before = before.replace(part, " ", 1)
    a, b = canonical(before), canonical(after)
    if a == b:
        return None
    ratio = SequenceMatcher(None, a, b, autojunk=False).ratio()
    if relaxed:
        return None if ratio >= RELAXED_RATIO else f"与原文相差过大（相似度 {ratio:.0%}），请保留原题内容"
    nums = [Counter(x for x in s if _NUMBER_OR_OP.match(x)) for s in (a, b)]
    if nums[0] != nums[1]:
        return f"数字或运算符与原文不一致：{_diff(*nums)}"
    if ratio < STRICT_RATIO:
        return f"文字与原文不一致（相似度 {ratio:.0%}）：{_diff(Counter(a), Counter(b))}"
    return None


_SCRIPT_RE = re.compile(r"[_^]\s*(\{[^{}]*\}|\\[a-zA-Z]+|[^\s{}\\])|([⁰¹²³⁴-⁹⁺⁻ⁿ₀-₉₊₋]+)")
# canonical() 不比较、但丢失后含义会变的写法
_MARKS = {"根号": r"√|\\sqrt", "分数线": r"[/／½⅓¼]|\\[dt]?frac", "度": r"[°℃]|\\circ", "百分号": r"[%％]",
          "无穷": r"∞|\\infty", "并集": r"∪|\\cup", "交集": r"∩|\\cap"}


def _marks(text: str) -> Counter:
    """上下标中的字符，以及根号、分数线等符号的个数。"""
    scripts = Counter(x for m in _SCRIPT_RE.finditer(text) for x in "".join(canonical(m[1] or m[2])))
    return scripts + Counter({name: len(re.findall(p, text)) for name, p in _MARKS.items()})


def same_content(before: str, after: str) -> bool:
    """只有排版不同：文字、数字、运算符及其顺序一致，原有的上下标、根号、分数线等没有丢失。"""
    return canonical(before) == canonical(after) and not _marks(before) - _marks(after)


# ---------------- 整理与检查 ----------------

MATH_RE = re.compile(r"(\$\$[\s\S]+?\$\$|\$[^$\n]+?\$)")
# JSON 中少写一个反斜杠时，\frac \times \beta \right 的首字母被当成控制字符
_CONTROL = {
    "\x0c": (r"\f", "rac|orall"), "\x08": (r"\b", "eta|ar|ecause|egin|inom|ot|ig"),
    "\t": (r"\t", "imes|ext|an|heta|riangle|frac|o|au|ilde|herefore"), "\r": (r"\r", "ight|ho|angle|eq|m"),
}
_NEWLINE_CMD_RE = re.compile(r"\n(?=(?:eq|e|u|abla|otin|mid|leq|geq|ot|i)(?![a-z]))")
_BARE_TEX_RE = re.compile(r"\\[a-zA-Z]{2,}|[\^_]\{")
_UNSUPPORTED_RE = re.compile(r"\\(?:ce|pu|SI|si|unit|chemfig|includegraphics|begin\{(?:tabular|figure|enumerate|itemize)\})")
_MARKDOWN_RE = re.compile(r"\*\*|```|^#{1,6}\s|^\s*\|?\s*:?-{3,}:?\s*\|", re.MULTILINE)


def tidy(text: str) -> str:
    """不影响内容的整理：还原被吃掉的反斜杠、统一公式定界符、去掉行尾空白与多余空行。"""
    for ch, (cmd, rest) in _CONTROL.items():
        text = re.sub(f"{re.escape(ch)}(?=(?:{rest})(?![a-z]))", lambda _, cmd=cmd: cmd, text)
    text = re.sub(r"\\\((.+?)\\\)", lambda m: f"${m.group(1).strip()}$", text, flags=re.DOTALL)
    text = re.sub(r"\\\[(.+?)\\\]", lambda m: f"$${m.group(1).strip()}$$", text, flags=re.DOTALL)
    text = re.sub(r"\$[^$]{1,400}\$", lambda m: _NEWLINE_CMD_RE.sub(r"\\n", m.group()), text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    return re.sub(r"\n{2,}", "\n", text).strip()


def _balanced(tex: str) -> bool:
    depth = 0
    for ch in re.sub(r"\\[{}\\]", "", tex):
        depth += (ch == "{") - (ch == "}")
        if depth < 0:
            return False
    return depth == 0


def lint(text: str) -> list[str]:
    """页面无法正确显示的写法；为空表示可以直接使用。"""
    problems: list[str] = []
    parts = MATH_RE.split(text or "")
    plain = "\n".join(parts[0::2])
    if "$" in plain.replace(r"\$", ""):
        problems.append("$ 不成对，或行内公式中间有换行")
    for tex in parts[1::2]:
        body = tex.strip("$")
        if not _balanced(body):
            problems.append(f"公式花括号不配对：{tex[:40]}")
        elif len(re.findall(r"\\left(?![a-zA-Z])", body)) != len(re.findall(r"\\right(?![a-zA-Z])", body)):
            problems.append(f"\\left 与 \\right 不配对：{tex[:40]}")
        elif re.findall(r"\\begin\{(\w+\*?)\}", body) and \
                Counter(re.findall(r"\\begin\{(\w+\*?)\}", body)) != Counter(re.findall(r"\\end\{(\w+\*?)\}", body)):
            problems.append(f"\\begin 与 \\end 不配对：{tex[:40]}")
    if m := _BARE_TEX_RE.search(plain):
        problems.append(f"公式没有用 $ 包裹：{plain[max(0, m.start() - 10):m.end() + 15].strip()}")
    if m := _UNSUPPORTED_RE.search(text or ""):
        problems.append(f"页面不支持 {m.group()}，请改用基本 LaTeX（化学式用 \\mathrm）")
    if _MARKDOWN_RE.search(plain):
        problems.append("页面不渲染 Markdown，请去掉 **、#、表格线等标记")
    if "[公式]" in (text or "") or "�" in (text or ""):
        problems.append("含有未识别的公式或乱码，请查看原卷后补上")
    return problems
