"""Pure AST-based arithmetic calculator tool (never uses eval/exec)."""

import ast
import operator
from collections.abc import Callable
from typing import ClassVar

from contracts._types import ContractModel

_BIN_OPS: dict[type[ast.operator], Callable[[float, float], float]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY_OPS: dict[type[ast.unaryop], Callable[[float], float]] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}
_MAX_EXPONENT = 1000.0


class CalculatorInput(ContractModel):
    expression: str


class CalculatorOutput(ContractModel):
    result: float


def _eval_node(node: ast.AST) -> float:
    if isinstance(node, ast.Expression):
        return _eval_node(node.body)
    if (
        isinstance(node, ast.Constant)
        and isinstance(node.value, int | float)
        and not isinstance(node.value, bool)
    ):
        return float(node.value)
    if isinstance(node, ast.UnaryOp):
        unary_fn = _UNARY_OPS.get(type(node.op))
        if unary_fn is None:
            raise ValueError(f"unsupported unary operator: {type(node.op).__name__}")
        return unary_fn(_eval_node(node.operand))
    if isinstance(node, ast.BinOp):
        bin_fn = _BIN_OPS.get(type(node.op))
        if bin_fn is None:
            raise ValueError(f"unsupported binary operator: {type(node.op).__name__}")
        left = _eval_node(node.left)
        right = _eval_node(node.right)
        if isinstance(node.op, ast.Div | ast.FloorDiv | ast.Mod) and right == 0.0:
            raise ValueError("division by zero")
        if isinstance(node.op, ast.Pow) and abs(right) > _MAX_EXPONENT:
            raise ValueError("exponent too large")
        return float(bin_fn(left, right))
    raise ValueError(f"unsupported AST node: {type(node).__name__}")


class CalculatorTool:
    name: ClassVar[str] = "calculator"
    description: ClassVar[str] = "Evaluate a basic arithmetic expression safely."
    InputModel: ClassVar[type[CalculatorInput]] = CalculatorInput
    OutputModel: ClassVar[type[CalculatorOutput]] = CalculatorOutput
    side_effecting: ClassVar[bool] = False

    async def run(self, args: CalculatorInput) -> CalculatorOutput:
        try:
            tree = ast.parse(args.expression.strip(), mode="eval")
        except SyntaxError as exc:
            raise ValueError(f"invalid arithmetic expression: {exc}") from exc
        return CalculatorOutput(result=_eval_node(tree))
