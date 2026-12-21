"""The closing step's comparison of a question's figures with the limits its sources state
(pure; Deep chat's ledger answer, docs/retrieval.md §Figures compared in code).

The model only maps figures and limits to an `evaluate_condition` tree. Code checks
every part against the text: each fact is a figure the question gives, each limit is a
figure one of the quotes states, in the same dimension as its fact. Code also converts
the units and decides PASS or FAIL (`tools._evaluate_condition_impl`).
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Any, cast

import quantity

_CMP = {">", ">=", "<", "<=", "==", "!="}
_JSON_RE = re.compile(r"\{.*\}", re.S)


@dataclass(frozen=True)
class Verified:
    facts: dict[str, str]
    condition: dict[str, Any]
    quotes: list[tuple[str, str]]  # (ref, sentence) of the quotes whose limits it uses


def spec_from_reply(reply: str) -> dict[str, Any] | None:
    """The {"facts": …, "condition": …} object in the model's reply; None without one."""
    m = _JSON_RE.search(reply)
    try:
        spec = json.loads(m.group(0)) if m else None
    except json.JSONDecodeError:
        return None
    if not isinstance(spec, dict):
        return None
    s = cast(dict[str, Any], spec)
    facts, condition = s.get("facts"), s.get("condition")
    if not (isinstance(facts, dict) and facts and isinstance(condition, dict) and condition):
        return None
    return s


def _same(a: quantity.Quantity, b: quantity.Quantity) -> bool:
    return a.dim == b.dim and math.isclose(a.value, b.value, rel_tol=1e-9)


def _facts(raw: object, question: str) -> dict[str, quantity.Quantity] | None:
    """The facts as quantities, when each is a figure the question gives."""
    given = quantity.find(question)
    out: dict[str, quantity.Quantity] = {}
    for name, value in cast(dict[str, Any], raw).items():
        q = quantity.parse(value) if isinstance(value, str) else None
        if q is None or not any(_same(q, g) for g in given):
            return None
        out[str(name)] = q
    return out


def _limit_quote(
    value: object, fact: quantity.Quantity, limits: list[tuple[str, str]]
) -> tuple[str, str] | None:
    """The quote stating `value`, when it is a figure in the dimension of its fact."""
    q = quantity.parse(value) if isinstance(value, str) else None
    if q is None or q.dim != fact.dim:
        return None
    return next((x for x in limits if any(_same(q, f) for f in quantity.find(x[1]))), None)


def _leaf(
    node: dict[str, Any], facts: dict[str, quantity.Quantity], limits: list[tuple[str, str]]
) -> list[tuple[str, str]] | None:
    fact = facts.get(str(node.get("fact")))
    keys = ("value",) if node.get("op") in _CMP else ("low", "high")
    found = [_limit_quote(node.get(k), fact, limits) if fact else None for k in keys]
    return None if any(f is None for f in found) else [f for f in found if f is not None]


def _uses(
    node: object, facts: dict[str, quantity.Quantity], limits: list[tuple[str, str]]
) -> list[tuple[str, str]] | None:
    """The quotes a valid condition node uses; None for a node that fails a check."""
    if not isinstance(node, dict):
        return None
    n = cast(dict[str, Any], node)
    op = n.get("op")
    if op in _CMP or op == "between":
        return _leaf(n, facts, limits)
    args = [n.get("arg")] if op == "not" else n.get("args") if op in ("and", "or") else None
    if not isinstance(args, list) or not args:
        return None
    parts = [_uses(a, facts, limits) for a in cast(list[Any], args)]
    return None if any(p is None for p in parts) else [q for p in parts if p for q in p]


def verified(
    spec: dict[str, Any] | None, question: str, limits: list[tuple[str, str]]
) -> Verified | None:
    """`spec` when every fact is a figure of the question and every limit a figure of a
    quote in the same dimension; None otherwise (the model invented or mismatched one)."""
    if spec is None:
        return None
    condition = _unnegated(spec["condition"])
    facts = _facts(spec["facts"], question)
    used = _uses(condition, facts, limits) if facts else None
    if not used:
        return None
    return Verified(
        facts={k: v.text for k, v in facts.items()} if facts else {},
        condition=cast(dict[str, Any], condition),
        quotes=list(dict.fromkeys(used)),
    )


def _unnegated(condition: Any) -> Any:
    """`condition` without a NOT around it: the block reports the quoted rule's own
    condition, and a model asking "is it the other category?" would invert that verdict."""
    while isinstance(condition, dict) and condition.get("op") == "not":  # pyright: ignore[reportUnknownMemberType]
        condition = condition.get("arg")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    return condition  # pyright: ignore[reportUnknownVariableType]


def block(evaluation: str, quotes: list[tuple[str, str]], labels: dict[str, str]) -> str:
    """The code-written section: the limits quoted, the evaluator's trace, what it means."""
    passed = evaluation.rstrip().endswith("## Result: PASS")
    verdict = labels["pass"] if passed else labels["fail"]
    return "\n".join(
        [
            labels["heading"],
            labels["lead"],
            *(f'- "{s}" [Source: {r}]' for r, s in quotes),
            "",
            "```text",
            evaluation,
            "```",
            "",
            labels["result"].format(verdict=verdict),
        ]
    )
