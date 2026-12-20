"""What kind of failure ended a turn, and what people are told about it (SI-38 BR-6, BR-7).

- network:         the API could not be reached or answered with a server error, or the run stalled (no event for
                   the stage's stall threshold): retried, also after the AI has worked (the session is resumed)
- runtime_start:   the turn failed before doing anything (no token, no event, no tool call; SI-17): retried
- command_timeout: the turn failed right after the office stopped a command that ran past its limit
- auth:            the AI's own CLI is not signed in on this machine (or its sign-in expired): never retried, a person
                   signs in
- ai:              anything else (the AI's own error, an error after it worked): a person looks at it
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from enum import StrEnum


class FailureKind(StrEnum):
    NETWORK = "network"
    RUNTIME_START = "runtime_start"
    COMMAND_TIMEOUT = "command_timeout"
    AUTH = "auth"
    AI = "ai"


RETRIED = {FailureKind.NETWORK, FailureKind.RUNTIME_START}

# The API each runtime calls; settings.network_probe_urls replaces one runtime's address without losing the others.
DEFAULT_API_URLS = {"Claude": "https://api.anthropic.com", "Kiro": "https://q.us-east-1.amazonaws.com"}

# TLS failures by their own words (Node/OpenSSL), never the bare word "certificate": a test or tool error naming a
# certificate file is the AI's work, not the network.
TLS = (
    r"self[- ]signed certificate|unable to (?:get|verify) (?:the )?(?:first |local issuer )?certificate"
    r"|certificate (?:has expired|is not yet valid|verify failed)"
    r"|(?-i:\b(?:CERT_HAS_EXPIRED|DEPTH_ZERO_SELF_SIGNED_CERT|SELF_SIGNED_CERT_IN_CHAIN|UNABLE_TO_VERIFY_LEAF_SIGNATURE)\b)"
)
NETWORK = re.compile(
    rf"unable to connect|{TLS}|connection (?:error|refused|reset)|(?-i:\b(?:ECONNRESET|ECONNREFUSED|ETIMEDOUT|ENOTFOUND|EAI_AGAIN)\b)"
    r"|fetch failed|socket hang up|network error|overloaded|api error:? 5\d\d|status(?: code)?:? 5\d\d|\b529\b"
    r"|internal server error|service unavailable|bad gateway|gateway timeout",
    re.IGNORECASE,
)
# The CLI says it has no (valid) sign-in, in its own words. Claude: "Not logged in · Please run /login"; Kiro: "you are
# not signed in", ModelRegistryUnauthenticatedError, TokenExpiredError.
AUTH = re.compile(
    r"not (?:logged|signed) in\b|please (?:run /login|sign in|log in)|(?-i:\b(?:TokenExpiredError|\w*UnauthenticatedError)\b)"
    r"|invalid api key|authentication_error|oauth token (?:has )?expired",
    re.IGNORECASE,
)
SIGN_IN = {"kiro": "kiro-cli login", "claude": "claude rồi gõ /login"}
# Windows refused the CLI's command line (too long): the SDK reports it as "Claude Code not found".
COMMAND_LINE_TOO_LONG = re.compile(r"WinError 206|filename or extension is too long", re.IGNORECASE)
# A rate limit or quota, in Claude's words ("rate_limit", "API Error: 429") and Kiro's ("ThrottlingException", "Too many
# requests", "rate limit exceeded", "usage limit"). One pattern for both runtimes; a rate limit is never retried at once.
RATE_LIMIT = re.compile(
    r"\brate[ -]limit(?:ed|s)?\b(?!\.\w)|\brate_limit_error\b|\bthrottling (?:limit|error)\b|\bThrottling(?:Exception|Error)\b"
    r"|\bbeing throttled\b|\bthrottled by\b|\b(?:usage|quota) limit\b|\bquota\b[^.\n]{0,40}\b(?:exceeded|exhausted|reached|over|used up)\b"
    r"|too many requests|(?:status(?: code)?|http|api error):? ?429\b",
    re.IGNORECASE,
)
# A wait the error text names: "retry after 30 seconds", "try again in 5 minutes", "resets in 2h", "Retry-After: 120".
# A number without a unit is seconds.
WAIT = re.compile(
    r"\b(?:retry[ -]after|try again in|retry in|resets? in|wait)\s*:?\s*(\d+(?:\.\d+)?)\s*(seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h)?\b",
    re.IGNORECASE,
)
UNIT_S = {"s": 1, "m": 60, "h": 3600}

LABELS = {
    FailureKind.NETWORK: "mạng/API",
    FailureKind.RUNTIME_START: "lỗi khởi động",
    FailureKind.COMMAND_TIMEOUT: "lệnh quá giờ",
    FailureKind.AUTH: "chưa đăng nhập",
    FailureKind.AI: "lỗi của AI",
}


def classify(error: str | None, *, progressed: bool, stalled: bool = False, command_killed: bool = False) -> FailureKind:
    """The kind of an ERROR turn. `progressed`: the turn used tokens, sent an event or called a tool."""
    if AUTH.search(error or ""):
        return FailureKind.AUTH  # before the network: a failed sign-in often drags a "fetch failed" along
    if stalled or NETWORK.search(error or ""):
        return FailureKind.NETWORK
    if not progressed:
        return FailureKind.RUNTIME_START
    if command_killed:
        return FailureKind.COMMAND_TIMEOUT
    return FailureKind.AI


def rate_limited(error: str | None) -> bool:
    return bool(RATE_LIMIT.search(error or ""))


def rate_limit_wait(error: str | None) -> float | None:
    """Seconds the error text asks the ticket to wait before the next try; None when it names none (or zero)."""
    found = WAIT.search(error or "")
    if not found:
        return None
    seconds = float(found.group(1)) * UNIT_S[(found.group(2) or "s")[0].lower()]
    return seconds if seconds > 0 else None


def label(kind: str | None) -> str:
    try:
        return LABELS[FailureKind(kind)]
    except ValueError:
        return LABELS[FailureKind.AI]


def hint(kind: str | None, runtime: str, retries: int, error: str | None = None) -> str:
    """What a person needs to do (or that nothing is needed), after the office tried `retries` more times."""
    tried = f"đã thử lại {retries} lần; " if retries else ""
    if kind == FailureKind.NETWORK:
        return f"{tried}office chờ mạng rồi tự chạy lại; muốn chạy ngay thì bấm Thử lại"
    if kind == FailureKind.RUNTIME_START:
        if COMMAND_LINE_TOO_LONG.search(error or ""):
            return f"{tried}dòng lệnh khởi động {runtime} quá dài (WinError 206), không phải thiếu {runtime}; cần Dev xem"
        return f"{tried}kiểm tra {runtime} trên máy (cài đặt, đăng nhập) rồi bấm Thử lại"
    if kind == FailureKind.AUTH:
        return f"{runtime} trên máy chạy office chưa đăng nhập hoặc phiên đăng nhập đã hết hạn. Mở terminal trên máy đó, chạy `{sign_in_command(runtime)}`, rồi bấm Thử lại"
    if kind == FailureKind.COMMAND_TIMEOUT:
        return "cần bạn xem: lệnh của AI chạy quá giới hạn; tăng command_timeout_s trong profile hoặc nhắn AI chạy hẹp hơn"
    return "cần bạn xem tiến độ rồi nhắn hướng đi tiếp hoặc bấm Thử lại"


def sign_in_command(runtime: str) -> str:
    """What a person types on the office machine to sign the runtime in."""
    return SIGN_IN.get(runtime.lower().split(":")[0], f"lệnh đăng nhập của {runtime}")


def run_error(kind: str | None, runtime: str, retries: int, error: str | None) -> str:
    """The error of a failed run (runs.error, and the ticket comment after "Lượt chạy lỗi: ")."""
    return f"{runtime} · {label(kind)}: {hint(kind, runtime, retries, error)}. Chi tiết: {error}"


def retry_title(kind: str | None, runtime: str, attempt: int, of: int, delay_s: float) -> str:
    """The activity line of an automatic retry."""
    return f"{runtime} · {label(kind)}: tự thử lại lần {attempt}/{of} sau {_duration(delay_s)}, không cần làm gì"


def api_url(runtime: str, urls: Mapping[str, str], env: Mapping[str, str]) -> str:
    """The API address a runtime calls, probed while its tickets wait for the network (AO-36). Claude follows
    ANTHROPIC_BASE_URL when the machine sets one (a company proxy)."""
    if runtime == "Claude" and env.get("ANTHROPIC_BASE_URL"):
        return env["ANTHROPIC_BASE_URL"]
    return urls.get(runtime) or DEFAULT_API_URLS[runtime]


def resume_prompt(command: str | None) -> str:
    """The message that resumes the session of a turn cut off by a network/API failure."""
    doing = f" while this command was running: `{command}`" if command else ""
    return (
        f"The previous turn lost its connection to the API (mất kết nối API){doing}. Continue the same work. Before you "
        "run anything again, check the result of your last command or your last edit (it may have finished or been "
        "applied), so you do not repeat it."
    )


def _duration(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds // 60}m" if seconds >= 60 and seconds % 60 == 0 else f"{seconds}s"
