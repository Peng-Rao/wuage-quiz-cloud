"""排版校验与计算器：只允许改排版，不允许改内容。"""

import pytest

from app.pipeline.calculator import calculate
from app.pipeline.typeset import canonical, changed_content, lint, same_content, tidy


@pytest.mark.parametrize("before,after", [
    ("已知 x² + 5 = 20", "已知 $x^{2}+5=20$"),
    ("(1)求a；(2)求b", "（1）求 $a$；\n（2）求 $b$"),
    ("3 × 4 ≤ 20", r"$3\times4\leq20$"),
    ("∠A＝30°，sin α", r"$\angle A=30°$，$\sin\alpha$"),
])
def test_layout_changes_are_allowed(before, after):
    assert canonical(before) == canonical(after) and changed_content(before, after) is None


@pytest.mark.parametrize("before,after", [
    ("已知 3x + 5 = 20，求 x", "已知 $3x+5=26$，求 $x$"),
    ("已知 a > b，求 c", "已知 $a<b$，求 $c$"),
    ("下列说法不正确的是哪一项", "下列说法中关于声音传播的说法完全正确的是哪一项"),
])
def test_content_changes_are_rejected(before, after):
    assert changed_content(before, after)


@pytest.mark.parametrize("before,after,same", [
    ("①. ﹣64 ②. （﹣1）$^{n}$$^{+1}$n$^{2}$+3", "（1）$-64$；（2）$(-1)^{n+1}n^2+3$", True),
    ("3.61×10$^{8}$", r"$3.61\times10^{8}$", True),
    ("80$^{\\circ}$，x²", "$80°$，$x^2$", True),
    ("$\\frac{1}{2}$", "$\\dfrac{1}{2}$", True),
    ("Fe$_{2}$O$_{3}$+3H$_{2}$", "Fe2O3+3H2", False),
    ("$\\sqrt{39}$米", "39米", False),
    ("80°", "80", False),
    ("$\\frac{1}{2}$", "1，2", False),
    ("普通豆沙饼的单价是2元，蛋黄豆沙饼的单价是4元", "普通豆沙月饼的单价是2元，蛋黄豆沙月饼的单价是4元", False),
    ("（1）$EF=8$", "（1）$EF=8$米", False),
])
def test_same_content_for_paper_answers(before, after, same):
    assert same_content(before, after) is same


def test_only_noise_can_be_removed():
    before = "如图所示，小明骑车上学。 物理试题 第 2 页 共 6 页"
    assert changed_content(before, "如图所示，小明骑车上学。物理试题", removed=["第 2 页 共 6 页"]) is None
    assert "不像页眉页脚" in changed_content(before, "如图所示。", removed=["小明骑车上学"])
    assert "不是原文片段" in changed_content(before, "如图所示。", removed=["第 9 页"])


def test_relaxed_allows_fixing_recognition_errors():
    before, after = "质量为 5O0g 的铜块，放入 [公式] 的水中，求温度", r"质量为 $500\ \mathrm{g}$ 的铜块，放入 $80℃$ 的水中，求温度"
    assert changed_content(before, after) and changed_content(before, after, relaxed=True) is None
    assert "相差过大" in changed_content(before, "另一道完全不同的题", relaxed=True)


def test_lint():
    assert lint("设 $x^2=1$，则\n$$\\frac{1}{2}$$") == []
    for bad in ("设 $x=1，则", r"则 $\frac{1}{2$", r"则 \frac{1}{2}", "**加粗**", r"$\ce{H2O}$", "放入[公式]中",
                r"$\left(x$"):
        assert lint(bad), bad


def test_tidy_restores_backslashes_lost_in_json():
    assert tidy("$\x0crac{1}{2}\times3$") == r"$\frac{1}{2}\times3$"
    assert tidy("一 \n\n\n二") == "一\n二"
    assert tidy(r"\(x\) 与 \[y\]") == "$x$ 与 $$y$$"


def test_calculator():
    assert "19/5" in calculate("(3+5)*2/5 + 3/5") or "3.8" in calculate("(3+5)*2/5 + 3/5")
    assert "10" in calculate("C(5,2)")
    assert "3" in calculate("sqrt(9)")


@pytest.mark.parametrize("expr", ["__import__('os')", "9**9**9**9", "(1).__class__", "open('x')", "1/0", "x+1", ""])
def test_calculator_is_safe(expr):
    # 不执行代码、不耗尽资源；要么返回说明，要么抛出由 Agent 循环转述的 ValueError
    try:
        assert "=" not in calculate(expr)
    except ValueError:
        pass
