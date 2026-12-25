"""The debt figures in the docs must match the register itself."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEBT = (ROOT / "docs/known_debt.md").read_text(encoding="utf-8")


def _count() -> dict[str, int]:
    open_items: set[str] = set()
    resolved: set[str] = set()
    decided: set[str] = set()
    for line in DEBT.splitlines():
        if m := re.match(r"\| (~~)?(D\d+(?:-cleanup)?)(?:~~)? \|", line):
            if m[1]:
                resolved.add(m[2])
            elif "DECIDED-NO-ACTION" in line:
                decided.add(m[2])
            else:
                open_items.add(m[2])
    for m in re.finditer(r"(?ms)^### (D\d+) (.*?)(?=^#{2,3} |\Z)", DEBT):
        status = re.search(r"\*\*Status:?\*\*:?\s*(OPEN|TRACKED|RESOLVED|CLOSED)", m[2])
        assert status, f"{m[1]} has no recognised status"
        (open_items if status[1] in {"OPEN", "TRACKED"} else resolved).add(m[1])
    assert not open_items & resolved, "an item is both open and resolved"
    return {"open": len(open_items), "resolved": len(resolved), "decided": len(decided)}


def _figure(text: str, label: str) -> int:
    match = re.search(rf"^\| {re.escape(label)}[^|]*\| (\d+) \|", text, re.M)
    assert match, label
    return int(match[1])


def test_debt_figures_match_the_register() -> None:
    count = _count()
    index = (ROOT / "INDEX.md").read_text(encoding="utf-8")
    for text in (DEBT, index):
        assert _figure(text, "Open technical debt") == count["open"]
        assert _figure(text, "Resolved technical debt") == count["resolved"]
        assert _figure(text, "Decided, no action") == count["decided"]
    assert _figure(index, "Total tracked") == sum(count.values()) + _figure(
        index, "Closed methodological findings"
    )
