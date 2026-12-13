"""Builds the prompt an agent receives for one job."""

from __future__ import annotations

from trefoil.cards import TaskCard
from trefoil.handoff import REPORT_INSTRUCTIONS


def build_prompt(card: TaskCard, role: str, extra_sections: tuple[tuple[str, str], ...] = ()) -> str:
    """The card's goal and body, the evidence checks, the limits, any extra sections
    (handoff packet, project-map slices) supplied by the caller, then the request
    for the report block that becomes the next handoff packet."""
    parts = [
        f"# Task: {card.goal}",
        f"You are working in the `{card.lane}` lane with the role `{role}`.",
    ]
    if card.body:
        parts.append(card.body)
    checks = "\n".join(f"- {check.describe()}" for check in card.done_when)
    parts.append(
        "## Done when\n"
        "After you exit, these checks run outside your session. "
        "Only their results decide whether the task is done; your own statement is not used.\n"
        f"{checks}"
    )
    limits = []
    if card.quota.max_minutes is not None:
        limits.append(f"- Wall-clock limit: {card.quota.max_minutes:g} minutes. The run is stopped after that.")
    if card.quota.max_turns is not None:
        limits.append(f"- Turn limit: {card.quota.max_turns}.")
    if limits:
        parts.append("## Limits\n" + "\n".join(limits))
    for title, text in extra_sections:
        parts.append(f"## {title}\n{text.strip()}")
    parts.append(f"## Report\n{REPORT_INSTRUCTIONS}")
    return "\n\n".join(parts) + "\n"
