"""给 Agent 用的计算器：只解析算术表达式（AST 白名单），不执行代码。整数、小数、分数按精确值计算。"""

import ast
import math
import operator
from fractions import Fraction
from typing import Any

MAX_CHARS = 300
# 结果位数上限，避免 9**9**9 之类耗尽资源
MAX_BITS = 4096

_REPLACE = {"×": "*", "·": "*", "÷": "/", "^": "**", "−": "-", "–": "-", "（": "(", "）": ")", "，": ",", "π": "pi", "√": "sqrt"}
_BIN = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.Mod: operator.mod, ast.FloorDiv: operator.floordiv}
_CMP = {ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt, ast.LtE: operator.le, ast.Gt: operator.gt,
        ast.GtE: operator.ge}
_NAMES = {"pi": math.pi, "e": math.e}


def _int(x: Any, limit: int) -> int:
    if x != int(x) or not 0 <= x <= limit:
        raise ValueError(f"参数须为 0–{limit} 的整数")
    return int(x)


def _sqrt(x: Any) -> Any:
    if x < 0:
        raise ValueError("负数不能开平方")
    if isinstance(x, Fraction):
        n, d = math.isqrt(x.numerator), math.isqrt(x.denominator)
        if n * n == x.numerator and d * d == x.denominator:
            return Fraction(n, d)
    return math.sqrt(x)


_FUNCS: dict[str, Any] = {
    "sqrt": _sqrt, "abs": abs, "sin": math.sin, "cos": math.cos, "tan": math.tan, "asin": math.asin, "acos": math.acos,
    "atan": math.atan, "ln": math.log, "lg": math.log10, "log": lambda x, base=10: math.log(x, base), "exp": math.exp,
    "rad": math.radians, "deg": math.degrees, "max": max, "min": min,
    "factorial": lambda n: Fraction(math.factorial(_int(n, 170))),
    "C": lambda n, k: Fraction(math.comb(_int(n, 1000), _int(k, 1000))),
    "A": lambda n, k: Fraction(math.perm(_int(n, 170), _int(k, 170))),
}


def _pow(a: Any, b: Any) -> Any:
    if isinstance(b, Fraction) and b.denominator == 1 and isinstance(a, Fraction):
        n = int(b)
        if max(a.numerator.bit_length(), a.denominator.bit_length()) * abs(n) > MAX_BITS:
            raise ValueError("结果过大")
        return a ** n
    out = float(a) ** float(b)
    if isinstance(out, complex):
        raise ValueError("结果不是实数")
    return out


def _eval(node: ast.AST) -> Any:
    if isinstance(node, ast.Expression):
        return _eval(node.body)
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        return Fraction(str(node.value))
    if isinstance(node, ast.Name) and node.id in _NAMES:
        return _NAMES[node.id]
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        v = _eval(node.operand)
        return -v if isinstance(node.op, ast.USub) else v
    if isinstance(node, ast.BinOp):
        a, b = _eval(node.left), _eval(node.right)
        if isinstance(node.op, ast.Pow):
            return _pow(a, b)
        if type(node.op) in _BIN:
            return _BIN[type(node.op)](a, b)
    if isinstance(node, ast.Compare) and len(node.ops) == 1 and type(node.ops[0]) in _CMP:
        return _CMP[type(node.ops[0])](_eval(node.left), _eval(node.comparators[0]))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FUNCS and not node.keywords:
        return _FUNCS[node.func.id](*[_eval(a) for a in node.args])
    raise ValueError("只支持数字、+ - * / ** 、比较和 sqrt、sin、log 等函数，不支持变量和方程")


def calculate(expression: str) -> str:
    """返回计算结果的文字说明；不能计算时抛出 ValueError。"""
    text = "".join(_REPLACE.get(ch, ch) for ch in expression.strip())
    if len(text) > MAX_CHARS:
        raise ValueError("算式过长，请分步计算")
    try:
        v = _eval(ast.parse(text, mode="eval"))
    except (SyntaxError, TypeError, RecursionError) as e:
        raise ValueError(f"算式格式有误：{expression[:60]}") from e
    except (ZeroDivisionError, OverflowError) as e:
        raise ValueError("除数为 0 或结果过大") from e
    if isinstance(v, bool):
        return "成立" if v else "不成立"
    if isinstance(v, Fraction):
        if v.denominator == 1:
            return str(v.numerator)
        return f"{v}（≈ {float(v):.8g}）"
    return f"≈ {v:.10g}"
