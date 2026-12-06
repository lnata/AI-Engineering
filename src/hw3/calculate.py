"""Arithmetic limited to numbers, + - * /, parentheses, min and max. No names, no attributes."""

from __future__ import annotations

import ast


class UnsafeExpression(ValueError):
    pass


def _eval(node: ast.AST) -> float:
    if isinstance(node, ast.Expression):
        return _eval(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return float(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        return -_eval(node.operand)
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)):
        left = _eval(node.left)
        right = _eval(node.right)
        if isinstance(node.op, ast.Add):
            return left + right
        if isinstance(node.op, ast.Sub):
            return left - right
        if isinstance(node.op, ast.Mult):
            return left * right
        if right == 0:
            raise ZeroDivisionError("division by zero")
        return left / right
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"min", "max"}:
        if not node.args:
            raise UnsafeExpression("min/max need arguments")
        values = [_eval(arg) for arg in node.args]
        return min(values) if node.func.id == "min" else max(values)
    raise UnsafeExpression("expression allows only numbers, + - * /, parentheses, min and max")


def calculate(expression: str) -> dict:
    tree = ast.parse(expression, mode="eval")
    value = _eval(tree)
    return {"status": "ok", "expression": expression, "value": value}
