"""The owner's own words: sealed once, compared at every release, screened at the finish (D49).

A brief made from an owner request carries it on an ``Owner's request, verbatim:`` line
(``seats/*.md``, lint TF04). That line only shows drift to a reviewer who reads it. This
module makes the comparison mechanical:

- **Seal.** ``trefoil seal "the request"`` appends the owner's words to
  ``.trefoil/owner-words.jsonl`` with a fingerprint (``sha256:`` and 16 hex digits of the
  text with its whitespace collapsed; case, punctuation and every word count). A brief
  rendered with ``owner_request`` names the same fingerprint in its front matter
  (``owner_words``).
- **Compare.** ``check`` reads the verbatim line of a brief and finds it among the seals.
  A line that differs from the sealed words, a front matter that names words the owner
  never sealed, a card naming words its brief does not carry, or a brief with
  ``origin: owner`` and no verbatim line is a problem. The governor runs it for every new
  release (``[governor] owner_words``), so a brief handed down from one seat or lane to the
  next is checked each time, not only when someone runs ``trefoil lint``.
- **Screen.** ``screen`` reads a finished task's answer for the seat's own
  ``Request check: met | partly | not met`` line, or a reviewer's ``REQUEST_CHECK.md``.
  The governor turns ``partly`` and ``not met`` into a failed outcome and holds the tasks
  that wait for it (``[governor] request_screen``).

- **Order.** ``order`` checks how a handed-on brief is laid out: the owner's words come
  first, before anything else in the brief, and right after them one
  ``## Analysis from <lane>`` section per lane named in ``[governor] analysis_from`` (their
  judgment, analysis and breakdown), so every lane that receives the brief reads the same
  words and the same breakdown in the same order (``[governor] handoff_order``).

- **Until sealed.** The checks that hold by default (``owner_words``, ``request_screen``,
  ``handoff_order`` and ``[entropy] check``) hold, while the config does not set their key,
  only a brief whose owner request the owner sealed; for every other brief the hold is a
  note (``until_sealed``). So an upgrade never starts holding work that ran the day before:
  before the first ``trefoil seal`` every one of them notes. A key the config sets always
  wins (D74).

Nothing here rewrites a brief or an answer. A seal is the owner's act: seats are told not
to run ``trefoil seal``, and the store is plain JSON lines in the state folder.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from trefoil.timeutil import to_iso

__all__ = [
    "ANALYSIS_HEADING", "CHECK_MODES", "ENTROPY_CHECK", "REQUEST_CHECK_FILE", "SCREEN_MODES", "SEAL_FILE", "UNTIL_SEALED",
    "Check", "Order", "Screen", "Seal", "analysis_sections", "check", "fingerprint", "load_seals", "normalize", "order",
    "quoted_request", "seal", "sealed_request", "screen", "until_sealed", "until_sealed_note",
]  # fmt: skip

SEAL_FILE = "owner-words.jsonl"
REQUEST_CHECK_FILE = "REQUEST_CHECK.md"
CHECK_MODES = ("hold", "note", "off")
SCREEN_MODES = ("strict", "hold", "note", "off")
FRONT_MATTER_KEY = "owner_words"
CLOSE_ENOUGH = 0.6  # above this similarity a differing line is reported as changed words, not unknown words

_LABEL = re.compile(r"(?im)^[ \t>*_]*owner['’]s request, verbatim[ \t*_]*[:：][ \t]*")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s")
_FINGERPRINT = re.compile(r"^sha256:([0-9a-f]{16})$")
_VERDICT = re.compile(
    r"(?im)^[ \t>*_-]*request[ \t]+check[ \t*_]*[:：][ \t*_]*(met|partly|not[ \t]+met)\b[ \t*_]*(?:[-–—:,.][ \t]*)?(.*)$")


def normalize(text: str) -> str:
    """The words with runs of whitespace (line breaks included) collapsed to one space."""
    return " ".join((text or "").split())


def fingerprint(text: str) -> str:
    """``sha256:`` and the first 16 hex digits of the normalized text."""
    return "sha256:" + hashlib.sha256(normalize(text).encode("utf-8")).hexdigest()[:16]


# -- the seal store -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Seal:
    id: str  # the fingerprint
    text: str
    at: str = ""
    note: str = ""


def load_seals(state_dir: Path) -> tuple[tuple[Seal, ...], tuple[str, ...]]:
    """``(seals, problems)``: every readable seal in ``<state_dir>/owner-words.jsonl``,
    oldest first. A line that cannot be read, or whose fingerprint does not fit its words,
    is listed as a problem and left out, so an edited seal never vouches for anything."""
    path = Path(state_dir) / SEAL_FILE
    if not path.is_file():
        return (), ()
    seals: dict[str, Seal] = {}
    problems: list[str] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        return (), (f"{SEAL_FILE}: cannot be read ({exc})",)
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            data = json.loads(line)
            text = data["text"]
            if not isinstance(text, str) or not normalize(text):
                raise ValueError("no words")
        except (ValueError, KeyError, TypeError) as exc:
            problems.append(f"{SEAL_FILE}:{number}: not a seal ({exc})")
            continue
        sealed = fingerprint(text)
        if data.get("id") != sealed:
            problems.append(f"{SEAL_FILE}:{number}: its fingerprint does not fit its words, so it is ignored")
            continue
        seals.setdefault(sealed, Seal(sealed, text, str(data.get("at") or ""), str(data.get("note") or "")))
    return tuple(seals.values()), tuple(problems)


def seal(state_dir: Path, text: str, *, at: datetime, note: str = "") -> tuple[Seal, bool]:
    """Seal the owner's words; returns ``(seal, added)``. Words sealed before are not added again."""
    if not normalize(text):
        raise ValueError("there are no words to seal")
    sealed = fingerprint(text)
    existing, _ = load_seals(state_dir)
    for item in existing:
        if item.id == sealed:
            return item, False
    path = Path(state_dir) / SEAL_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {"id": sealed, "text": text.strip(), "at": to_iso(at), **({"note": note} if note else {})}
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    return Seal(sealed, text.strip(), record["at"], note), True


# -- reading a brief ------------------------------------------------------------------------------


def quoted_request(text: str) -> str | None:
    """The words after the brief's first ``Owner's request, verbatim:`` label, running on to
    the next blank line or heading; ``None`` when the brief has no such label. Front matter
    and a hard-limits block are not part of it."""
    body = _without_front_matter(text or "")
    match = _LABEL.search(body)
    if match is None:
        return None
    first, _, rest = body[match.end():].partition("\n")
    words = [first]
    for line in rest.split("\n"):
        if not line.strip() or _HEADING.match(line) or line.lstrip().startswith("<!--"):
            break
        words.append(line)
    return normalize("\n".join(words))


@dataclass(frozen=True)
class Check:
    status: str  # ok | none (no owner request in the brief) | missing | drift | unsealed | unknown
    reason: str = ""
    seal: str = ""  # the fingerprint of the matching or closest seal

    @property
    def problem(self) -> bool:
        return self.status in ("missing", "drift", "unsealed", "unknown")


def check(brief: str, card: Mapping[str, Any] | None, seals: Sequence[Seal]) -> Check:
    """Compare the brief's verbatim line with the owner's sealed words.

    - ``none``: the brief carries no owner request and does not say it comes from one;
    - ``missing``: ``origin: owner``, or an ``owner_words`` fingerprint, but no verbatim line;
    - ``drift``: the line differs from the words the front matter names, or from the closest seal;
    - ``unknown``: the front matter names a fingerprint the owner never sealed;
    - ``unsealed``: the line matches no seal and no seal is close to it;
    - ``ok``: the line is, word for word, a sealed request (the one the front matter names)."""
    card = card or {}
    named = str(card.get(FRONT_MATTER_KEY) or "").strip().lower()
    origin = str(card.get("origin") or "").strip().lower()
    line = quoted_request(brief)
    if line is None or not line:
        if named:
            return Check("missing", f"the card names the owner's words {named} but the brief carries no "
                                    f"\"Owner's request, verbatim:\" line with them", named)
        if origin == "owner":
            return Check("missing", "the brief comes from an owner request (origin: owner) but does not carry it on "
                                    "an \"Owner's request, verbatim:\" line (lint TF04)")
        return Check("none")
    by_id = {item.id: item for item in seals}
    if named:
        if not _FINGERPRINT.match(named):
            return Check("unknown", f"{FRONT_MATTER_KEY} {named!r} in the front matter is not a fingerprint "
                                    f"(sha256: and 16 hex digits)")
        sealed = by_id.get(named)
        if sealed is None:
            return Check("unknown", f"the card names the owner's words {named}, which the owner never sealed "
                                    f"(trefoil seal)", named)
        if fingerprint(line) != named:
            return Check("drift", f"the owner's words were changed on the way: {_difference(sealed.text, line)}", named)
        return Check("ok", f"the owner's words match the sealed request {named}", named)
    found = by_id.get(fingerprint(line))
    if found is not None:
        return Check("ok", f"the owner's words match the sealed request {found.id}", found.id)
    closest, ratio = _closest(line, seals)
    if closest is not None and ratio >= CLOSE_ENOUGH:
        return Check("drift", f"the owner's words were changed on the way: {_difference(closest.text, line)}",
                     closest.id)
    if not seals:
        return Check("unsealed", "the brief quotes an owner request, but the owner has sealed none yet, so it cannot be "
                                 "checked (trefoil seal \"<the request>\")")
    return Check("unsealed", "the brief quotes an owner request that matches none the owner sealed "
                             "(trefoil seal \"<the request>\" if these are the owner's words)")


def _closest(line: str, seals: Iterable[Seal]) -> tuple[Seal | None, float]:
    best, score = None, 0.0
    for item in seals:
        ratio = difflib.SequenceMatcher(None, normalize(item.text), line, autojunk=False).ratio()
        if ratio > score:
            best, score = item, ratio
    return best, score


def _difference(sealed: str, line: str) -> str:
    """The first place the brief's words leave the sealed ones, in a few words each side."""
    old, new = normalize(sealed).split(" "), line.split(" ")
    matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        was = " ".join(old[i1:i2][:8]) or "(nothing)"
        now = " ".join(new[j1:j2][:8]) or "(nothing)"
        at = f"after \"{' '.join(old[max(0, i1 - 3):i1])}\" " if i1 else "at the start "
        return f"{at}the sealed words say \"{was}\" where the brief says \"{now}\""
    return "only the spacing differs"


def _without_front_matter(text: str) -> str:
    if text.startswith("---"):
        parts = text.replace("\r\n", "\n").split("\n")
        end = next((i for i in range(1, len(parts)) if parts[i].strip() == "---"), None)
        if end is not None:
            return "\n".join(parts[end + 1:])
    return text.replace("\r\n", "\n")


# -- screening a result ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Screen:
    verdict: str  # met | partly | not met | missing | n/a (the brief carries no owner request)
    reason: str = ""
    source: str = ""  # REQUEST_CHECK.md (a reviewer) or the answer (the seat itself)

    @property
    def off_request(self) -> bool:
        return self.verdict in ("partly", "not met")


def screen(brief: str, card: Mapping[str, Any] | None, answer: str, review: str = "") -> Screen:
    """What a finished task says about the owner's request. ``review`` is the text of a
    fresh ``REQUEST_CHECK.md`` (another seat's verdict); it wins over the seat's own line in
    ``answer``. A brief with no owner request is ``n/a``; one with no verdict is ``missing``."""
    if check(brief, card, ()).status == "none" and quoted_request(brief) is None:
        return Screen("n/a")
    for text, source in ((review, REQUEST_CHECK_FILE), (answer, "the answer")):
        verdict = _verdict(text)
        if verdict is not None:
            return Screen(verdict[0], verdict[1], source)
    return Screen("missing", "the answer has no \"Request check: met | partly | not met\" line")


def _verdict(text: str) -> tuple[str, str] | None:
    found = None
    for match in _VERDICT.finditer(text or ""):
        found = (" ".join(match.group(1).lower().split()), match.group(2).strip())  # the last line wins
    return found


# -- order: the owner's words first, then each analyst's section ---------------------------------

ANALYSIS_HEADING = "## Analysis from {lane}"
_ANALYSIS = re.compile(r"^\s{0,3}#{2,3}[ \t]+analysis[ \t]+from[ \t]+([A-Za-z0-9_.-]+)[ \t]*#*[ \t]*$", re.IGNORECASE)
_AUTHORIZATION = re.compile(r"(?i)^[ \t>*_]*owner authorization[ \t*_]*[:：]")
_ANY_HEADING = re.compile(r"^\s{0,3}#{1,6}[ \t]+(.*?)[ \t]*#*[ \t]*$")


@dataclass(frozen=True)
class Order:
    status: str  # ok | none (no owner request) | late | no-analysis | empty-analysis
    reason: str = ""

    @property
    def problem(self) -> bool:
        return self.status in ("late", "no-analysis", "empty-analysis")


def analysis_sections(brief: str) -> dict[str, tuple[int, str]]:
    """``lane -> (line index in the body, text)`` for every ``## Analysis from <lane>`` section;
    a section runs to the next heading of the same or a higher level."""
    lines = _without_front_matter(brief or "").replace("\r\n", "\n").split("\n")
    found: dict[str, tuple[int, str]] = {}
    for index, line in enumerate(lines):
        match = _ANALYSIS.match(line)
        if match is None:
            continue
        level = len(line.lstrip()) - len(line.lstrip().lstrip("#"))
        body: list[str] = []
        for later in lines[index + 1:]:
            heading = _ANY_HEADING.match(later)
            if heading is not None and len(later.lstrip()) - len(later.lstrip().lstrip("#")) <= level:
                break
            body.append(later)
        found.setdefault(match.group(1).lower(), (index, "\n".join(body).strip()))
    return found


def order(brief: str, card: Mapping[str, Any] | None, analysts: Sequence[str] = ()) -> Order:
    """How a brief that carries the owner's words is laid out for the next lane.

    - ``none``: no owner request in the brief (nothing to order);
    - ``late``: something comes before the ``Owner's request, verbatim:`` line (only blank lines,
      HTML comments and the owner's own ``Owner authorization:`` line may);
    - ``no-analysis``: a lane in ``analysts`` has no ``## Analysis from <lane>`` section, or it
      does not come right after the owner's words (before any other section);
    - ``empty-analysis``: such a section has no text;
    - ``ok``: the owner's words come first and every analyst's section follows them."""
    del card  # the layout is read from the brief alone; kept for the same call shape as ``check``
    body = _without_front_matter(brief or "").replace("\r\n", "\n")
    if quoted_request(brief or "") is None:
        return Order("none")
    lines = body.split("\n")
    content = [i for i, line in enumerate(lines) if line.strip() and not line.lstrip().startswith("<!--")]
    first = content[0] if content else None
    if first is not None and _AUTHORIZATION.match(lines[first]) and len(content) > 1:
        first = content[1]  # the owner's own authorization line may stand above the request (G3)
    if first is None or not _LABEL.match(lines[first]):
        shown = lines[first].strip()[:60] if first is not None else ""
        return Order("late", f"the owner's words are not the first thing in the brief: it starts with \"{shown}\"; "
                             f"put the \"Owner's request, verbatim:\" line first")
    wanted = [lane.lower() for lane in dict.fromkeys(analysts) if lane]
    if not wanted:
        return Order("ok", "the owner's words come first")
    sections = analysis_sections(brief)
    # the first other section after the owner's words: every analyst's section must come before it
    other = next((i for i, line in enumerate(lines) if i > first and _ANY_HEADING.match(line)
                  and not _ANALYSIS.match(line)), len(lines))
    missing = [lane for lane in wanted if lane not in sections]
    late = [lane for lane in wanted if lane in sections and sections[lane][0] > other]
    if missing or late:
        parts = []
        if missing:
            parts.append(f"no {' or '.join(ANALYSIS_HEADING.format(lane=lane) for lane in missing)} section")
        if late:
            parts.append(f"{', '.join(ANALYSIS_HEADING.format(lane=lane) for lane in late)} comes after other sections")
        return Order("no-analysis", f"{'; '.join(parts)}: each analyst's judgment, analysis and breakdown goes right "
                                    f"after the owner's words ([governor] analysis_from)")
    empty = [lane for lane in wanted if not sections[lane][1]]
    if empty:
        return Order("empty-analysis", f"{', '.join(ANALYSIS_HEADING.format(lane=lane) for lane in empty)} has no text")
    return Order("ok", f"the owner's words come first, then the analysis from {', '.join(wanted)}")


# -- until sealed: a check that holds by default starts as a note after an upgrade (D74) ----------

UNTIL_SEALED = ("owner_words", "request_screen", "handoff_order")  # the [governor] keys that hold by default
ENTROPY_CHECK = "[entropy] check"  # the same rule for the entropy check (CREW.md section 5)
_SHOWN_ORDER = (*UNTIL_SEALED, ENTROPY_CHECK)


def sealed_request(brief: str, card: Mapping[str, Any] | None, seals: Sequence[Seal]) -> bool:
    """Whether the brief's owner request is one the owner sealed: its verbatim line is a sealed
    request or a changed copy of one (``drift``), or its front matter names a fingerprint that is
    in the seal store. A brief with no request, an unsealed one or an unknown fingerprint is not."""
    if not seals:
        return False
    found = check(brief, card, seals)
    return bool(found.seal) and found.seal in {item.id for item in seals}


def _shown(key: str) -> str:
    return key if key.startswith("[") else f"[governor] {key}"


def until_sealed(mode: str, unset: bool, brief: str, card: Mapping[str, Any] | None,
                 seals: Sequence[Seal], key: str = "") -> tuple[str, str]:
    """``(mode, why)``: the mode a check runs in for one brief. While the config does not set the
    check's key (``unset``), a hold applies only to a brief whose owner request the owner sealed
    (``sealed_request``); for every other brief it becomes ``"note"`` and ``why`` says so. So an
    upgrade never starts holding work that ran the day before, and before the first seal every
    such check notes. A key the config sets always wins (D74)."""
    if not unset or mode not in ("hold", "strict") or sealed_request(brief, card, seals):
        return mode, ""
    name = _shown(key) if key else "the check"
    if not seals:
        return "note", (f"not held: {name} is not set in trefoil.toml and the owner has sealed no request yet, so it "
                        f"notes until the first seal (`trefoil seal`); set it to \"hold\" to hold now (D74)")
    return "note", (f"not held: {name} is not set in trefoil.toml, so it holds only briefs whose owner request is "
                    f"sealed, and this one is not (`trefoil seal` the words, or set it to \"hold\") (D74)")


def until_sealed_note(unset: Iterable[str], sealed_any: bool) -> str:
    """The config note naming the checks that run under ``until_sealed``; ``""`` when none does."""
    keys = [key for key in _SHOWN_ORDER if key in set(unset)]
    if not keys:
        return ""
    names = ", ".join(_shown(key) for key in keys)
    if not sealed_any:
        return (f"note until first seal: {names} {'is' if len(keys) == 1 else 'are'} not set and the owner has "
                f"sealed no request yet, so {'it notes' if len(keys) == 1 else 'they note'} instead of holding until "
                f"the first `trefoil seal`; set a key to \"hold\" (or \"note\", \"off\") to choose now (D74)")
    return (f"hold for sealed requests only: {names} {'is' if len(keys) == 1 else 'are'} not set, so "
            f"{'it holds' if len(keys) == 1 else 'they hold'} only briefs whose owner request is sealed and "
            f"{'notes' if len(keys) == 1 else 'note'} the rest; set a key to \"hold\" to hold every brief (D74)")
