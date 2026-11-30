"""Shared constants and utilities — no intra-package imports, so other modules can safely import from here."""
from pathlib import Path
import re
import unicodedata
from anthropic import Anthropic
from dotenv import load_dotenv
import os
from .workspace import WORKSPACE_DIR
ALLOWED_BASE_DIR = WORKSPACE_DIR

# Tool-internal cap for raw command/search stdout — keeps a single command
# result bounded regardless of the entry-level cap below. 7_500 tokens ≡ the
# old 30_000-char cap for ASCII content (4 chars/token).
MAX_TOOL_OUTPUT_TOKENS = 7_500
# Entry-level (wrapper) cap, in TOKENS. Must cover a full read_file page so
# the invariant "a page passes WITHOUT head+tail mangling — a mid-content
# marker here would corrupt content used for edits" holds. read_file caps
# its own pages at compact.READ_PAGE_TOKENS (27K) and continues by
# char_offset, so a page never reaches this cap; the headroom is deliberate
# (other tools' results, and the old byte-based page cap's worst case: 100KB
# of CJK ≈ 51K tokens). Catastrophic backstop only; working-level caps live
# in the tools.
MAX_RESULT_ENTRY_TOKENS = 60_000

# ── Model-request policy ──
# Shared by the agent loop and the compaction summarizer (compact.py) so the
# two cannot drift: transient errors (429/503/529, connection) are retried
# MAX_API_RETRIES times with exponential backoff from RETRY_BASE_DELAY; an
# output cut at max_tokens is kept and continued, at most MAX_RECOVERY_RETRIES
# times after the first (escalated) continuation, before it is given up.
MAX_API_RETRIES = 3
RETRY_BASE_DELAY = 1.0  # seconds
MAX_RECOVERY_RETRIES = 3


def is_prompt_too_long_error(e: BaseException) -> bool:
    """The API rejected the request for exceeding the model's context window.

    Read from status + message, duck-typed (providers word it differently:
    "prompt is too long", "context_length_exceeded", "maximum context
    length").  Shared by the agent loop (reactive compact) and the compaction
    summarizer (tail trim) so the two cannot disagree about what a rejection
    means.  This is also the only reliable statement of the window size the
    code has — no constant here guesses it.
    """
    if getattr(e, "status_code", None) != 400:
        return False
    msg = str(getattr(e, "message", "")).lower()
    return any(s in msg for s in ("too long", "context_length", "context length",
                                  "context window", "maximum context"))
TEAM_DIR = ALLOWED_BASE_DIR / ".team"
INBOX_DIR = ALLOWED_BASE_DIR / ".inbox"
load_dotenv()
MODEL_ID = os.getenv("MODEL_ID")
API_KEY = os.getenv("API_KEY")
BASE_URL = os.getenv("BASE_URL")
_timeout = int(os.getenv("ANTHROPIC_TIMEOUT", "600"))  # 10 min default for long code gen
client = Anthropic(
    api_key=API_KEY,
    base_url=BASE_URL,
    timeout=_timeout,
)

# EVAL 阶段独立模型配置（用于 PRDBench EVAL 解耦 DEV/EVAL 系统性偏差）
# 未配置时 fallback 到主 client + 主 MODEL_ID（语义等同现状，adapter 会打 WARNING）
EVAL_MODEL_ID = os.getenv("EVAL_MODEL_ID")
EVAL_API_KEY = os.getenv("EVAL_API_KEY") or API_KEY
EVAL_BASE_URL = os.getenv("EVAL_BASE_URL") or BASE_URL
eval_client = Anthropic(
    api_key=EVAL_API_KEY,
    base_url=EVAL_BASE_URL,
    timeout=_timeout,
)

# PRDBench mode: relaxes dangerous command checks for benchmark execution
_PRDBENCH_MODE = os.getenv("PRDBENCH_MODE", "false").lower() == "true"
DANGEROUS_COMMANDS = [
    r"\brm\s+-rf\s+/",
    r"\brm\s+-rf\s+~",
    r"\brm\s+-rf\s+\$HOME",
    r"\bmkfs\.",
    r"\bdd\s+if=.*of=/dev/",
    r">\s*/etc/passwd",
    r">\s*/etc/shadow",
    r">\s+/dev/(sda|nvme|hd)",
    r"\b:(){ :|:& };:",
    r"\bchmod\s+-R\s+777\s+/",
    r"\bchown\s+-R\s+.*\s+/",
    r"\bsudo\s+rm\s+-rf",
    r"\bsu\s+-",
    r"\bpasswd\b",
    r"\buseradd\b",
    r"\busermod\b",
    r"\bgroupadd\b",
    r"\bshutdown\b",
    r"\breboot\b",
    r"\binit\s+0",
    r"\bsystemctl\s+(stop|restart)\s+(ssh|network|systemd)",
    r"\bkubectl\s+delete\s+.*--all",
    r"\bdocker\s+(rm|kill)\s+.*\*",
    r"\bcurl\s+.*\|\s*sh",
    r"\bwget\s+.*\|\s*sh",
    r"\beval\s*\$",
    r"\bexec\s*\$",
    r"\$\(",
    r"`",
    r"\|\s*(ba)?sh\b",
    r"\bexport\s+\w*(KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)",
    r"\btee\s+/etc/(passwd|shadow|sudoers|hosts)",
    r"\bkill\s+-9\s+1\b",
    r"\bkillall\s+(init|systemd|sshd)",
]

RISKY_COMMANDS = [
    r"\brm\s+",
    r"\bmv\s+",
    r"\bkill\s+",
    r"\bpip\s+uninstall",
    r"\bnpm\s+uninstall",
    r"\bgit\s+push\s+.*--force",
    r"\bgit\s+reset\s+--hard",
    r"\bgit\s+clean",
    r"\bdocker\s+rm\s+",
    r"\bdocker\s+rmi\b",
    r"\bdocker\s+system\s+prune",
    r"\bchmod\s+",
    r"\bchown\s+",
]

RISKY_PATTERNS = [re.compile(p, re.IGNORECASE) for p in RISKY_COMMANDS]


def check_risky_command(command: str) -> str | None:
    """Check if command is risky (not dangerous, but destructive). Returns reason or None."""
    for pattern in RISKY_PATTERNS:
        if pattern.search(command):
            return f"Risky command requires confirmation: matched '{pattern.pattern}'"
    return None


SHELL_INJECTION_PATTERNS = [re.compile(p, re.IGNORECASE) for p in [r"\$\(", r"`"]]
DANGEROUS_PATTERNS = [
    re.compile(p, re.IGNORECASE) for p in DANGEROUS_COMMANDS if p not in [r"\$\(", r"`"]
]


def check_dangerous_command(command: str) -> str | None:
    # In PRDBench mode, only block truly destructive commands, not shell substitution
    if _PRDBENCH_MODE:
        for pattern in DANGEROUS_PATTERNS:
            if pattern.search(command):
                return f"Dangerous command detected and blocked: pattern '{pattern.pattern}'"
        return None
    for pattern in SHELL_INJECTION_PATTERNS:
        if pattern.search(command):
            return f"Shell command substitution blocked for safety (matched '{pattern.pattern}'). Use direct commands instead of $() or backtick substitution."
    for pattern in DANGEROUS_PATTERNS:
        if pattern.search(command):
            return f"Dangerous command detected and blocked: pattern '{pattern.pattern}'"
    return None


def estimate_tokens(text: str) -> int:
    """Canonical token estimation: CJK chars ~1.5 tokens each, others ~4 chars/token.

    Single source of truth shared with compact.py (which re-exports it), so
    truncation decisions and context-budget accounting use the same model.
    """
    if not text:
        return 0
    if text.isascii():
        return max(1, len(text) // 4)
    cjk_count = sum(
        1 for ch in text if unicodedata.east_asian_width(ch) in ("W", "F")
    )
    return max(1, int(cjk_count * 1.5 + (len(text) - cjk_count) / 4))


def _fit_prefix_chars(text: str, token_budget: float) -> int:
    """Longest prefix of ``text`` whose estimated token count fits the budget."""
    total = 0.0
    for i, ch in enumerate(text):
        total += 1.5 if unicodedata.east_asian_width(ch) in ("W", "F") else 0.25
        if total > token_budget:
            return i
    return len(text)


def _fit_suffix_chars(text: str, token_budget: float) -> int:
    """Longest suffix of ``text`` whose estimated token count fits the budget."""
    total = 0.0
    for n in range(1, len(text) + 1):
        total += 1.5 if unicodedata.east_asian_width(text[-n]) in ("W", "F") else 0.25
        if total > token_budget:
            return n - 1
    return len(text)


def _truncate_tokens(text: str, max_tokens: int, label: str = "Output truncated") -> str:
    """Head+tail truncate ``text`` to fit ``max_tokens`` (estimated).

    Both the decision and the execution are in tokens, so CJK-heavy content
    is bounded by the same budget as ASCII. The char-based caps this replaces
    assumed 4 chars/token; CJK is 1.5 tokens/char, which let a "30K-char"
    result carry 45K tokens — 6x its intended budget.
    """
    if estimate_tokens(text) <= max_tokens:
        return text
    marker = f"\n... [{label}: {len(text)} chars total, showing first and last parts] ...\n"
    content_budget = max_tokens - estimate_tokens(marker) - 20  # estimator slack
    content_budget = max(content_budget, 100)
    half = content_budget / 2
    head = text[:_fit_prefix_chars(text, half)]
    tail_n = _fit_suffix_chars(text, half)
    return head + marker + (text[-tail_n:] if tail_n else "")


def exit_status_header(returncode: int) -> str:
    """Status-first contract line for a non-zero command exit.

    Every tool already leads failures with ``Error: ...``; this gives command
    runners the same shape so that (a) the model learns the outcome on line
    one and (b) every head+tail truncation preserves it without special
    handling. Compaction reads this line instead of parsing the body.
    """
    return f"[exit code {returncode}]\n"


def _truncate_output(output: str, max_tokens: int = MAX_TOOL_OUTPUT_TOKENS) -> str:
    return _truncate_tokens(output, max_tokens, label="Output truncated")


def _truncate_for_context(text: str, max_tokens: int = MAX_RESULT_ENTRY_TOKENS) -> str:
    return _truncate_tokens(text, max_tokens, label="Result truncated for context")
