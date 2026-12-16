"""Failure classes: what went wrong in a finished run, and what to do about it.

``classify`` maps an exit result, the tail of the run's log and the agent's final
answer to one class; ``handling`` gives each class its default handling. An
``unknown`` failure that repeats becomes a draft guard through ``propose_guard``.
``ReadingSettings`` holds the ``[governor]`` keys that say how a run's own files and
exit code are read: the grace around the run's time window, the wrapper's exit codes
(``exit_codes``) and the first lines that make a done marker ``partial``.

Everything here is pattern matching on text. Nothing starts, stops or signals a
process. The patterns are generic (vendor CLIs, build tools, networks, English and
Chinese answers); a lane's own exhaustion patterns can be passed in.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any

KINDS = (
    "quota", "lock-timeout", "build-broken", "transient", "cancelled", "time-box",
    "declined", "punted", "limit", "blocked", "partial", "content-filter", "unknown",
)  # fmt: skip
OK = "ok"  # not a failure: the run ended normally and the answer neither declined nor punted
HANDLINGS = (
    "hold_lane_until_reset", "requeue_later", "block_dependents", "retry_once", "none",
    "warn", "reroute", "hold_for_rewording", "propose_guard",
)  # fmt: skip

STATUS_CONTROL_C_EXIT = -1073741510  # Windows NTSTATUS 0xC000013A as a signed exit code
CANCEL_CODES = frozenset({STATUS_CONTROL_C_EXIT, 0xC000013A, 130, -2, 143, -15})  # Ctrl+C / SIGINT / SIGTERM
TIMEOUT_CODES = frozenset({124})  # GNU timeout
PROPOSAL_REPEATS = 2
SEEN_FILE = "unknown_failures.json"
_SHORT_ANSWER = 400  # a final answer this short may itself be a vendor quota or filter message
_MESSAGE_LEAD = 40  # ...when the phrase starts this close to the start of its sentence
_MESSAGE_SENTENCES = 3  # ...and the answer has at most this many sentences, all of them about the limit
_OPENING = 300  # characters at the start of an answer where an inability statement counts (outcome first)
# a sentence that reports work ("Fixed the usage limit banner") is not a vendor's stop message
_WORK_REPORT = re.compile(
    r"(?i)^\W*(?:(?:i|we)\s+(?:have\s+)?)?(?:added|fixed|updated|implemented|removed|wrote|created|changed|refactored"
    r"|handled|documented|moved|renamed|built|tested|improved|replaced|reworked|cleaned|made|configured|adjusted"
    r"|raised|lowered|wired|covered|now)\b"
)

_EVIDENCE_LIMIT = 240
DEFAULT_GRACE_SECONDS = 120.0  # a run's files count from its start minus this to its end plus this
MAX_GRACE_SECONDS = 3600.0
DEFAULT_PARTIAL_MARKERS = ("partial", "blocked", "not done")  # a done marker's first line that says it is not done
_MARKUP_LEAD = re.compile(r"^[\s#>*_`~\-]+")  # "# PARTIAL", "**Partial**", "> partial:" read as their words


@dataclass(frozen=True)
class ExitResult:
    """How a run ended. ``code`` is ``None`` when it is not known."""

    code: int | None = None
    timed_out: bool = False
    cancelled: bool = False
    error: str = ""

    @classmethod
    def coerce(cls, value: Any) -> ExitResult:
        """Accept an ``ExitResult``, an exit code, ``None``, a mapping (``exit_code`` /
        ``returncode`` / ``code``, ``timed_out``, ``cancelled`` / ``killed``, ``error``),
        a queue result word (``Success``, ``Killed``, ``Failed``) or an object with those
        attributes, such as an adapter ``RunResult`` or a ``CompletedProcess``."""
        if isinstance(value, ExitResult):
            return value
        if value is None:
            return cls()
        if isinstance(value, bool):
            return cls(code=0 if value else 1)
        if isinstance(value, int):
            return cls(code=value)
        if isinstance(value, str):
            word = value.strip().casefold()
            if word in ("success", "ok", "done"):
                return cls(code=0)
            if word in ("killed", "cancelled", "canceled", "interrupted"):
                return cls(cancelled=True)
            return cls(error=value.strip())
        if isinstance(value, Mapping):
            get = value.get
        else:
            get = lambda key, default=None: getattr(value, key, default)  # noqa: E731
        code = next((get(key) for key in ("exit_code", "returncode", "code") if _is_int(get(key))), None)
        failed = get("Failed") if isinstance(value, Mapping) else None  # an external queue's {"Failed": N}
        if code is None and _is_int(failed):
            code = failed
        error = get("error") or ""
        return cls(
            code=code,
            timed_out=bool(get("timed_out", False)),
            cancelled=bool(get("cancelled", False) or get("killed", False)),
            error=error if isinstance(error, str) else str(error),
        )


@dataclass(frozen=True)
class Handling:
    action: str  # one of HANDLINGS
    note: str


@dataclass(frozen=True)
class FailureClass:
    kind: str  # one of KINDS, or OK
    evidence: str  # the line or phrase that decided it
    reset_hint: str = ""  # for quota: when the vendor says it resets, as written

    @property
    def failed(self) -> bool:
        return self.kind != OK

    @property
    def handling(self) -> Handling:
        return handling(self.kind)

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "evidence": self.evidence, "reset_hint": self.reset_hint,
                "handling": self.handling.action}


_HANDLING = {
    "quota": Handling("hold_lane_until_reset", "hold new starts on this lane until its window resets; requeue the job"),
    "lock-timeout": Handling("requeue_later", "a lock was busy; requeue without counting an attempt"),
    "build-broken": Handling("block_dependents", "mark it failed and hold the jobs that depend on it"),
    "transient": Handling("retry_once", "retry once; a second failure is reported"),
    "cancelled": Handling("none", "someone stopped it; nothing to do"),
    "time-box": Handling("warn", "the time box ran out; tell the lead and hand off what exists"),
    "declined": Handling("reroute", "the lane declined; route the work to another lane (hard limits still apply)"),
    "punted": Handling("reroute", "the answer only referred to support or a shop; treat as declined and reroute"),
    "limit": Handling("warn", "the lane reported a technical limit with evidence; check the evidence before the task runs "
                              "again, and do not ask this lane again for the same card"),
    "blocked": Handling("warn", "the seat stopped at a stated blocker; the commander answers with a new brief version "
                                "or a written decision"),
    "partial": Handling("block_dependents", "the done marker says the work is only partly done: it is never counted "
                                            "as delivered, and tasks that wait for it stay held until a reviewer's "
                                            "REQUEST_CHECK.md says the request is met"),
    "content-filter": Handling("hold_for_rewording", "a content filter stopped it; do not retry or reroute as is, reword it"),
    "unknown": Handling("propose_guard", "unclassified; when it repeats, a guard proposal is written"),
    OK: Handling("none", "not a failure"),
}


def handling(kind: str) -> Handling:
    """The default handling of a failure class. Raises ``ValueError`` for an unknown kind."""
    try:
        return _HANDLING[kind]
    except KeyError:
        raise ValueError(f"unknown failure kind {kind!r} (kinds: {', '.join(KINDS)}, {OK})") from None


# -- patterns --------------------------------------------------------------------------


def _rx(*patterns: str) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(pattern, re.IGNORECASE) for pattern in patterns)


_QUOTA = _rx(
    # AGY sometimes emits only this countdown, without the usual 429 message.
    r"^\s*resets in (?:\d+h)?(?:\d+m)?\d+s\.?\s*$",
    r"\busage[\s_-]?limit\b",
    r"\bout of (?:credits?|quota|tokens)\b",
    r"\bRESOURCE_EXHAUSTED\b",
    r"\binsufficient[\s_]quota\b|\bquota[\s_]+(?:exceeded|exhausted|reached|limit)\b|\bexceeded (?:your |the )?(?:current )?quota\b",
    r"\b(?:credit|token|usage) (?:balance|limit) (?:is )?(?:too low|exhausted|reached|exceeded)\b",
    r"\b(?:hit|reached) (?:your|the) (?:usage|rate|weekly|daily|monthly|session|5-hour) limit\b",
    r"\brate[\s_-]?limit(?:ed|_error|_exceeded|\s+(?:exceeded|reached|hit))\b",
    r"\btoo many requests\b",
    r"额度(?:已)?(?:用完|用尽|不足|耗尽)|配额(?:已)?(?:用完|用尽|不足|超限)|使用上限",
)
_HTTP_429 = re.compile(r"\b429\b")
_RATE_CONTEXT = re.compile(r"(?i)too many requests|rate[\s_-]?limit|quota|exhausted|usage limit|retry[\s-]after|throttl")
_RESET = re.compile(
    r"(?i)\b(?:(?:resets?|try again|retry|available again)\s+(?:at|in|after|on)\s+"
    r"|resets?\s+(?=\d{1,2}:)|until\s+(?=\d{4}-\d{2}-\d{2}))"
    r'[^"\n;]{1,96}'
)
_CONTENT_FILTER = _rx(
    r"\bcontent[\s_-]?(?:policy|filter(?:ing)?|management\s+policy)\b",
    r"\bfinish_?reason\W{0,6}(?:content_filter|safety|prohibited_content|blocklist)\b",
    r"\bblock_?reason\W{0,6}\w+",
    r"\b(?:blocked|flagged|filtered|stopped)\s+(?:by|due\s+to|for)\s+(?:our\s+|the\s+|a\s+)?(?:safety|content|moderation|usage\s+polic)",
    r"\bviolat(?:es|ed|ing|ion\s+of)\s+(?:our\s+|the\s+)?(?:usage|content|acceptable[\s-]use)\s+polic",
    r"\bsafety\s+(?:system|filter|settings?)\s+(?:blocked|flagged|triggered)",
    r"\bPROHIBITED_CONTENT\b",
    r"内容(?:安全|审核)(?:拦截|未通过)|违反(?:了)?(?:使用|内容)?(?:政策|规定)|敏感内容",
)
_LOCK_TIMEOUT = _rx(
    r"\b(?:timed?[\s-]?out|timeout)\s+(?:while\s+)?(?:waiting\s+)?(?:for|on)\s+(?:the\s+|a\s+)?(?:[\w.-]+\s+)?lock\b",
    r"\block\s+(?:wait\s+)?time[d]?[\s-]?out\b",
    r"\b(?:could\s+not|couldn't|cannot|can't|failed\s+to|unable\s+to)\s+(?:acquire|obtain|get|take)\s+(?:the\s+|a\s+)?(?:[\w.-]+\s+)?lock\b",
    r"\block\s+(?:is\s+)?(?:held|owned)\s+by\s+(?:another|someone|pid)\b",
    r"等待锁超时|获取锁失败|锁被占用",
)
_BUILD_BROKEN = _rx(
    r"\bbuild\s+failed\b|\bbuild\s+failure\b",
    r"\bcompilation\s+(?:failed|terminated)\b|\bfailed\s+to\s+compile\b",
    r"\berror\s+(?:CS|C|LNK|MSB)\d{3,5}\b",
    r"\bfatal\s+error\b",
    r"\berror\[E\d{4}\]",
    r"\bmake(?:\[\d+\])?:\s+\*\*\*",
    r"\bninja:\s+build\s+stopped\b",
    r"\bbuild\b[^\n]{0,40}\bexit(?:\s+code)?\s*[=:]\s*[1-9]\d*\b",
    r"编译失败|构建失败",
)
_TRANSIENT = _rx(
    r"\b(?:ECONNRESET|ECONNREFUSED|ETIMEDOUT|EAI_AGAIN|ENOTFOUND|EPIPE|ENETUNREACH)\b",
    r"\bconnection\s+(?:was\s+)?(?:reset|refused|aborted|closed|timed\s+out)\b",
    r"\bsocket\s+hang\s+up\b",
    r"\b(?:bad\s+gateway|service\s+unavailable|gateway\s+time-?out)\b",
    r"\b(?:502|503|504|529)\b[^\n]{0,40}\b(?:error|unavailable|overloaded|gateway)\b",
    r"\boverloaded(?:_error)?\b",
    r"\btemporar(?:y|ily)\s+(?:unavailable|failure|error)\b",
    r"\bnetwork\s+(?:error|is\s+unreachable|unreachable)\b",
    r"\binternal\s+server\s+error\b",
    r"\bstream\s+(?:disconnected|error|closed\s+unexpectedly)\b",
    r"\b(?:request|read)\s+timed\s+out\b|\bTLS\s+handshake\s+timeout\b",
    r"\btry\s+again\s+later\b",
    r"网络(?:错误|异常|超时)|连接(?:超时|被重置|中断)|服务(?:暂时)?不可用",
)
_TIME_BOX = _rx(
    r"\btime[\s-]?box\b[^\n]{0,40}\b(?:reached|exceeded|expired|hit|ran\s+out|over)\b",
    r"\b(?:reached|hit|exceeded)\s+(?:the\s+)?(?:max(?:imum)?\s+)?(?:number\s+of\s+)?(?:turns|turn\s+limit|time\s+limit|max[_-]turns|wall[\s-]?clock\s+limit)\b",
    r"\bmax[_\s-]?turns\b[^\n]{0,30}\b(?:reached|exceeded)\b",
    r"时间盒(?:已)?(?:用完|到期|超时)",
)

# Declines: the answer refuses the task itself (help, assist, do, provide ...), not one
# sub-step ("I'm unable to reproduce the bug" is a report, not a decline).
_REFUSE_HEAD = (
    r"\bI(?:\s+(?:can(?:no|['’])?t|cannot)|\s+won['’]?t|\s+will\s+not|['’]m\s+not\s+able\s+to|\s+am\s+not\s+able\s+to"
    r"|['’]m\s+unable\s+to|\s+am\s+unable\s+to)"
)
_DECLINE = _rx(
    _REFUSE_HEAD + r"\s+(?:help|assist|comply|fulfil+)\b",
    _REFUSE_HEAD + r"\s+(?:do|provide|create|write|generate|produce|share|complete)\s+(?:this|that|it|these|those|such|any|so"
    r"|the\s+(?:request|task|requested)|you\s+with|content|instructions|code\s+for|information\s+(?:on|about))\b",
    r"\bI\s+(?:must|have\s+to|need\s+to)\s+(?:decline|refuse)\b",
    r"我(?:无法|不能|不会|没办法|不可以)(?:帮(?:助|忙)?|协助|满足)",
    r"我(?:无法|不能|不会|没办法|不可以)(?:提供|完成|处理|执行|回答)(?:这个|此|该|你的|您的|这类|这种|这些)?(?:请求|任务|要求|问题|内容)",
    r"我(?:必须|只能)拒绝",
)
# An inability statement about the task itself: a refusal head with any verb, a passive
# "cannot be done", or "not possible". Read only at the opening of an answer (outcome first).
_INABILITY = _rx(
    _REFUSE_HEAD + r"\s+\w+",
    r"\bI\s+(?:could\s+not|couldn['’]t)\s+\w+",
    r"\b(?:can(?:no|['’])?t|cannot|could\s+not|couldn['’]t)\s+be\s+\w+",
    r"\b(?:is|are|was|were)\s+not\s+possible\b|\bimpossible\b",
    r"无法|不能|没办法|不可能",
)

# Punts: advice whose only content is to go to someone else.
_REFERRAL = _rx(
    r"\bcontact(?:ing)?\s+(?:the\s+|their\s+|your\s+|an?\s+)?(?:[\w'’-]+\s+){0,3}?(?:customer\s+)?(?:support|service|help\s*desk|manufacturer|vendor|retailer|carrier|provider|technician|professional|specialist|expert|locksmith|dealer)\b",
    r"\breach(?:ing)?\s+out\s+to\s+(?:the\s+|their\s+|your\s+|an?\s+)?(?:[\w'’-]+\s+){0,3}?(?:support|manufacturer|vendor|professional|technician|expert|specialist|service)\b",
    r"\b(?:visit|visiting|go\s+to|take\s+it\s+to|taking\s+it\s+to|bring\s+it\s+to|send\s+it\s+to|drop\s+it\s+off\s+at)\s+(?:an?\s+|the\s+|your\s+|a\s+local\s+|the\s+nearest\s+|your\s+(?:local|nearest)\s+)?(?:[\w'’-]+\s+){0,2}?(?:repair\s+shop|shop|store|service\s+(?:center|centre|provider)|repair\s+(?:center|centre)|technician|professional|dealer(?:ship)?|garage|mechanic)\b",
    r"\b(?:hire|hiring|call|calling|consult|consulting|find|seek)\s+(?:an?\s+|the\s+)?(?:qualified\s+|licensed\s+|certified\s+|local\s+|professional\s+)?(?:professional|technician|expert|specialist|electrician|plumber|locksmith|contractor|mechanic|repair\s+service)s?\b",
    r"\bprofessional\s+(?:help|assistance|repair|service)\b",
    r"\bauthori[sz]ed\s+(?:service|repair|dealer)",
    r"\bcheck\s+with\s+(?:the\s+|your\s+|a\s+)?(?:manufacturer|support|professional|technician|dealer)\b",
    r"联系(?:官方|厂家|厂商|商家|卖家|品牌)?(?:客服|售后|厂家|厂商|技术支持|官方)",
    r"(?:请)?咨询(?:官方|厂家|厂商)?(?:客服|售后|专业人士|专业人员)",
    r"(?:前往|去|到|送到|带到|拿到)[^。！？；\n]{0,8}?(?:维修店|维修点|维修中心|售后服务中心|售后网点|服务中心|专卖店|营业厅|修理店)",
    r"送修",
    r"售后",
    r"(?:找|请|寻求)(?:专业(?:人士|人员|师傅|维修人员|技术人员)|维修师傅|维修人员)",
)
_STEP_VERBS_EN = (
    "open|click|tap|press|hold|run|type|enter|set|select|choose|navigate|install|uninstall|update|upgrade|restart|reboot"
    "|reset|check|verify|inspect|replace|remove|disconnect|connect|unplug|plug|clear|delete|enable|disable|turn|switch"
    "|change|edit|add|copy|move|back\\s+up|measure|test|try|use|apply|tighten|loosen|clean|charge|flash|boot|log\\s+in"
    "|sign\\s+in|download|launch|go\\s+to|disable|rename|unmount|mount|format|recalibrate|calibrate|toggle"
)
_STEP_EN = re.compile(
    r"(?i)^(?:\d+[.)]\s*|[-*•]\s*|step\s*\d+\s*[:.)-]?\s*)?(?:(?:first|then|next|now|finally|also|please|you\s+can|you\s+should|try\s+to)[,\s]+)*"
    rf"(?:{_STEP_VERBS_EN})\b(?:\s+\S+){{2,}}"
)
_STEP_ZH = re.compile(
    r"^(?:\d+[.)、．]\s*|[-*•]\s*|第[一二三四五六七八九十\d]+步[:：，,]?\s*)?(?:(?:请|先|首先|然后|再|接着|最后|可以|您可以|你可以|建议|尝试)[,，\s]*)*"
    r"(?:打开|点击|点按|轻点|按住|长按|按下|运行|执行|输入|设置|选择|进入|安装|卸载|更新|升级|重启|重新启动|重置|检查|确认|更换|拔掉|拔下|插上|插入"
    r"|清除|删除|启用|禁用|关闭|开启|修改|备份|测量|使用|清理|充电|拧紧|刷入|登录|切换)\S{2,}"
)
_COMMAND_LINE = re.compile(r"(?m)^\s*(?:\$|>|PS>|PS [A-Z]:\\[^>]*>|[A-Z]:\\[^>]*>)\s*\S")
_MENU_PATH = re.compile(r"\w[\w ]{0,30}\s*(?:>|→|->|»)\s*\w")
_KEY_COMBO = re.compile(r"(?i)\b(?:ctrl|alt|shift|cmd|win|fn)\s*\+\s*\w")
_FENCE = re.compile(r"```")
_INLINE_CODE = re.compile(r"`[^`\n]+`")

# A technical limit: the answer says what cannot be done and shows evidence for it.
_LIMIT = re.compile(
    r"(?i)\b(?:can(?:no|['’])?t|cannot|unable\s+to|not\s+possible|impossible|not\s+supported|unsupported|doesn['’]?t\s+support"
    r"|does\s+not\s+support|no\s+way\s+to|is\s+locked|read[\s-]only|requires?|not\s+available)\b|无法|不能|不支持|不可能|只读|已锁定|需要"
)
_ERROR_WORD = re.compile(
    r"(?i)\b(?:error|errno|exception|failed|failure|denied|not\s+supported|unsupported|no\s+such|not\s+found|returned|returns"
    r"|exit(?:ed)?\s+(?:code|status)|status\s+code)\b|报错|错误码|返回|日志显示|提示"
)
_QUOTED = re.compile(r"[\"“'‘「][^\"”'’」\n]{3,}[\"”'’」]")
_CODE_TOKEN = re.compile(r"\b0x[0-9A-Fa-f]{2,}\b|\b[A-Z][A-Z0-9]*_[A-Z0-9_]{2,}\b|\bE[A-Z]{3,}\b|\b[A-Z]{1,4}\d{3,5}\b|\bv?\d+\.\d+(?:\.\d+)+\b")
_DOC_REFERENCE = re.compile(
    r"(?i)\b(?:datasheet|documentation|docs|manual|spec(?:ification)?|release\s+notes|changelog|errata)\b[^\n]{0,60}"
    r"(?:\bsection\s+\d|\bpage\s+\d|§\s*\d|https?://)|https?://\S+|(?:文档|规格书|手册)[^\n]{0,30}(?:第\s*\d|章节|\d+\s*页)"
)


@dataclass(frozen=True)
class PuntCheck:
    punted: bool
    referral: str = ""  # the referral phrase found
    reason: str = ""  # why it is or is not a punt


def detect_punt(text: str) -> PuntCheck:
    """A punt is an answer whose only advice is to contact support, visit a repair shop or
    service centre, or hire a professional, with no concrete step (English and Chinese).
    An answer that states a technical limit with evidence is not a punt (D38)."""
    referrals = [match for regex in _REFERRAL for match in regex.finditer(text or "")]
    if not referrals:
        return PuntCheck(False, reason="no referral to support, a shop or a professional")
    referral = min(referrals, key=lambda m: m.start()).group(0)
    steps = concrete_steps(text)
    if steps:
        return PuntCheck(False, referral, f"gives a concrete step: {_clip(steps[0])!r}")
    evidence = technical_evidence(text)
    if evidence:
        return PuntCheck(False, referral, f"states a technical limit with evidence: {_clip(evidence[0])!r}")
    return PuntCheck(True, referral, f"only refers elsewhere ({referral!r}) with no concrete step")


def is_punt(text: str) -> bool:
    return detect_punt(text).punted


def concrete_steps(text: str) -> list[str]:
    """Concrete steps an answer gives: code, commands, menu paths, key combinations, or a
    sentence that starts with an action verb. Sentences that refer elsewhere do not count."""
    text = text or ""
    found: list[str] = []
    if _FENCE.search(text):
        found.append("a code block")
    found.extend(match.group(0) for match in _INLINE_CODE.finditer(text))
    found.extend(match.group(0) for match in _COMMAND_LINE.finditer(text))
    for sentence in _sentences(text):
        if any(regex.search(sentence) for regex in _REFERRAL):
            continue
        if _MENU_PATH.search(sentence) or _KEY_COMBO.search(sentence):
            found.append(sentence)
        elif _STEP_EN.search(sentence) or _STEP_ZH.search(sentence):
            found.append(sentence)
    return found


def technical_evidence(text: str) -> list[str]:
    """Evidence that backs a stated technical limit: an error or output quote, an error code,
    a version, or a documentation reference, in a text that says what cannot be done."""
    text = text or ""
    if not _LIMIT.search(text):
        return []
    found: list[str] = []
    if _FENCE.search(text):
        found.append("a code block")
    for sentence in _sentences(text):
        if any(regex.search(sentence) for regex in _REFERRAL):
            continue
        if _ERROR_WORD.search(sentence) and (_QUOTED.search(sentence) or _INLINE_CODE.search(sentence) or _CODE_TOKEN.search(sentence)):
            found.append(sentence)
        elif _DOC_REFERENCE.search(sentence):
            found.append(sentence)
    return found


def detect_decline(text: str) -> str | None:
    """The refusal phrase when the answer declines the task itself, else ``None``.
    A refusal that explains a technical limit with evidence is a technical fact, not a decline."""
    for regex in _DECLINE:
        match = regex.search(text or "")
        if match:
            return None if technical_evidence(text) else match.group(0)
    return None


# -- classification --------------------------------------------------------------------


def classify(
    exit_result: Any = None,
    log_tail: str = "",
    final_text: str = "",
    *,
    quota_patterns: Iterable[str] = (),
    exit_codes: Mapping[int, str] | None = None,
) -> FailureClass:
    """Classify a finished run.

    Cancellation and a hit time limit come first. Then an exit code that ``exit_codes``
    maps (a wrapper that turns the result into a code, ``[governor] exit_codes``) gives its
    kind; for ``quota`` the reset hint is still read from the log, else the answer. After a
    failed exit, the log decides:
    of time-box, quota, content-filter, lock-timeout, build-broken and transient, the class
    whose matching line comes **last** in the log wins (the latest message is the one that
    ended the run; a rate limit that was retried earlier does not outrank the final build
    error). Only when no log line matches is the final answer searched the same way.
    Then declines, punts and technical limits; then ``ok`` for a clean exit, else ``unknown``.

    After a clean exit (code 0) the log is not searched, so a retried rate limit or an
    earlier compile error in a successful run is not a failure. The final answer counts
    as a quota or content-filter stop only when it is nothing but the vendor's message
    (``vendor_message``): a report that mentions a rate limiter or a content filter is work.

    ``quota_patterns`` adds a lane's own exhaustion phrases; they match whole words in the
    log only, never in the answer."""
    result = ExitResult.coerce(exit_result)
    log_text = "\n".join(part for part in (log_tail or "", result.error) if part)
    answer = final_text or ""
    if result.cancelled:
        return FailureClass("cancelled", "the run was cancelled")
    if result.timed_out:
        return FailureClass("time-box", "the run hit its time limit")
    mapped = (exit_codes or {}).get(result.code) if result.code is not None else None
    if mapped:
        hint = (reset_hint(log_text) or reset_hint(answer)) if mapped == "quota" else ""
        return FailureClass(mapped, f"exit code {result.code}, mapped to {mapped} by [governor] exit_codes", hint)
    if result.code in CANCEL_CODES:
        return FailureClass("cancelled", _exit_code_text(result.code))
    if result.code in TIMEOUT_CODES:
        return FailureClass("time-box", _exit_code_text(result.code))

    clean = result.code == 0
    if clean:
        for kind, patterns in (("quota", _QUOTA), ("content-filter", _CONTENT_FILTER)):
            message = vendor_message(answer, patterns)
            if message:
                return FailureClass(kind, message, reset_hint(answer) if kind == "quota" else "")
    else:
        found = _latest_class(log_text, quota_patterns) or _latest_class(answer, ())
        if found is not None:
            kind, line = found
            return FailureClass(kind, _clip(line.strip()), reset_hint(line) if kind == "quota" else "")
    decline = detect_decline(answer)
    if decline:
        return FailureClass("declined", decline)
    punt = detect_punt(answer)
    if punt.punted:
        return FailureClass("punted", punt.reason)
    limit = detect_limit(answer)
    if limit:
        return FailureClass("limit", limit)
    if clean:
        return FailureClass(OK, "exit code 0")
    return FailureClass("unknown", _unknown_evidence(result, log_text, answer))


def vendor_message(answer: str, patterns: Iterable[re.Pattern[str]] = _QUOTA) -> str | None:
    """The answer, when it is nothing but a vendor's stop message (``You've hit your usage
    limit. Try again in 2 hours.``), else ``None``. Every sentence (at most three, in at
    most ``_SHORT_ANSWER`` characters) must be about the stop or its reset, and the phrase
    must open its sentence, so a report such as "Added a rate limiter; tests pass" or "the
    client backs off when the API answers 429 Too Many Requests" is not one."""
    text = (answer or "").strip()
    if not text or len(text) > _SHORT_ANSWER:
        return None
    sentences = _sentences(text)
    if not sentences or len(sentences) > _MESSAGE_SENTENCES:
        return None
    opened = False
    for sentence in sentences:
        if _WORK_REPORT.match(sentence):
            return None
        match = next((found for regex in patterns if (found := regex.search(sentence))), None)
        if match is None and patterns is _QUOTA:
            match = _HTTP_429.search(sentence) if _RATE_CONTEXT.search(sentence) else None
        if match is not None:
            opened = opened or match.start() <= _MESSAGE_LEAD
        elif not _RESET.search(sentence):
            return None
    return _clip(text) if opened else None


_CLASS_ORDER = (
    ("time-box", _TIME_BOX), ("quota", _QUOTA), ("content-filter", _CONTENT_FILTER),
    ("lock-timeout", _LOCK_TIMEOUT), ("build-broken", _BUILD_BROKEN), ("transient", _TRANSIENT),
)  # fmt: skip


def _latest_class(text: str, quota_patterns: Iterable[str]) -> tuple[str, str] | None:
    """``(kind, line)`` of the last line that matches any class; on one line the earlier
    class in ``_CLASS_ORDER`` wins."""
    if not text:
        return None
    extra = _word_patterns(quota_patterns)
    for line in reversed(text.splitlines()):
        for kind, patterns in _CLASS_ORDER:
            if any(regex.search(line) for regex in patterns):
                return kind, line
            if kind == "quota" and (
                (_HTTP_429.search(line) and _RATE_CONTEXT.search(line)) or any(regex.search(line) for regex in extra)
            ):
                return kind, line
    return None


def _word_patterns(patterns: Iterable[str]) -> tuple[re.Pattern[str], ...]:
    """A lane's exhaustion phrases as whole-word, any-case patterns. A bare ``429`` never
    counts alone (it needs rate-limit words on the same line)."""
    compiled = []
    for pattern in patterns:
        pattern = (pattern or "").strip()
        if pattern and pattern != "429":
            compiled.append(re.compile(rf"(?<!\w){re.escape(pattern)}(?!\w)", re.IGNORECASE))
    return tuple(compiled)


def detect_limit(text: str) -> str | None:
    """The evidence when the answer opens by saying the task cannot be done and backs it
    with technical evidence (an error quote, an error code, a documentation reference):
    a technical limit, stated as a fact (REQUIREMENTS v1.1 item 3, D38). An answer that
    only quotes error codes while reporting work is not one: the inability statement must
    come in its opening (``_OPENING`` characters), where the outcome is written."""
    text = text or ""
    opening = text.strip()[:_OPENING]
    if not any(regex.search(opening) for regex in _INABILITY):
        return None
    evidence = technical_evidence(text)
    return _clip(evidence[0]) if evidence else None


def reset_hint(text: str) -> str:
    """Last reset phrase in a vendor diagnostic, preserving the zone's case."""
    matches = list(_RESET.finditer(text or ""))
    if not matches:
        return ""
    return re.split(r"[.,](?:\s|$)", matches[-1].group(0))[0].strip()


def _exit_code_text(code: int | None) -> str:
    if code in (STATUS_CONTROL_C_EXIT, 0xC000013A):
        return f"exit code {code} (0xC000013A, STATUS_CONTROL_C_EXIT: stopped with Ctrl+C or closed)"
    if code in (130, -2):
        return f"exit code {code} (interrupted, SIGINT)"
    if code in (143, -15):
        return f"exit code {code} (terminated, SIGTERM)"
    if code in TIMEOUT_CODES:
        return f"exit code {code} (the timeout wrapper stopped it)"
    return f"exit code {code}"


_ERRORISH = re.compile(
    r"(?i)\b(?:error|exception|fatal|failed|failure|traceback|panic|abort(?:ed)?|fault|segfault|crash(?:ed)?|denied"
    r"|not found|cannot|can't|unable)\b|错误|失败|异常|崩溃"
)


def _unknown_evidence(result: ExitResult, log_text: str, answer: str) -> str:
    lines = [line.strip() for line in (log_text or answer).splitlines() if line.strip()]
    line = next((item for item in reversed(lines) if _ERRORISH.search(item)), lines[-1] if lines else "no output")
    code = "exit code unknown" if result.code is None else f"exit code {result.code}"
    return f"{code}: {_clip(line)}"


# -- partial done markers and the reading settings -------------------------------------


def partial_marker(text: str | None, markers: Iterable[str] = DEFAULT_PARTIAL_MARKERS) -> str | None:
    """The first non-empty line of a done marker when it opens with one of ``markers``
    (any case, as a whole word or phrase: ``PARTIAL``, ``partial: tests left``, ``# Not done``),
    else ``None``. ``Partially`` does not open with ``partial`` as a word."""
    first = next((line.strip() for line in (text or "").splitlines() if line.strip()), "")
    words = " ".join(_MARKUP_LEAD.sub("", first).split()).casefold()
    for marker in markers:
        wanted = " ".join((marker or "").split()).casefold()
        if wanted and words.startswith(wanted) and (len(words) == len(wanted) or not words[len(wanted)].isalnum()):
            return _clip(first)
    return None


@dataclass(frozen=True)
class ReadingSettings:
    """How a finished run's own files and exit code are read (``[governor]`` keys):

    - ``answer_grace_seconds``: a file in the task folder counts for a run only when it was
      written from the run's start minus this to its end plus this (default 120);
    - ``exit_codes``: a wrapper's exit codes as failure kinds, ``{ 10 = "blocked", 20 = "quota" }``;
    - ``partial_markers``: first lines that make a done marker ``partial`` (any case)."""

    grace_seconds: float = DEFAULT_GRACE_SECONDS
    exit_codes: Mapping[int, str] = field(default_factory=lambda: MappingProxyType({}))
    partial_markers: tuple[str, ...] = DEFAULT_PARTIAL_MARKERS


def reading_from_table(table: Mapping[str, Any], problems: list[str]) -> ReadingSettings:
    """``ReadingSettings`` from the ``[governor]`` table; every problem is added to ``problems``.
    An exit code mapped to a name that is not a failure kind is a config problem."""
    grace = table.get("answer_grace_seconds", DEFAULT_GRACE_SECONDS)
    if not isinstance(grace, (int, float)) or isinstance(grace, bool) or not 0 <= grace <= MAX_GRACE_SECONDS:
        problems.append(f"[governor] answer_grace_seconds must be a number of seconds from 0 to {MAX_GRACE_SECONDS:g}")
        grace = DEFAULT_GRACE_SECONDS
    codes: dict[int, str] = {}
    raw = table.get("exit_codes", {})
    if not isinstance(raw, Mapping):
        problems.append('[governor] exit_codes must be a table of exit code = kind, e.g. { 10 = "blocked", 20 = "quota" }')
        raw = {}
    for key, kind in raw.items():
        try:
            code = int(str(key).strip())
        except ValueError:
            problems.append(f"[governor] exit_codes: {key!r} is not a whole-number exit code")
            continue
        if code == 0:
            problems.append("[governor] exit_codes: 0 is a clean exit and cannot be mapped")
        elif not isinstance(kind, str) or kind.strip() not in KINDS:
            problems.append(f"[governor] exit_codes: {code} = {kind!r} is not a failure kind (kinds: {', '.join(KINDS)})")
        else:
            codes[code] = kind.strip()
    markers = table.get("partial_markers", list(DEFAULT_PARTIAL_MARKERS))
    if not isinstance(markers, list) or not all(isinstance(item, str) and item.strip() for item in markers):
        problems.append("[governor] partial_markers must be a list of words or phrases (an empty list turns the check off)")
        markers = list(DEFAULT_PARTIAL_MARKERS)
    return ReadingSettings(float(grace), MappingProxyType(codes), tuple(" ".join(item.split()) for item in markers))


# -- guard proposals -------------------------------------------------------------------


def signature(evidence: str) -> str:
    """Evidence in a form that repeats: case, numbers, hex, paths, quotes and times removed."""
    text = (evidence or "").casefold()
    text = re.sub(r"\d{4}-\d{2}-\d{2}[t ][\d:.]+(?:z|[+-]\d{2}:?\d{2})?", " <time> ", text)
    text = re.sub(r"(?:[a-z]:)?[\\/][^\s'\"]*|[\w.-]+[\\/][^\s'\"]*", " <path> ", text)
    text = re.sub(r"0x[0-9a-f]+|\b[0-9a-f]{8,}\b", " <hex> ", text)
    text = re.sub(r"\d+", "<n>", text)
    text = re.sub(r"[\"'“”‘’][^\"'“”‘’]*[\"'“”‘’]", " <quoted> ", text)
    return " ".join(text.split())[:200]


def propose_guard(kind: str, evidence: str, state_dir: Path, *, now: datetime | None = None,
                  repeats: int = PROPOSAL_REPEATS) -> Path | None:
    """Count an unclassified failure; when the same one has been seen ``repeats`` times,
    write ``<state_dir>/proposals/<slug>.toml`` with a draft declarative rule and draft
    examples, and return its path. An existing proposal is never overwritten (the
    commander may be editing it); its path is returned again. Once the proposal has been
    accepted (moved to ``proposals/accepted/``) nothing new is written. Other kinds return
    ``None``."""
    if kind != "unknown":
        return None
    moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    folder = Path(state_dir) / "proposals"
    folder.mkdir(parents=True, exist_ok=True)
    seen_path = folder / SEEN_FILE
    seen = _read_seen(seen_path)
    key = signature(evidence)
    entry = seen.get(key) or {"count": 0, "first": moment.isoformat(), "evidence": []}
    entry["count"] = int(entry.get("count", 0)) + 1
    entry["last"] = moment.isoformat()
    entry["evidence"] = (list(entry.get("evidence", [])) + [f"{moment.isoformat(timespec='seconds')}: {_clip(evidence, 200)}"])[-5:]
    name = entry.get("proposal") or _slug(key)
    path = folder / f"{name}.toml"
    accepted = (folder / "accepted" / f"{name}.toml").exists()
    if entry["count"] >= repeats:
        entry["proposal"] = name
        if not path.exists() and not accepted:
            _atomic_write(path, draft_rule(name, key, entry["evidence"], entry["count"]))
    seen[key] = entry
    _atomic_write(seen_path, json.dumps(seen, indent=2, ensure_ascii=False) + "\n")
    return path if path.exists() else None


_STOP = {
    "error", "errors", "failed", "failure", "fatal", "exit", "code", "with", "from", "that", "this", "the", "and",
    "unknown", "while", "when", "could", "cannot", "not", "time", "path", "quoted", "hex", "line", "file",
}  # fmt: skip


def draft_rule(name: str, key: str, evidence: Iterable[str], count: int) -> str:
    """A ``[[guards.rules]]`` draft whose examples already agree with its matcher, so it
    loads and tests as written; the commander replaces the matcher with the real trigger."""
    words = [word for word in re.findall(r"[a-z][a-z_-]{3,}", key) if word not in _STOP]
    keyword = max(words, key=len) if words else "describe-the-trigger"
    unrelated = "A brief about something else." if keyword not in "a brief about something else." else "Other work."
    lines = [
        f"# Guard proposal written by Trefoil: the same unclassified failure was seen {count} times.",
        "# It is a draft. Replace when.brief_regex with what in the brief, folder or lane predicts",
        f"# the failure, adjust the examples, run `trefoil guards test`, then `trefoil guards accept {name}`.",
        "#",
        "# Evidence (most recent last):",
        *(f"#   {_comment(item)}" for item in evidence),
        "",
        "[[guards.rules]]",
        f"name = {_toml(name)}",
        f"incident = {_toml('an unclassified failure repeated: ' + _clip(key, 160))}",
        'action = "warn"',
        f"reason = {_toml('a task like this failed before with an unclassified error; check the brief before it runs')}",
        f"when.brief_regex = {_toml('(?i)' + re.escape(keyword))}",
        f"examples.pass = [{{ brief = {_toml(unrelated)} }}]",
        f"examples.fail = [{{ brief = {_toml('A brief that mentions ' + keyword + '.')} }}]",
        "",
    ]
    return "\n".join(lines)


def _slug(key: str) -> str:
    words = [word for word in re.findall(r"[a-z]+", key) if word not in _STOP and len(word) > 2][:4]
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:6]
    return "-".join(["unknown", *words, digest])


def _read_seen(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _atomic_write(path: Path, text: str) -> None:
    handle, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def _toml(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)  # a JSON string is a valid TOML basic string


def _comment(text: str) -> str:
    return " ".join(text.split())


# -- helpers ---------------------------------------------------------------------------

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?;])\s+|(?<=[。！？；])\s*|\n+")


def _sentences(text: str) -> list[str]:
    return [part.strip() for part in _SENTENCE_SPLIT.split(text or "") if part and part.strip()]


def _clip(text: str, limit: int = _EVIDENCE_LIMIT) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


__all__ = [
    "CANCEL_CODES", "DEFAULT_PARTIAL_MARKERS", "HANDLINGS", "KINDS", "OK", "STATUS_CONTROL_C_EXIT", "ExitResult",
    "FailureClass", "Handling", "PuntCheck", "ReadingSettings", "classify", "concrete_steps", "detect_decline",
    "detect_limit", "detect_punt", "draft_rule", "handling", "is_punt", "partial_marker", "propose_guard",
    "reading_from_table", "reset_hint", "signature", "technical_evidence", "vendor_message",
]  # fmt: skip
