import json
import logging
import re
import time
from functools import wraps
from typing import Any

import anthropic

from .observability import observation, record_response
# 单一来源:token 估算与按 token 截断的原语在 _constants(无内部依赖,
# 入口层 wrapper 也用它),compact 复用同一模型避免两套估算漂移。
# 请求策略(重试/退避/截断续写次数)同样来自 _constants:摘要器与主循环
# 共用一份,不能各自漂移(agent_loop 已 import compact,反向引用会循环)。
from ._constants import (  # noqa: F401 (re-exported)
    MAX_API_RETRIES,
    MAX_RECOVERY_RETRIES,
    RETRY_BASE_DELAY,
    _truncate_tokens,
    estimate_tokens,
    is_prompt_too_long_error,
)

# Denominator for every window-measure ratio below.  A constant for now;
# later it comes from the model configuration (input budget = window − output
# reserve).  All window measures are RATIOS of it; information measures are
# absolute on purpose (a bigger window does not make a 6K excerpt more useful
# or a 10K summary denser — only more verbose).
MAX_CONTEXT_TOKENS = 100_000

# Two-stage compaction (fractions of MAX_CONTEXT_TOKENS):
#   >85%  — stage 1: graded tool-output clearing (deterministic, no LLM).
#           Recent window stays intact; the residue band outside it keeps a
#           3K-token head+tail per result; everything older becomes a
#           one-line placeholder (re-runnable).
#   still >=80% after clearing — stage 2: Claude Code-style structured
#           summarization (8 sections, explicit next step) of everything
#           before THE SAME recent window, target <=40%.
#   summarizer failure — stage 3: mechanical fallback (no LLM): clear ALL
#           tool outputs, keep every word of conversation text.
CLEAR_TRIGGER_RATIO = 0.85   # needs_compaction default threshold
CLEAR_TARGET_RATIO = 0.80    # stage 1 target (>= this after clearing -> escalate)
SUMMARY_TARGET_RATIO = 0.40  # stage 2 target
CLEAR_RECENT_RATIO = 0.20    # protected recent window
CLEAR_RESIDUE_RATIO = 0.30   # residue band mass: keeps the 20% + 30% = 50% floor
TURN_BUDGET_RATIO = 0.30     # per-turn tool-result mass (compaction acts between turns only)

# ── Information measures: absolute ──
MAX_TOOL_RESULT_TOKENS = 3_000   # residue kept per aged result
SUMMARY_MAX_TOKENS = 5_000       # 8-section summary output budget
_SHORT_RESULT_TOKENS = 80        # kept verbatim everywhere; ≈ placeholder cost
_ANCHOR_MARGIN_TOKENS = 3_000    # anchor (first message) + slack in the tail bound


def _scaled(ratio: float) -> int:
    return int(MAX_CONTEXT_TOKENS * ratio)


# ── Derived from the ratios; never hardcode these ──
RECENT_WINDOW_TOKENS = _scaled(CLEAR_RECENT_RATIO)      # 20K
CLEAR_TARGET_TOKENS = _scaled(CLEAR_TARGET_RATIO)       # 80K
SUMMARY_TARGET_TOKENS = _scaled(SUMMARY_TARGET_RATIO)   # 40K
CLEAR_RESIDUE_COUNT = max(1, _scaled(CLEAR_RESIDUE_RATIO) // MAX_TOOL_RESULT_TOKENS)  # 10
# Largest tail stage 2 keeps verbatim before it starts shortening that tail
# (the per-turn budget admits the last message whatever its size): the
# stage-2 target minus summary and anchor margin, so a tail within it can
# never push the compacted result past target.  This is a TARGET-line bound
# on a whole tail (results + the assistant's tool_use args), NOT the test
# for "did the per-turn budget hold" — that test is on results alone, see
# _tail_cut.
_PROTECTED_EXCHANGE_MAX_TOKENS = (
    SUMMARY_TARGET_TOKENS - SUMMARY_MAX_TOKENS - _ANCHOR_MARGIN_TOKENS)  # 32K
# The per-turn budget yields to that bound: 0.30·C ≤ 0.40·C − S − M holds
# only for C ≥ 80K, so take the min and the invariant holds for any window.
# What the min guarantees: a whole budget of results fits inside the tail
# bound (with ~2K of room for args).  Tool_use args beyond that room are
# model output the budget cannot bound; _tail_cut keeps a budget-respecting
# exchange anyway rather than summarizing the work in hand.
MAX_TURN_RESULT_TOKENS = min(_scaled(TURN_BUDGET_RATIO), _PROTECTED_EXCHANGE_MAX_TOKENS)  # 30K
# Largest page read_file returns, in tokens: the per-turn budget less room
# for the page header and the continuation pointer, so a page ALWAYS fits
# the budget when read alone — by construction, at the tool.  read_file cuts
# an oversized page at a character boundary and reports ``char_offset`` to
# resume from: line paging cannot reach inside a line, and for a line longer
# than the budget the budget layer's "limit <= M" advice was a dead end.
READ_PAGE_TOKENS = int(MAX_TURN_RESULT_TOKENS * 0.9)  # 27K

logger = logging.getLogger("penguin")


def _observed_compaction(strategy: str):
    def decorate(fn):
        @wraps(fn)
        def wrapped(messages, *args, **kwargs):
            with observation(
                "context.compact", metadata={"strategy": strategy, "messages_before": len(messages)},
            ) as span:
                # Disabled tracing must not add an extra traversal of long histories.
                enabled = getattr(span, "enabled", False)
                before = estimate_messages_tokens(messages) if enabled else None
                result = fn(messages, *args, **kwargs)
                metadata = {"messages_after": len(result)}
                if enabled:
                    metadata.update(estimated_tokens_before=before,
                                    estimated_tokens_after=estimate_messages_tokens(result))
                span.update(metadata=metadata)
                return result
        return wrapped
    return decorate


def needs_compaction(
    last_input_tokens: int,
    pending_delta: int,
    max_tokens: int = MAX_CONTEXT_TOKENS,
    threshold: float = CLEAR_TRIGGER_RATIO,
) -> bool:
    """Fast check whether to run the compaction pipeline.

    Uses the API-reported input_tokens as the exact baseline and adds
    an estimate of tokens appended since the last API call.  When no
    API data is available (new / resumed session without persisted
    usage), falls back to evaluating the local estimate alone, so a
    fresh session does not compact unconditionally.

    Args:
        last_input_tokens: input_tokens from the most recent API response.
        pending_delta:     estimated tokens of messages added since that
                           API call (assistant turn + tool results); when
                           no API baseline exists this is the full local
                           estimate of all messages.
        max_tokens:        context window budget.
        threshold:         trigger ratio; defaults to the stage-1 clear
                           trigger (85% of the context window).
    """
    if last_input_tokens <= 0:
        # No API-reported baseline yet: trust the local estimate only.
        # (At session start callers pass the full estimate of all
        # messages as pending_delta, so this compares the real size.)
        return pending_delta > max_tokens * threshold
    estimated = last_input_tokens + pending_delta
    return estimated > max_tokens * threshold


COMPACT_SYSTEM_PROMPT = """You are a conversation compactor. Summarize the conversation history between a user and a coding assistant. Your summary REPLACES the summarized span — anything omitted from it is permanently lost. The user's task and the newest messages are kept verbatim alongside it.

The user message has up to three parts:
- "The user's task" is the original request, kept verbatim after your summary. Judge every fact below by its bearing on that task.
- "Conversation to summarize" is your subject.
- "Kept verbatim after the summary" are the newest messages, also kept verbatim. They are context, not material to summarize: do not repeat them, be consistent with them, and where they contradict the summarized span, they win.
A tool result shown as "[Tool result cleared ... Status: ...]" or as a head+tail excerpt has lost its body: record the stated fact, never reconstruct the content.

Structure the summary with exactly these sections:

1. Primary Request and Intent: the task(s) as stated in the user's task and refined by later requests, quoted or closely paraphrased, with any explicit constraints.
2. Key Technical Concepts and Decisions: important design decisions and their rationale.
3. Files and Code Sections: every file read, written, or edited — full path plus a brief description of what changed and why. Include exact function/class names where relevant.
4. Errors and Fixes: errors encountered and how each was resolved. List unresolved errors explicitly.
5. Problem Solving: solved and open problems, with the approaches tried.
6. Commands and Verification: key commands run (tests, builds, greps) and their outcomes.
7. Pending Tasks: everything not yet done.
8. Current Work and Next Step: the state at the END of the summarized span — the verbatim messages that follow continue from there.

Be dense and factual; preserve exact paths, identifiers, command lines, and error messages. Do not narrate."""

def estimate_messages_tokens(messages: list[dict[str, Any]]) -> int:
    total = 0
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            total += estimate_tokens(content)
        elif isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                block_type = block.get("type")
                if block_type == "text":
                    total += estimate_tokens(block.get("text", ""))
                elif block_type == "tool_use":
                    total += estimate_tokens(json.dumps(block.get("input", {}))) + 20
                elif block_type == "tool_result":
                    rc = block.get("content", "")
                    if isinstance(rc, str):
                        total += estimate_tokens(rc)
                    elif isinstance(rc, list):
                        for sub in rc:
                            if isinstance(sub, dict):
                                total += estimate_tokens(sub.get("text", ""))
                    total += 10
    return total


def _head_tail_truncate(text: str, max_tokens: int) -> str:
    """Head+tail truncation to a token budget (delegates to _truncate_tokens)."""
    return _truncate_tokens(text, max_tokens, label="Truncated")


def _strip_old_thinking(
    messages: list[dict[str, Any]], keep_recent: int = 1
) -> list[dict[str, Any]]:
    """移除旧的 thinking block，最近 keep_recent 轮 assistant 完整保留 thinking。"""
    assistant_indices = [
        i for i, m in enumerate(messages) if m.get("role") == "assistant"
    ]
    recent_set = set(assistant_indices[-keep_recent:]) if assistant_indices else set()

    result = []
    for i, msg in enumerate(messages):
        content = msg.get("content")
        if msg.get("role") != "assistant" or not isinstance(content, list):
            result.append(msg)
            continue
        if i not in recent_set:
            new_blocks = [b for b in content if not (isinstance(b, dict) and b.get("type") == "thinking")]
            if len(new_blocks) == len(content):
                result.append(msg)
            else:
                result.append({"role": "assistant", "content": new_blocks})
        else:
            result.append(msg)
    return result


def _compact_oversized_blocks(msg: dict[str, Any]) -> dict[str, Any]:
    """只截断 tool_result block（head+tail），其他类型不截断，thinking 交给 _strip_old_thinking。"""
    content = msg.get("content")

    if not isinstance(content, list):
        return msg

    changed = False
    new_blocks = []
    for block in content:
        if not isinstance(block, dict):
            new_blocks.append(block)
            continue

        block_type = block.get("type")

        # tool_result — head+tail 截断
        if block_type == "tool_result":
            rc = block.get("content", "")
            if isinstance(rc, str) and estimate_tokens(rc) > MAX_TOOL_RESULT_TOKENS:
                truncated = _head_tail_truncate(rc, MAX_TOOL_RESULT_TOKENS)
                new_blocks.append({
                    "type": "tool_result",
                    "tool_use_id": block.get("tool_use_id", ""),
                    "content": truncated,
                })
                changed = True
                continue
            elif isinstance(rc, list):
                new_sub_blocks = []
                sub_changed = False
                for sub in rc:
                    if isinstance(sub, dict):
                        if sub.get("type") == "text" and estimate_tokens(sub.get("text", "")) > MAX_TOOL_RESULT_TOKENS:
                            truncated = _head_tail_truncate(sub["text"], MAX_TOOL_RESULT_TOKENS)
                            new_sub_blocks.append({"type": "text", "text": truncated})
                            sub_changed = True
                            continue
                        elif sub.get("type") == "image":
                            new_sub_blocks.append({"type": "text", "text": "[Image removed due to size]"})
                            sub_changed = True
                            continue
                    new_sub_blocks.append(sub)
                if sub_changed:
                    new_blocks.append({
                        "type": "tool_result",
                        "tool_use_id": block.get("tool_use_id", ""),
                        "content": new_sub_blocks,
                    })
                    changed = True
                    continue

        # text / tool_use / thinking — 不截断
        new_blocks.append(block)

    if changed:
        return {"role": msg.get("role", "user"), "content": new_blocks}
    return msg


_TOOL_ARG_VALUE_CAP = 200  # per-value cap for embedded payloads (file contents)


def _serialize_tool_args(inp: dict[str, Any]) -> str:
    """Serialize tool_use input with per-value caps, not a blind JSON prefix cut.

    NOTE: this cap is attention/cost curation, NOT a safety bound — tool_use
    args are already bounded by the entry layer (<= MAX_RESULT_ENTRY_TOKENS
    per block) and by having entered the context at all, so the serialized
    input can never exceed the live context. The cap exists because embedded
    payloads (content, old_string/new_string) are (a) on disk — re-observable,
    and the summary is instructed not to reproduce code; (b) often stale
    (superseded by later edits); (c) dominant in write-heavy sessions. Short
    args (path, command, pattern) stay whole — they carry the identifiers the
    summary's Files/Commands sections need.
    """
    safe: dict[str, Any] = {}
    for k, v in inp.items():
        s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
        if len(s) > _TOOL_ARG_VALUE_CAP:
            safe[k] = s[:_TOOL_ARG_VALUE_CAP] + f"... [{len(s)} chars total]"
        else:
            safe[k] = v  # 短值保留原始类型,不做字符串化失真
    return json.dumps(safe, ensure_ascii=False)


def _serialize_messages(messages: list[dict[str, Any]]) -> str:
    """Convert messages to readable text for LLM summarization.

    Fidelity policy: this runs AFTER stage-1 grading, so tool_result content
    is already structurally bounded (residue band <= 3K tokens each, older
    results are tiny placeholders) — pass it through whole. The old 500-char
    truncation here was a cost bound from the pre-grading pipeline and only
    destroyed the error tails the residue band deliberately keeps.

    The one genuinely unbounded input is tool_use args (write_file/edit_file
    embed whole file contents, and tool_use blocks are never cleared) — those
    get per-value caps via _serialize_tool_args, keeping short identifier
    args (path, command) intact.
    """
    parts = []
    for msg in messages:
        role = msg.get("role", "unknown")
        content = msg.get("content")
        if isinstance(content, str):
            parts.append(f"[{role}]: {content}")
        elif isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                block_type = block.get("type")
                if block_type == "text":
                    parts.append(f"[{role}]: {block.get('text', '')}")
                elif block_type == "tool_use":
                    name = block.get("name", "")
                    inp = block.get("input", {})
                    parts.append(f"[{role}/tool_use]: {name}({_serialize_tool_args(inp)})")
                elif block_type == "tool_result":
                    rc = block.get("content", "")
                    if isinstance(rc, str):
                        parts.append(f"[{role}/tool_result]: {rc}")
                    elif isinstance(rc, list):
                        for sub in rc:
                            if isinstance(sub, dict) and sub.get("type") == "text":
                                parts.append(
                                    f"[{role}/tool_result]: {sub.get('text', '')}"
                                )
    return "\n\n".join(parts)


def _recent_window_start(messages: list[dict[str, Any]], window_tokens: int) -> int:
    """Index where the protected recent window begins — THE single boundary.

    Walks whole messages from the tail until ``window_tokens`` is used up.
    Index 0 (the original task statement) is never part of the window — it is
    kept verbatim alongside the summary.  The last message is always admitted,
    whatever its size: it is the work in hand, and the per-turn budget
    (MAX_TURN_RESULT_TOKENS) is what keeps that affordable.

    Both stages key off this one index: stage 1 clears everything outside it,
    stage 2 summarizes everything outside it (see _tail_cut).
    """
    n = len(messages)
    acc = 0
    recent_start = n
    for i in range(n - 1, 0, -1):
        cost = estimate_messages_tokens([messages[i]])
        if recent_start < n and acc + cost > window_tokens:
            break
        acc += cost
        recent_start = i
    return recent_start


def _snap_back(messages: list[dict[str, Any]], idx: int) -> int:
    """Move ``idx`` back to the assistant turn that opens its exchange, so a
    tool_use and its tool_result are never split across the summary (the
    forward snap this replaces dropped freshly admitted messages into it)."""
    while idx > 1 and messages[idx].get("role") != "assistant":
        idx -= 1
    return idx


def _tool_result_tokens(messages: list[dict[str, Any]]) -> int:
    """Tool-result mass of a message range, measured the way apply_turn_budget
    measures a turn: content only, no per-block overhead.  The guard's "did
    the budget hold?" question and the budget's own accounting must use the
    same measure — comparing a results-only budget against a whole tail is
    what let a budget-respecting exchange be summarized."""
    return sum(
        estimate_tokens(_result_text(block.get("content", "")))
        for msg in messages for block, _, _ in _iter_tool_results(msg)
    )


def _tail_cut(messages: list[dict[str, Any]], recent_start: int,
              max_tail_tokens: int) -> int:
    """Stage-2 cut point on the stage-1 window.

    Candidates in order of shrinking tail:
      1. the stage-1 boundary snapped back to its opening assistant;
      2. over ``max_tail_tokens`` — only the LAST exchange: the earlier tail
         joins the summary instead of dragging the fresh results with it;
      3. even the last exchange alone is over the bound — ask the per-turn
         budget, which bounds tool RESULTS: results within
         MAX_TURN_RESULT_TOKENS mean the budget held and only the assistant's
         tool_use args (model output, outside the budget's reach) pushed the
         tail over, so the exchange is still the work in hand and is kept.
         Results over the budget mean upstream failed, and summarizing is the
         only way back under budget.
    """
    idx = _snap_back(messages, recent_start)
    if estimate_messages_tokens(messages[idx:]) <= max_tail_tokens:
        return idx
    last = _snap_back(messages, len(messages) - 1)
    if estimate_messages_tokens(messages[last:]) <= max_tail_tokens:
        return last
    if messages[last].get("role") == "assistant" and \
            _tool_result_tokens(messages[last:]) <= MAX_TURN_RESULT_TOKENS:
        return last
    return len(messages)


def _iter_tool_results(msg: dict[str, Any]):
    """Yield (block, list_ref_or_None, position) for each tool_result block."""
    content = msg.get("content")
    if isinstance(content, list):
        for pos, block in enumerate(content):
            if isinstance(block, dict) and block.get("type") == "tool_result":
                yield block, content, pos


# Status-first contract: command runners lead non-zero exits with this line
# (see _constants.exit_status_header); every other tool leads failures with
# "Error: ...".  Compaction reads line one — no body parsing.
_STATUS_HEADER_RE = re.compile(r"^\[exit code (-?\d+)\]")


def _result_text(rc: Any) -> str:
    """Flatten a tool_result content (str or sub-block list) to text."""
    if isinstance(rc, str):
        return rc
    if isinstance(rc, list):
        return "\n".join(
            sub.get("text", "") for sub in rc
            if isinstance(sub, dict) and sub.get("type") == "text"
        )
    return ""


def _outcome(block: dict[str, Any], text: str) -> tuple[int | None, bool, bool]:
    """(exit_code, errored, failed) read from line one by the status-first
    contract — THE one place compaction decides whether a result failed, so
    clearing and withholding can never disagree about a tool's outcome."""
    flagged = bool(block.get("is_error"))
    lines = text.splitlines()
    first = lines[0].strip() if lines else ""
    m = _STATUS_HEADER_RE.match(first)
    exit_code = int(m.group(1)) if m else None
    errored = first.startswith("Error:") and not m
    failed = flagged or exit_code not in (None, 0) or errored
    return exit_code, errored, failed


def _hard_facts(block: dict[str, Any], text: str) -> str:
    """Facts that are expensive to reconstruct: exit status and failure type.

    Status comes from line one by contract — ``[exit code N]`` for command
    runners, ``Error: ...`` for every other tool — so it is read, not parsed
    out of the body.  The failure *type* genuinely lives at the end (a
    traceback's exception line, pytest's summary) and the tool cannot know
    it, so that single line is lifted, and only on evidence of failure: a
    successful command's last line is arbitrary output.  ``is_error`` (set
    only on permission/truncation paths) is kept on the block by the caller.
    """
    facts: list[str] = []
    flagged = bool(block.get("is_error"))
    lines = text.splitlines()
    first = lines[0].strip() if lines else ""
    body = lines[1:] if first and (_STATUS_HEADER_RE.match(first) or first.startswith("Error:")) else lines

    exit_code, errored, failed = _outcome(block, text)

    if flagged:
        facts.append("flagged as error")
    if exit_code is not None:
        facts.append(f"exit code {exit_code}")
    if errored:
        facts.append(_truncate_tokens(first, 60, label="line truncated"))
    elif failed:
        tail = [ln for ln in body if ln.strip()]
        last_line = tail[-1].strip() if tail else ""
        if last_line:
            facts.append(_truncate_tokens(last_line, 60, label="line truncated"))
    return "; ".join(facts)


# Synthetic results this module produces in place of tool output: the
# clearing placeholder and the per-turn budget's withheld notices.  Both are
# already minimal and carry the facts their producer chose to keep; clearing
# them again (stage 3 runs on stage-1 output; a later compaction cycle sees
# last cycle's placeholders) can only lose those facts — their first line is
# not a status header, so _hard_facts reads nothing and the placeholder would
# be replaced by an empty one.  Recognized by prefix, left alone.
_CLEARED_PREFIX = "[Tool result cleared to save context."
_WITHHELD_PREFIX = "[Output withheld:"


def _is_cleared(text: str) -> bool:
    """Already a clearing placeholder or a budget notice — nothing left to clear."""
    return text.startswith((_CLEARED_PREFIX, _WITHHELD_PREFIX))


def _cleared_content(block: dict[str, Any]) -> Any:
    """What a cleared tool_result's content becomes.

    Short results stay verbatim: the placeholder itself costs ~55 tokens, so
    replacing anything smaller saves nothing and destroys a confirmation or
    one-line error.  Long results become a placeholder that embeds the hard
    facts (exit status / error line) so the agent still knows what failed
    without re-running.  Idempotent: a result this module already replaced is
    returned as is (see _is_cleared).
    """
    rc = block.get("content", "")
    text = _result_text(rc)
    if estimate_tokens(text) <= _SHORT_RESULT_TOKENS or _is_cleared(text):
        return rc
    facts = _hard_facts(block, text)
    status = f" Status: {facts}." if facts else ""
    return (
        f"{_CLEARED_PREFIX}{status} The tool call above "
        "shows what was run; its outcome is reflected in later messages and "
        "in any conversation summary. Only re-run the tool if those are "
        "insufficient to proceed.]"
    )


def _graded_clear(
    messages: list[dict[str, Any]],
    recent_window_tokens: int,
    residue_count: int,
    residue_tokens: int,
    recent_start: int | None = None,
) -> list[dict[str, Any]]:
    """Stage 1: graded tool-output clearing (deterministic, no LLM).

    Three bands by recency:
      - recent window (newest ~20% of the budget): untouched — this is the
        work currently in the agent's hands;
      - residue band (next ``residue_count`` results outside the window):
        head+tail truncated to ``residue_tokens`` — keeps error tails while
        bounding the band's total;
      - everything older: short results verbatim, long ones a one-line
        placeholder embedding exit/error facts (loss is reversible —
        the tool can be re-run).
    """
    n = len(messages)
    if n == 0:
        return messages

    # The single protected boundary (index 0 stays out — task anchor).
    if recent_start is None:
        recent_start = _recent_window_start(messages, recent_window_tokens)

    # Collect the newest `residue_count` tool_result ids outside the window.
    residue_ids: set[str] = set()
    remaining = residue_count
    for i in range(recent_start - 1, 0, -1):
        for block, _, _ in _iter_tool_results(messages[i]):
            if remaining <= 0:
                break
            tid = block.get("tool_use_id", "")
            if tid in residue_ids:
                continue
            residue_ids.add(tid)
            remaining -= 1
        if remaining <= 0:
            break

    result = []
    for i, msg in enumerate(messages):
        if i >= recent_start or i == 0:
            result.append(msg)
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            result.append(msg)
            continue
        changed = False
        new_blocks = []
        for block in content:
            if not (isinstance(block, dict) and block.get("type") == "tool_result"):
                new_blocks.append(block)
                continue
            tid = block.get("tool_use_id", "")
            rc = block.get("content", "")
            if tid not in residue_ids:
                new_block = dict(block)
                cleared = _cleared_content(block)
                if cleared is block.get("content", ""):
                    new_blocks.append(block)  # short result: kept verbatim
                else:
                    new_blocks.append({**block, "content": cleared})
                    changed = True
                continue
            # Residue band: cap to residue_tokens (str) or per-sub-block
            # (list content), drop images — all ported from the old L1
            # pre-pass, which only ever made sense OUTSIDE the window.
            if isinstance(rc, str):
                if estimate_tokens(rc) > residue_tokens:
                    new_block = dict(block)
                    new_block["content"] = _truncate_tokens(rc, residue_tokens, label="Truncated")
                    new_blocks.append(new_block)
                    changed = True
                else:
                    new_blocks.append(block)
                continue
            if isinstance(rc, list):
                new_subs = []
                sub_changed = False
                for sub in rc:
                    if isinstance(sub, dict):
                        if sub.get("type") == "text" and estimate_tokens(sub.get("text", "")) > residue_tokens:
                            new_subs.append({"type": "text",
                                             "text": _truncate_tokens(sub["text"], residue_tokens, label="Truncated")})
                            sub_changed = True
                            continue
                        if sub.get("type") == "image":
                            new_subs.append({"type": "text", "text": "[Image removed due to size]"})
                            sub_changed = True
                            continue
                    new_subs.append(sub)
                if sub_changed:
                    new_block = dict(block)
                    new_block["content"] = new_subs
                    new_blocks.append(new_block)
                    changed = True
                else:
                    new_blocks.append(block)
                continue
            new_blocks.append(block)
        result.append({**msg, "content": new_blocks} if changed else msg)
    return result


# ── Per-turn result budget ──
# Compaction is a between-turns mechanism: a turn whose tool results exceed
# the window cannot be recovered by it, because the overflow IS the protected
# last message.  This bounds per-turn mass at the assembly point by
# construction — as backpressure, not truncation.
_READ_PAGE_HEADER_RE = re.compile(r"^\[Showing lines (\d+)-(\d+) of (\d+) total\]")


def _readfile_limit_advice(content: str, remaining: int) -> str:
    """Withheld read_file result → how to get it next time.

    read_file caps its own pages at READ_PAGE_TOKENS, so a page always fits
    when read ALONE; what it cannot do is share a turn whose remaining budget
    is smaller than the page.  The advice is therefore computed against that
    remainder (tokens scale with lines at uniform density): a page size that
    fits beside this turn's other results, if one exists — else read it
    alone.  No floor on the computed limit: "limit <= 50" for a file already
    read with limit=1 was a dead end."""
    head = (f"[Output withheld: this turn's tool-output budget "
            f"({MAX_TURN_RESULT_TOKENS} tokens) is exceeded. ")
    m = _READ_PAGE_HEADER_RE.match(content)
    cost = estimate_tokens(content)
    shown = int(m.group(2)) - int(m.group(1)) + 1 if m else 0
    fits = int(remaining / cost * shown) if shown and cost else 0
    about = f"The file has {m.group(3)} lines; " if m else ""
    if fits >= 1:
        return (head + f"{about}nothing was read into context. Re-read with "
                f"limit <= {fits} to fit beside this turn's other results, or "
                "call fewer tools per turn and retry this one alone.]")
    return (head + f"{about}nothing was read into context; the page is already "
            "as small as line paging makes it. Call fewer tools per turn and "
            "retry this one alone.]")


def _withheld_notice(block: dict[str, Any], text: str) -> dict[str, Any]:
    """``content`` + ``is_error`` for a withheld result in a multi-call turn.

    The body is dropped, the OUTCOME is not.  Whether the tool failed is read
    from line one by the status-first contract (``_outcome``); a real failure
    must never be rewritten as "ran successfully" — told that, the model would
    rerun a command whose side effects already happened.  A failed result
    carries the hard facts (exit code, last line), which is often all the
    model needs to proceed without rerunning anything.
    """
    head = (f"[Output withheld: this turn's tool-output budget "
            f"({MAX_TURN_RESULT_TOKENS} tokens) is exceeded. ")
    _, _, failed = _outcome(block, text)
    if failed:
        return {"content": (
            head + f"The tool FAILED: {_hard_facts(block, text)}. That is its real "
            "outcome, not an effect of the withholding; only the output body is "
            "hidden. Do not rerun a command with side effects just to see its "
            "output — to get the full error, run it with fewer tools per turn "
            "or redirect its output to a file and read the tail.]"),
            "is_error": True}
    facts = _hard_facts(block, text)
    status = f" ({facts})" if facts else ""
    return {"content": (
        head + f"The tool ran successfully{status}; its output was not shown. "
        "Call fewer tools per turn and retry this one if you need the output.]"),
        "is_error": True}


def apply_turn_budget(tool_calls_list: list[dict], tool_results: list[dict]) -> list[dict]:
    """Bound one turn's total tool-result mass (see MAX_TURN_RESULT_TOKENS).

    First-fit in tool_use order.  A result that does not fit is:
      - read_file        → withheld, with a concrete smaller ``limit`` to
                           retry with (it has a paging interface, so its
                           content is never silently truncated);
      - sole call        → truncated to the budget (no paging interface and
                           nothing else to drop — the one place truncation is
                           unavoidable; head+tail keeps the status line);
      - otherwise        → withheld (``_withheld_notice``): the text reports
                           the tool's REAL outcome from line one — a failed
                           command keeps its exit code and error line and is
                           not described as successful.
    Withheld results are flagged ``is_error`` so the model does not proceed
    as if it had the data.
    """
    remaining = MAX_TURN_RESULT_TOKENS
    out: list[dict] = []
    for tc, tr in zip(tool_calls_list, tool_results):
        content = tr.get("content", "")
        if not isinstance(content, str):
            out.append(tr)
            continue
        cost = estimate_tokens(content)
        if cost <= remaining:
            remaining -= cost
            out.append(tr)
            continue
        name = tc.get("name", "")
        if name == "read_file":
            out.append({**tr, "content": _readfile_limit_advice(content, remaining), "is_error": True})
        elif len(tool_calls_list) == 1:
            out.append({**tr, "content": _truncate_tokens(
                content, MAX_TURN_RESULT_TOKENS,
                label="Turn output budget exceeded; result truncated")})
        else:
            out.append({**tr, **_withheld_notice(tr, content)})
    return out


def _mechanical_fallback(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Stage 3: no-LLM fallback when the summarizer fails.

    Clears long tool outputs to fact-bearing placeholders (short results and
    exit/error facts survive, see _cleared_content) and keeps every word of
    conversation text (user messages, assistant reasoning, tool calls).
    """
    result = []
    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, list):
            result.append(msg)
            continue
        changed = False
        new_blocks = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                cleared = _cleared_content(block)
                if cleared is block.get("content", ""):
                    new_blocks.append(block)  # short result: kept verbatim
                else:
                    new_blocks.append({**block, "content": cleared})
                    changed = True
            else:
                new_blocks.append(block)
        result.append({**msg, "content": new_blocks} if changed else msg)
    return result


class _SummaryRejected(Exception):
    """The summarizer answered, but with something that must not replace
    history: an empty body, or output still cut at max_tokens after the
    loop's recovery policy ran its course.  The message is the reason, so
    the fallback observation says what happened."""


_SUMMARY_CONTINUE_PROMPT = (
    "Output token limit hit. Continue the summary from where it stopped — "
    "no apology, no recap; pick up mid-section and finish the remaining "
    "sections."
)
# Per-request output budget for a continuation after a first cut, as a
# multiple of the base budget (the loop escalates 16K→64K the same way).
# Twice is enough: every continuation re-sends the whole old-text mass, so a
# roomier cap means fewer round trips, while the 8-section structure keeps a
# summary well under it.
_SUMMARY_ESCALATION_FACTOR = 2

_TASK_HEADER = "[The user's task — kept verbatim after the summary]"
_OLD_HEADER = "[Conversation to summarize]"
_TAIL_HEADER = "[Kept verbatim after the summary — context only, do not summarize]"
_TAIL_NONE = "[No messages are kept verbatim after the summary.]"
_TAIL_OMITTED = ("[Kept verbatim after the summary — omitted: the full request exceeded "
                 "the model's context window. The newest messages still follow your summary.]")


def _summary_request(anchor_text: str, old_text: str, tail_text: str,
                     tail_omitted: bool = False) -> str:
    """The summarizer's user message: task + subject + verbatim tail, each
    labeled with its role.  The three parts partition what the result will
    contain (anchor, summary, tail), so the summarizer writes with the
    evidence its summary will sit between — the task to judge importance
    against, the tail to stay consistent with.  ``tail_omitted`` is only for
    a tail dropped under context pressure; no tail at all reads differently."""
    parts = [_TASK_HEADER, anchor_text, "", _OLD_HEADER, old_text, ""]
    if tail_text:
        parts += [_TAIL_HEADER, tail_text]
    else:
        parts.append(_TAIL_OMITTED if tail_omitted else _TAIL_NONE)
    return "\n".join(parts)


def _reduced_tail(tail_text: str, step: int) -> str:
    """Tail under context pressure: whole → head+tail half → omitted.  Only
    the tail yields: the reader of the result already has it in full, while
    the task and the subject have no other witness."""
    if step == 1:
        halved = _truncate_tokens(tail_text, estimate_tokens(tail_text) // 2, label="Tail excerpt")
        return halved if estimate_tokens(halved) < estimate_tokens(tail_text) else ""
    return ""


def _response_text(response: Any) -> str:
    text = ""
    for block in getattr(response, "content", None) or []:
        if getattr(block, "type", None) == "text":
            text += block.text
    return text


def _create_with_retries(
    client: Any, model_id: str, max_tokens: int, request_messages: list[dict[str, Any]],
    metadata: dict[str, Any],
) -> Any:
    """One ``messages.create`` under the agent loop's transient-error policy:
    MAX_API_RETRIES attempts, exponential backoff from RETRY_BASE_DELAY on
    429/503/529 and connection errors; anything else propagates at once.
    Each attempt is its own generation span."""
    for attempt in range(MAX_API_RETRIES):
        try:
            with observation(
                "llm.compact.summarize", as_type="generation", model=model_id,
                input={"system": COMPACT_SYSTEM_PROMPT, "messages": request_messages},
                metadata={**metadata, "attempt": attempt + 1},
                model_parameters={"max_tokens": max_tokens},
            ) as generation:
                response = client.messages.create(
                    model=model_id, max_tokens=max_tokens,
                    system=COMPACT_SYSTEM_PROMPT, messages=request_messages,
                )
                record_response(generation, response)
                return response
        except anthropic.APIStatusError as e:
            if e.status_code in (429, 503, 529) and attempt < MAX_API_RETRIES - 1:
                delay = RETRY_BASE_DELAY * (2 ** attempt)
                logger.warning("Summarizer rate limit/error (status %d), retrying in %.1fs",
                               e.status_code, delay)
                time.sleep(delay)
                continue
            raise
        except anthropic.APIConnectionError:
            if attempt < MAX_API_RETRIES - 1:
                delay = RETRY_BASE_DELAY * (2 ** attempt)
                logger.warning("Summarizer connection error, retrying in %.1fs", delay)
                time.sleep(delay)
                continue
            raise
    raise AssertionError("unreachable: every attempt returns or raises")


def _summarize_messages(
    normalized: list[dict[str, Any]],
    client: Any,
    model_id: str,
    split_idx: int,
    summary_max_tokens: int,
) -> list[dict[str, Any]] | None:
    """Stage 2: Claude Code-style structured summarization of old messages.

    Keeps the first message (original task anchor) and the recent tail
    verbatim; everything between becomes a standalone summary message.
    Returns None when there is nothing to summarize.

    The summarizer's request carries all three parts with their roles
    (_summary_request): the task to judge importance against, the span to
    summarize, and the tail to stay consistent with.  Task and tail go in
    WHOLE by default; the code has no statement of the model's context
    window, so the only reliable "over the limit" is the API's own
    prompt-too-long rejection — on which the tail alone is trimmed (halved,
    then omitted) and the request retried.  The task and the subject are
    never trimmed.

    Request handling otherwise follows the agent loop (agent_loop): transient
    errors are retried with backoff; output cut at max_tokens is KEPT and
    continued from ("resume, no recap"), with the per-request budget escalated
    once on the first cut and at most MAX_RECOVERY_RETRIES further
    continuations.  The assembled summary is then accepted only if it has a
    non-empty body and the final response was not a cut — otherwise
    _SummaryRejected, and the caller keeps the existing evidence via the
    mechanical fallback.
    """
    old_messages = normalized[1:split_idx]
    recent_messages = normalized[split_idx:]
    if not old_messages:
        return None

    old_text = _serialize_messages(old_messages)
    anchor_text = _serialize_messages([normalized[0]])
    tail_text = _serialize_messages(recent_messages)
    conversation = [{"role": "user", "content": _summary_request(anchor_text, old_text, tail_text)}]
    budget = summary_max_tokens
    has_escalated = False
    continuations = 0
    tail_step = 0  # 0 whole · 1 halved · 2 omitted — the only part that yields
    parts: list[str] = []
    response: Any = None
    while True:
        try:
            response = _create_with_retries(
                client, model_id, budget, conversation,
                {"old_messages": len(old_messages), "continuation": continuations, "tail_step": tail_step},
            )
        except anthropic.APIStatusError as e:
            # Over the model's window — the API is the only witness to that
            # limit.  Trim the tail and ask again; task and subject stay whole.
            if is_prompt_too_long_error(e) and tail_text and tail_step < 2:
                tail_step += 1
                tail_text = _reduced_tail(tail_text, tail_step)
                conversation[0] = {"role": "user", "content": _summary_request(
                    anchor_text, old_text, tail_text, tail_omitted=not tail_text)}
                logger.warning("Summary request exceeds the context window; tail %s, retrying",
                               "halved" if tail_text else "omitted")
                continue
            raise
        text = _response_text(response)
        parts.append(text)
        if getattr(response, "stop_reason", None) != "max_tokens":
            break
        # Truncated — the loop's policy: keep the partial and resume, raising
        # the per-request budget on the first cut.  A cut before any text has
        # nothing to resume from; the acceptance check below rejects it.
        if not text.strip():
            break
        if not has_escalated:
            budget = summary_max_tokens * _SUMMARY_ESCALATION_FACTOR
            has_escalated = True
            logger.warning("Summary cut at %d tokens, escalating to %d and continuing",
                           summary_max_tokens, budget)
        elif continuations >= MAX_RECOVERY_RETRIES:
            logger.warning("Summary still cut after %d continuations; rejecting",
                           MAX_RECOVERY_RETRIES)
            break
        else:
            continuations += 1
        conversation.append({"role": "assistant", "content": text})
        conversation.append({"role": "user", "content": _SUMMARY_CONTINUE_PROMPT})

    summary_text = "".join(parts)
    if not summary_text.strip():
        raise _SummaryRejected("empty summary body")
    if getattr(response, "stop_reason", None) == "max_tokens":
        raise _SummaryRejected(
            f"summary still cut at max_tokens after {continuations} continuation(s)")

    summary_msg = {
        "role": "user",
        "content": f"[Conversation Summary]\n{summary_text}",
    }
    ack_msg = {
        "role": "assistant",
        "content": "[Prior context acknowledged. Continuing from here.]",
    }
    return [normalized[0], summary_msg, ack_msg] + recent_messages


def _verify_tokens_within_budget(
    messages: list[dict[str, Any]],
    client: Any,
    model_id: str,
    max_tokens: int,
) -> bool:
    """Use count_tokens API for precise budget check. Returns True if within budget."""
    try:
        with observation("llm.count_tokens", metadata={"model": model_id}) as span:
            resp = client.messages.count_tokens(model=model_id, messages=messages)
            actual = resp.input_tokens
            span.update(output={"input_tokens": actual})
        if actual > max_tokens:
            logger.info("count_tokens verification: %d > %d", actual, max_tokens)
            return False
        return True
    except Exception:
        # API unavailable — trust the estimate
        return True


@_observed_compaction("proactive")
def llm_compact_messages(
    messages: list[dict[str, Any]],
    client: Any,
    model_id: str,
    max_tokens: int | None = None,
    summary_max_tokens: int = SUMMARY_MAX_TOKENS,
) -> list[dict[str, Any]]:
    """Compact messages with a two-stage pipeline and a mechanical fallback.

    Flow:
      0. Preprocess: normalize oversized blocks + strip old thinking.
      1. Stage 1 — graded tool-output clearing (no LLM): recent window
         intact, next 10 results keep a 3K residue, older results become
         one-line placeholders.  If this lands below ``max_tokens`` (default
         80% of the context window), done.
      2. Stage 2 — structured summarization (only if stage 1 left the
         context at >= 80%): everything before THE SAME recent window
         (minus the anchor) becomes an 8-section summary; the window stays
         verbatim.  Target 40% of the window.  The cut snaps back to the
         assistant turn opening the last exchange; a tail over
         _PROTECTED_EXCHANGE_MAX_TOKENS is first shortened to that last
         exchange alone, and given up only when the exchange's tool RESULTS
         exceed the per-turn budget (see _tail_cut).
      3. Stage 3 — mechanical fallback (summarizer failure, or a rejected
         summary — empty body, or still cut at max_tokens after the loop's
         retry/continue policy): clear ALL tool outputs, keep every word of
         conversation text.  No LLM.

    Args:
        messages: The conversation messages to compact.
        client: An anthropic.Anthropic client instance.
        model_id: The model ID to use for summarization.
        max_tokens: Stage 1 target.  ``None`` (default) resolves to
            ``MAX_CONTEXT_TOKENS * CLEAR_TARGET_RATIO``.
        summary_max_tokens: Max tokens for the LLM summary output.  5000
            keeps the compression ratio above ~10:1 on typical old-text
            masses while letting the 8-section summary carry exact error
            text and identifiers.
    """
    if not messages:
        return messages

    if max_tokens is None:
        max_tokens = CLEAR_TARGET_TOKENS
    summary_target = SUMMARY_TARGET_TOKENS
    recent_window_tokens = RECENT_WINDOW_TOKENS

    # Step 0: Preprocess — strip old thinking only.  Per-block result
    # truncation is deliberately NOT done here: the recent window must stay
    # untouched (a fresh oversized result IS the work in hand), and outside
    # the window the graded bands (residue 3K / placeholder) already bound
    # the mass.  A pre-pass here would truncate fresh results before the
    # grading ever sees them — the exact inversion of "protect first,
    # truncate outside".
    normalized = _strip_old_thinking(messages)

    # The protected recent window — computed ONCE and shared by both stages:
    # stage 1 clears outside it, stage 2 summarizes outside it.  20% of the
    # budget, or a quarter of the history when that is smaller (production
    # always hits the 20% side; the scaling keeps small histories testable).
    window_tokens = min(recent_window_tokens, estimate_messages_tokens(normalized) // 4)
    recent_start = _recent_window_start(normalized, window_tokens)

    # Stage 1: graded tool-output clearing (no LLM).
    # Still at/above the escalation line after clearing -> stage 2.
    cleared = _graded_clear(normalized, window_tokens, CLEAR_RESIDUE_COUNT,
                            MAX_TOOL_RESULT_TOKENS, recent_start=recent_start)
    if estimate_messages_tokens(cleared) < max_tokens:
        return cleared

    # Stage 2: structured summarization — a single attempt.  Everything before
    # the stage-1 window (minus the anchor) becomes the summary; the window
    # itself stays verbatim.  The result is bounded by anchor +
    # summary_max_tokens + the protected tail, which sits under summary_target
    # by construction (_PROTECTED_EXCHANGE_MAX_TOKENS).
    try:
        result = _summarize_messages(
            cleared, client, model_id,
            _tail_cut(cleared, recent_start, _PROTECTED_EXCHANGE_MAX_TOKENS),
            summary_max_tokens,
        )
    except Exception as e:
        # Transient errors were already retried inside; a rejected summary
        # (empty / still cut) lands here too.  Either way the old evidence
        # stays — cleared, not summarized away.
        reason = str(e) if isinstance(e, _SummaryRejected) else type(e).__name__
        logger.warning("LLM summarization failed (%s); using mechanical fallback", reason)
        with observation("context.compact.fallback",
                         metadata={"strategy": "mechanical_clear", "reason": reason}):
            return _mechanical_fallback(cleared)
    if result is None:
        # Nothing older than the protected tail to summarize.
        return cleared
    if estimate_messages_tokens(result) <= summary_target:
        if _verify_tokens_within_budget(result, client, model_id, summary_target):
            return result
    logger.info("Summary result over stage-2 target (%d tokens); returning best effort",
                summary_target)
    return result


def trim_messages(
    messages: list[dict[str, Any]], max_tokens: int = MAX_CONTEXT_TOKENS
) -> list[dict[str, Any]]:
    """Preprocessing-only trim: normalize oversized blocks + strip old thinking.

    Does not call LLM. If still over budget after preprocessing, returns
    preprocessed result — caller should use llm_compact_messages for full compaction.
    """
    if not messages:
        return messages

    normalized = [_compact_oversized_blocks(msg) for msg in messages]
    normalized = _strip_old_thinking(normalized)

    if estimate_messages_tokens(normalized) <= max_tokens:
        return normalized

    # Over budget after preprocessing — return preprocessed, caller handles full compaction
    logger.warning("trim_messages: still over budget after preprocessing")
    return normalized


def _opens_on_tool_results(msg: dict[str, Any]) -> bool:
    """A user message that carries tool_result blocks — valid only right after
    the assistant whose tool_use blocks it answers."""
    return msg.get("role") == "user" and next(_iter_tool_results(msg), None) is not None


@_observed_compaction("reactive")
def reactive_compact(
    messages: list[dict[str, Any]],
    keep_recent: int = 5,
) -> list[dict[str, Any]]:
    """Last-resort compact for a request the API rejected as too long even
    after proactive compaction: the original task plus the newest
    ~``keep_recent`` messages, trimmed to WHOLE turns.

    A turn opens on an assistant message whose tool_use blocks are answered
    by the user(tool_results) message right after it.  Cutting by message
    count alone can open the kept slice on THAT user message — an orphan
    tool_result whose tool_use was dropped — which the API rejects as a
    protocol error; the main loop resends this history verbatim, so a length
    problem becomes a dead run.  A cut landing on such an orphan therefore
    advances to the next assistant (the partial turn is dropped, not
    completed: this path exists to shrink), and the original task (index 0)
    stays in front — the agent still knows what it was asked to do, and the
    slice opens user-first.
    """
    n = len(messages)
    if n <= keep_recent:
        return messages
    start = n - keep_recent
    while start < n and _opens_on_tool_results(messages[start]):
        start += 1
    head = messages[0] if messages[0].get("role") == "user" else {
        "role": "user", "content": "[Earlier context removed due to length.]"}
    return [head] + messages[start:]
