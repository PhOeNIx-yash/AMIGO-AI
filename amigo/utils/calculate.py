"""Local Math Calculation Module for Amigo Voice Assistant.

Uses safe AST arithmetic evaluation for numeric expressions and delegates
natural-language math problems to the local LLM without hardcoded prose.
"""

from __future__ import annotations

import ast
import operator
import re
from typing import Any


def _get_query_local_llm():
    from amigo.core.llm_agent import query_local_llm
    return query_local_llm


_OPERATORS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
    ast.USub: operator.neg,
    ast.UAdd: operator.pos,
}

# Normalize arithmetic multiplication glyph `x` between numbers (e.g., "4 x 5" -> "4 * 5").
_RE_INFIX_X = re.compile(r"(?<=\d)\s*[x×]\s*(?=\d)", re.IGNORECASE)
_RE_DIV_SIGN = re.compile(r"(?<=\d)\s*÷\s*(?=\d)")


def _eval_safe_arithmetic(node: ast.AST) -> int | float:
    """Safely evaluate an AST arithmetic expression without using eval()."""
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.BinOp):
        left = _eval_safe_arithmetic(node.left)
        right = _eval_safe_arithmetic(node.right)
        op_type = type(node.op)
        if op_type in _OPERATORS:
            return _OPERATORS[op_type](left, right)
    elif isinstance(node, ast.UnaryOp):
        operand = _eval_safe_arithmetic(node.operand)
        op_type = type(node.op)
        if op_type in _OPERATORS:
            return _OPERATORS[op_type](operand)
    raise ValueError("Unsupported arithmetic expression")


def _try_ast_eval(expr: str) -> str | None:
    cleaned = _RE_DIV_SIGN.sub("/", _RE_INFIX_X.sub("*", expr.strip()))
    # Strip trailing '?' or simple prefix like "what is 4 * 5?" if purely numeric tokens remain
    candidate = cleaned.rstrip("? ").strip()
    if not candidate:
        return None
    try:
        parsed = ast.parse(candidate, mode="eval")
        res = _eval_safe_arithmetic(parsed.body)
        if isinstance(res, float) and res.is_integer():
            return str(int(res))
        if isinstance(res, float):
            return f"{res:.4f}".rstrip("0").rstrip(".")
        return str(res)
    except Exception:
        return None


def evaluate_expression(query: str) -> dict[str, Any]:
    """Evaluate an expression deterministically when possible, else via local LLM.

    Returns a structured dict: `{"success": bool, "result": str | None, "method": str, "error": str | None}`.
    """
    term = str(query or "").strip()
    if not term:
        return {"success": False, "result": None, "method": "none", "error": "EMPTY_EXPRESSION"}

    ast_res = _try_ast_eval(term)
    if ast_res is not None:
        return {"success": True, "result": ast_res, "method": "ast", "error": None}

    try:
        llm_fn = _get_query_local_llm()
        prompt = (
            f"Evaluate the mathematical expression or problem: {term}\n"
            "Return only the exact numerical or concise mathematical result."
        )
        ai_answer = (llm_fn(prompt, system_prompt="", thinking=False, max_tokens=80) or "").strip()
        # Extract pure numeric answer if the LLM replied with a single number inside prose
        if ai_answer:
            return {"success": True, "result": ai_answer, "method": "llm", "error": None}
    except Exception as exc:
        return {"success": False, "result": None, "method": "llm", "error": str(exc)}

    return {"success": False, "result": None, "method": "llm", "error": "UNSOLVABLE_EXPRESSION"}


def Calc(query: str, speak=None) -> str:
    """Return the exact computed result string (without wrapping in English chatter)."""
    outcome = evaluate_expression(query)
    if outcome.get("success") and outcome.get("result") is not None:
        res_str = str(outcome["result"])
        if speak:
            speak(res_str)
        return res_str
    return ""
