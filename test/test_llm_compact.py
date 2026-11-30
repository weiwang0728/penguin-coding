"""Tests for LLM compact functionality in compact.py"""

import copy
import re
from unittest.mock import Mock

import anthropic
import pytest

import src.compact as compact_module
from src.compact import (
    CLEAR_RESIDUE_COUNT,
    CLEAR_TARGET_TOKENS,
    CLEAR_RECENT_RATIO,
    MAX_API_RETRIES,
    MAX_RECOVERY_RETRIES,
    MAX_TURN_RESULT_TOKENS,
    RECENT_WINDOW_TOKENS,
    SUMMARY_MAX_TOKENS,
    SUMMARY_TARGET_TOKENS,
    _OLD_HEADER,
    _PROTECTED_EXCHANGE_MAX_TOKENS,
    _TAIL_HEADER,
    _TAIL_NONE,
    _TAIL_OMITTED,
    _TASK_HEADER,
    apply_turn_budget,
    COMPACT_SYSTEM_PROMPT,
    MAX_CONTEXT_TOKENS,
    MAX_TOOL_RESULT_TOKENS,
    _cleared_content,
    _compact_oversized_blocks,
    _graded_clear,
    _head_tail_truncate,
    _iter_tool_results,
    _mechanical_fallback,
    _serialize_messages,
    _recent_window_start,
    _tail_cut,
    _strip_old_thinking,
    _tool_result_tokens,
    _verify_tokens_within_budget,
    estimate_messages_tokens,
    estimate_tokens,
    llm_compact_messages,
    reactive_compact,
    trim_messages,
)


# --- estimate_tokens ---


class TestEstimateTokens:
    def test_empty_string(self):
        assert estimate_tokens("") == 0

    def test_pure_ascii(self):
        # "hello world" = 11 chars → 11/4 ≈ 2.75 → 2
        assert estimate_tokens("hello world") == 2

    def test_pure_cjk(self):
        # 10 CJK chars → 10 * 1.5 = 15
        assert estimate_tokens("你好世界代码编写测试") == 15

    def test_mixed_cjk_and_ascii(self):
        # "你好hello" = 2 CJK + 5 ASCII
        # CJK: 2 * 1.5 = 3, ASCII: 5/4 = 1.25 → total ≈ 4
        assert estimate_tokens("你好hello") == 4

    def test_cjk_higher_than_old_method(self):
        """CJK text should estimate more tokens than len//4."""
        text = "这是一段中文文本"
        assert estimate_tokens(text) > len(text) // 4


# --- _verify_tokens_within_budget ---


class FakeCountTokensClient:
    """Mock client with count_tokens support."""
    def __init__(self, token_count: int):
        self._token_count = token_count
        self.messages = self._Messages(self._token_count)

    class _Messages:
        def __init__(self, token_count: int):
            self._token_count = token_count

        def count_tokens(self, **kwargs):
            return type("Resp", (), {"input_tokens": self._token_count})()


class FailingCountTokensClient:
    """Mock client where count_tokens raises."""
    def __init__(self):
        self.messages = self._Messages()

    class _Messages:
        def count_tokens(self, **kwargs):
            raise RuntimeError("API unavailable")


class TestVerifyTokensWithinBudget:
    def test_within_budget(self):
        client = FakeCountTokensClient(5000)
        assert _verify_tokens_within_budget([], client, "model", 10000) is True

    def test_over_budget(self):
        client = FakeCountTokensClient(15000)
        assert _verify_tokens_within_budget([], client, "model", 10000) is False

    def test_api_failure_trusts_estimate(self):
        client = FailingCountTokensClient()
        # Should return True (trust the estimate) when API fails
        assert _verify_tokens_within_budget([], client, "model", 10000) is True


# --- _head_tail_truncate ---


class TestHeadTailTruncate:
    def test_short_text_unchanged(self):
        assert _head_tail_truncate("hello", 100) == "hello"

    def test_truncation_preserves_head_and_tail(self):
        # 上限现在按 token 计（8K ASCII chars = 2000 tokens > 1000）
        text = "A" * 8000 + "B" * 8000
        result = _head_tail_truncate(text, 1000)
        assert result.startswith("A" * 1000)
        assert result.endswith("B" * 1000)
        assert "Truncated" in result
        assert "16000 chars total" in result
        from src.compact import estimate_tokens
        assert estimate_tokens(result) <= 1000

    def test_exact_length_not_truncated(self):
        text = "x" * 4000
        assert _head_tail_truncate(text, 1000) == text

    def test_cjk_bounded_by_token_budget(self):
        # 回归：CJK 1.5 tokens/char，上限按 token 计后不得突破预算
        from src.compact import MAX_TOOL_RESULT_TOKENS, estimate_tokens

        text = "测" * 12_000  # ≈ 18K tokens，旧 chars 换算下会全量进入历史
        result = _head_tail_truncate(text, MAX_TOOL_RESULT_TOKENS)
        assert estimate_tokens(result) <= MAX_TOOL_RESULT_TOKENS


# --- _compact_oversized_blocks ---


class TestCompactOversizedBlocks:
    def test_tool_result_head_tail_truncation(self):
        """tool_result should use head+tail truncation."""
        long_content = "A" * 10000 + "Z" * 10000
        msg = {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": long_content},
            ],
        }
        result = _compact_oversized_blocks(msg)
        result_content = result["content"][0]["content"]
        assert "A" in result_content[:100]
        assert "Z" in result_content[-100:]
        assert "Truncated" in result_content

    def test_tool_result_nested_text_head_tail(self):
        """Nested text blocks in tool_result should use head+tail."""
        long_text = "H" * 10000 + "T" * 10000
        msg = {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "t1",
                    "content": [{"type": "text", "text": long_text}],
                },
            ],
        }
        result = _compact_oversized_blocks(msg)
        text_block = result["content"][0]["content"][0]["text"]
        assert "H" in text_block[:100]
        assert "T" in text_block[-100:]
        assert "Truncated" in text_block

    def test_text_block_not_truncated(self):
        """text blocks should NOT be truncated regardless of size."""
        long_text = "x" * 50000
        msg = {
            "role": "assistant",
            "content": [{"type": "text", "text": long_text}],
        }
        result = _compact_oversized_blocks(msg)
        assert result == msg

    def test_tool_use_not_truncated(self):
        """tool_use blocks should never be modified."""
        msg = {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "t1", "name": "read_file", "input": {"path": "x" * 10000}},
            ],
        }
        result = _compact_oversized_blocks(msg)
        assert result == msg

    def test_thinking_not_truncated(self):
        """thinking blocks should NOT be truncated here (handled by _strip_old_thinking)."""
        long_thinking = "think" * 10000
        msg = {
            "role": "assistant",
            "content": [{"type": "thinking", "thinking": long_thinking}],
        }
        result = _compact_oversized_blocks(msg)
        assert result == msg

    def test_image_replaced_with_placeholder(self):
        """image blocks in tool_result should be replaced."""
        msg = {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "t1",
                    "content": [{"type": "image", "source": {"data": "big"}}],
                },
            ],
        }
        result = _compact_oversized_blocks(msg)
        sub_blocks = result["content"][0]["content"]
        assert any("[Image removed due to size]" in b.get("text", "") for b in sub_blocks)

    def test_small_tool_result_unchanged(self):
        """tool_result under threshold should not be modified."""
        msg = {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "small"},
            ],
        }
        assert _compact_oversized_blocks(msg) == msg

    def test_string_content_not_truncated(self):
        """Plain string content is not a tool_result block, should not be truncated."""
        long_content = "A" * 50000
        msg = {"role": "user", "content": long_content}
        assert _compact_oversized_blocks(msg) == msg


# --- _strip_old_thinking ---


class TestStripOldThinking:
    def test_old_thinking_removed(self):
        """Non-recent thinking blocks should be fully removed."""
        messages = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": [
                {"type": "thinking", "thinking": "old thought"},
                {"type": "text", "text": "reply"},
            ]},
            {"role": "user", "content": "more"},
            {"role": "assistant", "content": [
                {"type": "thinking", "thinking": "recent thought"},
                {"type": "text", "text": "recent reply"},
            ]},
        ]
        result = _strip_old_thinking(messages)
        # First assistant should have thinking removed
        assert not any(b.get("type") == "thinking" for b in result[1]["content"])
        # Last assistant should keep thinking intact
        assert any(b.get("type") == "thinking" for b in result[3]["content"])
        thinking_block = [b for b in result[3]["content"] if b.get("type") == "thinking"][0]
        assert thinking_block["thinking"] == "recent thought"

    def test_keep_recent_default_is_one(self):
        """By default, only the most recent assistant thinking is preserved."""
        messages = [
            {"role": "user", "content": "q1"},
            {"role": "assistant", "content": [
                {"type": "thinking", "thinking": "t1"},
                {"type": "text", "text": "a1"},
            ]},
            {"role": "user", "content": "q2"},
            {"role": "assistant", "content": [
                {"type": "thinking", "thinking": "t2"},
                {"type": "text", "text": "a2"},
            ]},
        ]
        result = _strip_old_thinking(messages)
        thinking_blocks = [
            b for m in result if m.get("role") == "assistant"
            for b in m.get("content", [])
            if isinstance(b, dict) and b.get("type") == "thinking"
        ]
        assert len(thinking_blocks) == 1
        assert thinking_blocks[0]["thinking"] == "t2"

    def test_no_assistant_messages(self):
        """Should handle messages with no assistant turns."""
        messages = [{"role": "user", "content": "hello"}]
        assert _strip_old_thinking(messages) == messages


# --- _serialize_messages ---


class TestSerializeMessages:
    def test_string_content(self):
        messages = [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi there"},
        ]
        text = _serialize_messages(messages)
        assert "[user]: hello" in text
        assert "[assistant]: hi there" in text

    def test_list_content_text(self):
        messages = [
            {"role": "assistant", "content": [{"type": "text", "text": "response"}]},
        ]
        text = _serialize_messages(messages)
        assert "[assistant]: response" in text

    def test_list_content_tool_use(self):
        messages = [
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "t1",
                        "name": "read_file",
                        "input": {"path": "main.py"},
                    }
                ],
            }
        ]
        text = _serialize_messages(messages)
        assert "read_file" in text
        assert "main.py" in text

    def test_list_content_tool_result_string(self):
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": "file content here"},
                ],
            }
        ]
        text = _serialize_messages(messages)
        assert "file content here" in text

    def test_list_content_tool_result_list(self):
        messages = [
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t1",
                        "content": [{"type": "text", "text": "nested result"}],
                    },
                ],
            }
        ]
        text = _serialize_messages(messages)
        assert "nested result" in text

    def test_empty_messages(self):
        assert _serialize_messages([]) == ""

    def test_non_dict_blocks_ignored(self):
        messages = [{"role": "user", "content": ["not a dict", 42]}]
        text = _serialize_messages(messages)
        assert text == ""

    def test_tool_result_passed_whole(self):
        # 序列化层不再截断 tool_result:Stage 1 分级清理已把可序列化的
        # 工具结果结构性地钳在残渣预算内,此处截断只会二次破坏残渣保
        # 下来的报错尾部。序列化层唯一保留的截断是 tool_use 参数
        # (write_file/edit_file 内嵌全文,真正无界)。
        long_content = "x" * 2000
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": long_content},
                ],
            }
        ]
        text = _serialize_messages(messages)
        assert long_content in text

    def test_tool_use_args_still_truncated(self):
        # tool_use 参数内嵌文件内容,无界,按值截断
        messages = [
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "t1", "name": "write_file",
                     "input": {"path": "a.py", "content": "y" * 10_000}},
                ],
            }
        ]
        text = _serialize_messages(messages)
        assert len(text) < 1000
        assert "write_file" in text
        assert '"path": "a.py"' in text  # 短参数完整保留
        assert "[10000 chars total]" in text  # 长值截断并标记

    def test_short_args_survive_long_sibling(self):
        # 盲切 200 字符会丢掉排在长值之后的结构信息;按键截断不会
        messages = [
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "t1", "name": "edit_file",
                     "input": {"path": "src/deep/module.py",
                               "old_string": "z" * 5000,
                               "limit": 42}},
                ],
            }
        ]
        text = _serialize_messages(messages)
        assert '"path": "src/deep/module.py"' in text
        assert '"limit": 42' in text
        assert "[5000 chars total]" in text


# --- Mock client for LLM compact tests ---


class FakeMessage:
    def __init__(self, text: str):
        self.type = "text"
        self.text = text


class FakeResponse:
    def __init__(self, summary: str, stop_reason: str = "end_turn"):
        self.content = [FakeMessage(summary)]
        self.stop_reason = stop_reason


class FakeClient:
    """Mock anthropic client that returns a canned summary."""

    def __init__(self, summary: str = "Summary of conversation."):
        self.messages = self._Messages(summary)

    class _Messages:
        def __init__(self, summary: str):
            self._summary = summary
            self.last_call = None
            self.calls: list[dict] = []

        def create(self, **kwargs):
            kwargs = copy.deepcopy(kwargs)   # the caller may mutate its list between calls
            self.last_call = kwargs
            self.calls.append(kwargs)
            return FakeResponse(self._summary)


class ScriptedClient:
    """Replays a fixed sequence per create() call: a FakeResponse, or an
    exception instance to raise.  Records every call's kwargs (deep-copied:
    the summarizer rebuilds its conversation list in place between calls)."""

    def __init__(self, *script):
        self.messages = self._Messages(list(script))

    class _Messages:
        def __init__(self, script):
            self._script = script
            self.calls: list[dict] = []

        def create(self, **kwargs):
            self.calls.append(copy.deepcopy(kwargs))
            step = self._script.pop(0) if len(self._script) > 1 else self._script[0]
            if isinstance(step, BaseException):
                raise step
            return step


class FailingClient:
    """Mock client that raises on API call."""

    class _Messages:
        def create(self, **kwargs):
            raise RuntimeError("API unavailable")

    def __init__(self):
        self.messages = self._Messages()


# --- _graded_clear / _mechanical_fallback ---


def _tool_history(rounds: int, result_text: str = "x" * 5000):
    """assistant(tool_use) + user(tool_result) pairs, plus a task anchor."""
    messages = [{"role": "user", "content": "Start"}]
    for i in range(rounds):
        messages.append({"role": "assistant", "content": [
            {"type": "tool_use", "id": f"t{i}", "name": "read_file",
             "input": {"path": f"f{i}.py"}},
        ]})
        messages.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": f"t{i}", "content": result_text},
        ]})
    return messages


class TestGradedClear:
    def test_recent_window_untouched(self):
        messages = _tool_history(20)
        # recent window covers the newest ~3 messages
        result = _graded_clear(messages, recent_window_tokens=3000,
                               residue_count=10, residue_tokens=MAX_TOOL_RESULT_TOKENS)
        assert result[-1] == messages[-1]
        assert result[-2] == messages[-2]

    def test_far_band_cleared_to_placeholder(self):
        messages = _tool_history(20)
        result = _graded_clear(messages, recent_window_tokens=3000,
                               residue_count=2, residue_tokens=MAX_TOOL_RESULT_TOKENS)
        # oldest results become placeholders
        first_rc = result[2]["content"][0]["content"]
        assert "[Tool result cleared" in first_rc
        assert result[2]["content"][0]["tool_use_id"] == "t0"

    def test_residue_band_truncated_to_budget(self):
        messages = _tool_history(6, result_text="测" * 5000)  # ≈7.5K tokens each
        window = 3000
        result = _graded_clear(messages, recent_window_tokens=window,
                               residue_count=10, residue_tokens=MAX_TOOL_RESULT_TOKENS)
        # every tool result outside the recent window lands <= 3K tokens
        for i in range(1, len(messages) - 3):
            for block in result[i].get("content", []):
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    if block["tool_use_id"] not in ("t4", "t5"):
                        rc = block["content"]
                        assert "[Tool result cleared" in rc or estimate_tokens(rc) <= MAX_TOOL_RESULT_TOKENS

    def test_residue_small_result_unchanged(self):
        messages = _tool_history(6, result_text="tiny output")
        result = _graded_clear(messages, recent_window_tokens=100,
                               residue_count=10, residue_tokens=MAX_TOOL_RESULT_TOKENS)
        # small results in the residue band pass through unchanged
        assert result[2]["content"][0]["content"] == "tiny output"

    def test_recent_window_oversized_result_stays_whole(self):
        # 回归:保护必须发生在截断之前。窗内的超大新鲜结果(agent 手上
        # 正在用的东西)必须原文保留——旧的 L1 预处理会在分级之前把它砍到 3K。
        big = "x" * 50_000  # ≈12.5K tokens
        messages = [
            {"role": "user", "content": "Start"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "t0", "name": "run_command",
                 "input": {"command": "pytest -x"}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t0", "content": big},
            ]},
        ]
        result = _graded_clear(messages, recent_window_tokens=3000,
                               residue_count=10, residue_tokens=MAX_TOOL_RESULT_TOKENS)
        assert result[-1] == messages[-1]  # 窗内原文,一字不动

    def test_far_band_short_result_kept_verbatim(self):
        # 占位符本身 ≈55 tokens:比它短的结果替换后一个 token 都不省,
        # 却毁掉一条确认/单行报错——短结果在任何带都原样保留
        short = "Error: File not found: test/sort.py"
        messages = _tool_history(8, result_text=short)
        result = _graded_clear(messages, recent_window_tokens=500,
                               residue_count=0, residue_tokens=MAX_TOOL_RESULT_TOKENS)
        assert result[2]["content"][0]["content"] == short
        assert "[Tool result cleared" not in str(result[2])

    def test_far_band_long_failure_embeds_hard_facts(self):
        # 状态在前契约:退出码从首行读,失败类型(traceback 异常行)从末行lift。
        # 两者都是难以重建的行动史,长结果被清时必须进入占位符
        failed = ("[exit code 1]\nTraceback (most recent call last):\n" + "x" * 4000
                  + "\nAssertionError: expected 3, got 4")
        messages = _tool_history(8, result_text=failed)
        result = _graded_clear(messages, recent_window_tokens=500,
                               residue_count=0, residue_tokens=MAX_TOOL_RESULT_TOKENS)
        rc = result[2]["content"][0]
        assert "exit code 1" in rc["content"]
        assert "AssertionError: expected 3, got 4" in rc["content"]
        assert estimate_tokens(rc["content"]) < 120
        assert rc["tool_use_id"] == "t0"

    def test_status_header_survives_head_tail_truncation(self):
        # 契约的核心收益:状态在首行,任何 head+tail 截断都自动保住它,
        # 无需特殊逻辑
        text = "[exit code 1]\n" + "x" * 20_000 + "\nfinal line"
        assert _head_tail_truncate(text, 300).startswith("[exit code 1]")

    def test_tool_error_line_is_the_fact(self):
        # 非 run_command 工具的失败以 Error: 开头:首行即事实,不再lift末行
        errored = "Error: File not found: " + "p" * 300 + "\n" + "y" * 4000
        messages = _tool_history(8, result_text=errored)
        result = _graded_clear(messages, recent_window_tokens=500,
                               residue_count=0, residue_tokens=MAX_TOOL_RESULT_TOKENS)
        content = result[2]["content"][0]["content"]
        assert "Error: File not found:" in content
        assert "yyyy" not in content

    def test_cleared_placeholder_survives_a_later_graded_clear(self):
        # 回归(P1):占位符 > 80 tokens、首行又不是状态头,下一轮压缩的远带再清一次
        # 会把第一次特意保留的退出码和异常类型全部抹掉。已清理的结果按前缀识别、原样放过
        # long last line → _hard_facts lifts it capped at 60 tokens → placeholder > 80
        failed = ("[exit code 1]\nTraceback (most recent call last):\n" + "x" * 4000
                  + "\nValueError: invalid literal for int() with base 10: "
                  + "'abc-def-ghi-jkl-mno-pqr-stu-vwx' while parsing the config header")
        messages = _tool_history(6)
        messages[2]["content"][0]["content"] = failed
        once = _graded_clear(messages, recent_window_tokens=500, residue_count=0, residue_tokens=MAX_TOOL_RESULT_TOKENS)
        placeholder = once[2]["content"][0]["content"]
        assert estimate_tokens(placeholder) > 80
        assert "exit code 1" in placeholder and "ValueError" in placeholder
        twice = _graded_clear(once, recent_window_tokens=500, residue_count=0, residue_tokens=MAX_TOOL_RESULT_TOKENS)
        assert twice[2]["content"][0]["content"] == placeholder

    def test_cleared_block_preserves_is_error_flag(self):
        messages = [
            {"role": "user", "content": "Start"},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t0", "is_error": True,
                 "content": "z" * 5000},
            ]},
            {"role": "assistant", "content": "noted"},
            {"role": "user", "content": "go on"},
        ]
        result = _graded_clear(messages, recent_window_tokens=10,
                               residue_count=0, residue_tokens=MAX_TOOL_RESULT_TOKENS)
        rc = result[1]["content"][0]
        assert rc["is_error"] is True
        assert "flagged as error" in rc["content"]

    def test_no_messages(self):
        assert _graded_clear([], 1000, 10, 3000) == []


class TestMechanicalFallback:
    def test_is_idempotent_on_stage1_placeholders(self):
        # 回归(P1):摘要失败后机械兜底再次处理已清过的消息——同一次压缩即可触发。
        # 占位符 > 80 tokens、首行格式已变,旧实现提取不到状态,退出码和异常类型全丢
        # long last line → _hard_facts lifts it capped at 60 tokens → placeholder > 80
        failed = ("[exit code 1]\nTraceback (most recent call last):\n" + "x" * 4000
                  + "\nValueError: invalid literal for int() with base 10: "
                  + "'abc-def-ghi-jkl-mno-pqr-stu-vwx' while parsing the config header")
        messages = _tool_history(6)
        messages[2]["content"][0]["content"] = failed          # U t0: far band
        stage1 = _graded_clear(messages, recent_window_tokens=3000, residue_count=0,
                               residue_tokens=MAX_TOOL_RESULT_TOKENS)
        placeholder = stage1[2]["content"][0]["content"]
        assert estimate_tokens(placeholder) > 80 and "exit code 1" in placeholder
        assert stage1[10] == messages[10]                      # U t4: inside the window, untouched
        stage3 = _mechanical_fallback(stage1)
        assert stage3[2]["content"][0]["content"] == placeholder   # facts survive, byte for byte
        assert "[Tool result cleared" in stage3[10]["content"][0]["content"]  # fresh long result still cleared

    def test_withheld_failure_notice_is_not_cleared_again(self):
        # 预算层的扣留通知同理:它携带真实退出码与末行,再清只会丢掉
        notice = ("[Output withheld: this turn's tool-output budget (30000 tokens) is exceeded. "
                  "The tool FAILED: exit code 1; AssertionError: assert 1 == 2. That is its real "
                  "outcome, not an effect of the withholding; only the output body is hidden. "
                  "Do not rerun a command with side effects just to see its output — to get the "
                  "full error, run it with fewer tools per turn or redirect its output to a file "
                  "and read the tail.]")
        assert estimate_tokens(notice) > 80
        block = {"type": "tool_result", "tool_use_id": "w", "content": notice, "is_error": True}
        assert _cleared_content(block) == notice

    def test_clears_all_tool_results_keeps_text(self):
        messages = [
            {"role": "user", "content": "Please fix"},
            {"role": "assistant", "content": "Thinking about the fix."},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "t1", "name": "run_command",
                 "input": {"command": "pytest"}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "x" * 10_000},
            ]},
        ]
        result = _mechanical_fallback(messages)
        assert result[0] == messages[0]
        assert result[1] == messages[1]
        assert result[2] == messages[2]
        rc = result[3]["content"][0]
        assert "[Tool result cleared" in rc["content"]
        assert rc["tool_use_id"] == "t1"

    def test_placeholder_is_small_regardless_of_original(self):
        big = "测" * 30_000  # ≈45K tokens
        messages = [{"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t9", "content": big},
        ]}]
        result = _mechanical_fallback(messages)
        placeholder = result[0]["content"][0]["content"]
        assert estimate_tokens(placeholder) < 100
        # 占位符不得无条件鼓励重跑(与 PATCH DISCIPLINE 的 no-repeat 冲突),
        # 应先指向后续消息与摘要
        assert "Only re-run" in placeholder

    def test_fallback_keeps_short_results(self):
        # 机械兜底同样保留短结果与失败事实,不是无差别清空
        messages = [{"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "a", "content": "OK (3 files)"},
            {"type": "tool_result", "tool_use_id": "b", "content": "[exit code 2]\n" + "y" * 5000},
        ]}]
        result = _mechanical_fallback(messages)
        blocks = result[0]["content"]
        assert blocks[0]["content"] == "OK (3 files)"
        assert "exit code 2" in blocks[1]["content"]


class TestRecentWindowStart:
    """THE single protected boundary — both stages key off it."""

    def test_small_window_keeps_tail(self):
        messages = _tool_history(10)
        idx = _recent_window_start(messages, 2000)
        assert 1 < idx < len(messages)
        assert estimate_messages_tokens(messages[idx:]) <= 2000 + estimate_messages_tokens([messages[idx]])

    def test_anchor_never_in_window(self):
        messages = _tool_history(4)
        assert _recent_window_start(messages, 1_000_000) >= 1

    def test_last_message_always_admitted(self):
        # 最后一条无论多大都入窗:它是手上的活,可负担性由轮内预算保证
        messages = _tool_history(4) + [{"role": "user", "content": "x" * 200_000}]
        assert _recent_window_start(messages, 20_000) == len(messages) - 1


class TestTailCut:
    """Stage-2 cut on the stage-1 window: snap BACK to the opening assistant."""

    def _with_big_page(self, page: str):
        return _tool_history(8) + [
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "p", "name": "read_file", "input": {"path": "big.py"}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "p", "content": page}]},
        ]

    def test_same_boundary_as_stage1_when_on_assistant(self):
        messages = _tool_history(10)
        rs = _recent_window_start(messages, 2000)
        assert _tail_cut(messages, rs, _PROTECTED_EXCHANGE_MAX_TOKENS) == rs
        assert messages[rs]["role"] == "assistant"

    def test_snaps_back_to_keep_tool_pair_whole(self):
        # 边界落在 user(tool_results) 上:向前 snap 会把刚纳入的消息推进摘要;
        # 向后退到开场的 assistant,tool_use/tool_result 对完整
        messages = _tool_history(10)
        rs_user = len(messages) - 1                      # a user(tool_result) message
        assert messages[rs_user]["role"] == "user"
        idx = _tail_cut(messages, rs_user, _PROTECTED_EXCHANGE_MAX_TOKENS)
        assert idx == rs_user - 1 and messages[idx]["role"] == "assistant"

    def test_oversized_last_message_still_protects_last_exchange(self):
        # 新鲜整页(> 窗口)是手上的活:最后一个完整回合仍逐字保护
        messages = self._with_big_page("x" * 100_000)   # ~25K tokens
        rs = _recent_window_start(messages, 20_000)     # forced: just the page
        idx = _tail_cut(messages, rs, _PROTECTED_EXCHANGE_MAX_TOKENS)
        assert idx == len(messages) - 2
        assert messages[idx]["role"] == "assistant"

    def test_budget_respecting_exchange_with_write_args_is_protected(self):
        # 回归(P1):同一轮写入 ~4K 参数、读回 ~29K 内容。结果合计 29,021 在
        # 30K 轮内预算之内;算上 tool_use 参数整个回合 33K > 32K。旧守卫按整个
        # 尾部核算,把它判成"上游失守"整回合进摘要——刚读回的原文消失。
        # 预算守住了,守卫必须按结果核算(与 apply_turn_budget 同一把尺)。
        args, page = "x" * 16_000, "x" * 116_084          # 4,000 / 29,021 tokens
        messages = _tool_history(8) + [
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "w", "name": "write_file",
                 "input": {"path": "new.py", "content": args}},
                {"type": "tool_use", "id": "p", "name": "read_file",
                 "input": {"path": "big.py"}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "w", "content": "ok"},
                {"type": "tool_result", "tool_use_id": "p", "content": page}]},
        ]
        rs = _recent_window_start(messages, 20_000)
        assert rs == len(messages) - 1                   # the page alone fills the window
        assert estimate_messages_tokens(messages[rs - 1:]) > _PROTECTED_EXCHANGE_MAX_TOKENS
        assert _tool_result_tokens(messages[rs - 1:]) == 29_022   # budget's measure: content only
        idx = _tail_cut(messages, rs, _PROTECTED_EXCHANGE_MAX_TOKENS)
        assert idx == rs - 1 and messages[idx]["role"] == "assistant"

    def test_overbound_tail_shortens_to_last_exchange(self):
        # 尾部跨多个回合且超界:先把更早的尾部让给摘要,最后一个完整回合仍逐字保留
        messages = _tool_history(8) + [
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "w", "name": "write_file",
                 "input": {"path": "new.py", "content": "x" * 100_000}}]},     # ~25K args
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "w", "content": "x" * 8_000}]},  # 2K
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "p", "name": "read_file", "input": {"path": "big.py"}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "p", "content": "x" * 40_000}]},  # 10K
        ]
        rs = _recent_window_start(messages, 20_000)
        assert rs == len(messages) - 3                   # boundary on the 2K result
        assert estimate_messages_tokens(messages[rs - 1:]) > _PROTECTED_EXCHANGE_MAX_TOKENS
        idx = _tail_cut(messages, rs, _PROTECTED_EXCHANGE_MAX_TOKENS)
        assert idx == len(messages) - 2                  # only the last exchange stays verbatim
        assert estimate_messages_tokens(messages[idx:]) <= _PROTECTED_EXCHANGE_MAX_TOKENS

    def test_unaffordable_exchange_is_not_protected(self):
        # 上游预算失守(结果本身 > 30K):保护它会把结果推出窗口被 API 拒绝,
        # 只能交给摘要
        messages = self._with_big_page("x" * 200_000)   # ~50K tokens
        rs = _recent_window_start(messages, 20_000)
        assert _tail_cut(messages, rs, _PROTECTED_EXCHANGE_MAX_TOKENS) == len(messages)

    def test_anchor_never_in_tail(self):
        messages = [{"role": "user", "content": "Start"},
                    {"role": "user", "content": "x"}]
        assert _tail_cut(messages, 1, _PROTECTED_EXCHANGE_MAX_TOKENS) == 1     # nothing to snap back to


# --- llm_compact_messages ---


class TestLlmCompactMessages:
    def test_empty_messages(self):
        result = llm_compact_messages([], FakeClient(), "model-id")
        assert result == []

    def test_within_budget_no_compaction(self):
        messages = [
            {"role": "user", "content": "short"},
            {"role": "assistant", "content": "reply"},
        ]
        result = llm_compact_messages(messages, FakeClient(), "model-id", max_tokens=100000)
        # No compaction needed, should pass through preprocessing only
        assert len(result) >= 2

    def test_llm_summary_replaces_old_messages(self):
        """When over budget, old messages should be replaced by a summary."""
        fake_summary = "- User asked to read main.py\n- Assistant read the file successfully"
        client = FakeClient(summary=fake_summary)

        messages = [{"role": "user", "content": "Start"}]
        for i in range(10):
            messages.append(
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": f"t{i}",
                            "name": "read_file",
                            "input": {"path": f"file{i}.py"},
                        }
                    ],
                }
            )
            messages.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": f"t{i}",
                            "content": "x" * 5000,
                        }
                    ],
                }
            )

        result = llm_compact_messages(messages, client, "model-id", max_tokens=3000)

        # First message is original user message, second is standalone summary
        assert result[0]["role"] == "user"
        assert "Start" in result[0].get("content", "")
        assert result[1]["role"] == "user"
        assert "Conversation Summary" in result[1]["content"]
        assert fake_summary in result[1]["content"]

        # Recent messages should be preserved intact
        assert len(result) < len(messages)

    def test_llm_summary_is_standalone_message(self):
        """Summary should be a standalone user message, not merged into first message."""
        fake_summary = "Summary here"
        client = FakeClient(summary=fake_summary)

        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Initial prompt"},
                ],
            }
        ]
        for i in range(8):
            messages.append(
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": f"t{i}",
                            "name": "read_file",
                            "input": {"path": f"f{i}.py"},
                        }
                    ],
                }
            )
            messages.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": f"t{i}",
                            "content": "y" * 5000,
                        }
                    ],
                }
            )

        result = llm_compact_messages(messages, client, "model-id", max_tokens=3000)

        # First message should be unchanged original
        assert isinstance(result[0]["content"], list)
        # Summary is a separate message
        assert result[1]["role"] == "user"
        assert "Conversation Summary" in result[1]["content"]

    def test_fallback_on_api_failure_returns_preprocessed(self):
        """When LLM call fails, should return preprocessed messages (no rule-based fallback)."""
        client = FailingClient()

        messages = [{"role": "user", "content": "Start"}]
        for i in range(10):
            messages.append(
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": f"t{i}",
                            "name": "read_file",
                            "input": {"path": f"file{i}.py"},
                        }
                    ],
                }
            )
            messages.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": f"t{i}",
                            "content": "x" * 5000,
                        }
                    ],
                }
            )

        result = llm_compact_messages(messages, client, "model-id", max_tokens=3000)
        # Should return preprocessed result — may be over budget but tool_results truncated
        assert len(result) > 0
        assert result[0]["role"] == "user"

    def test_maintains_alternation(self):
        """Result messages should have proper user/assistant alternation."""
        fake_summary = "Summary"
        client = FakeClient(summary=fake_summary)

        messages = [{"role": "user", "content": "Start"}]
        for i in range(8):
            messages.append(
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": f"t{i}",
                            "name": "write_file",
                            "input": {"path": f"f{i}.py", "content": "code"},
                        }
                    ],
                }
            )
            messages.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": f"t{i}",
                            "content": "OK",
                        }
                    ],
                }
            )

        result = llm_compact_messages(messages, client, "model-id", max_tokens=3000)

        for j in range(len(result)):
            expected = "user" if j % 2 == 0 else "assistant"
            assert result[j]["role"] == expected, (
                f"Message {j}: expected {expected}, got {result[j]['role']}"
            )

    def test_recent_messages_preserved(self):
        """Recent messages should be kept intact with original structure."""
        fake_summary = "Summary of old conversation"
        client = FakeClient(summary=fake_summary)

        messages = [{"role": "user", "content": "Start"}]
        for i in range(8):
            messages.append(
                {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": f"Step {i}"},
                        {
                            "type": "tool_use",
                            "id": f"t{i}",
                            "name": "read_file",
                            "input": {"path": f"file{i}.py"},
                        },
                    ],
                }
            )
            messages.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": f"t{i}",
                            "content": f"content_{i} " * 500,
                        }
                    ],
                }
            )

        result = llm_compact_messages(messages, client, "model-id", max_tokens=5000)

        # Last assistant should have original list structure
        last_assistant = [m for m in result if m["role"] == "assistant"][-1]
        assert isinstance(last_assistant["content"], list)
        assert any(b.get("type") == "tool_use" for b in last_assistant["content"])

    def test_llm_client_receives_correct_prompt(self):
        """Verify the LLM client gets the right system prompt and user message."""
        fake_summary = "Summary"
        client = FakeClient(summary=fake_summary)

        messages = [{"role": "user", "content": "Start"}]
        for i in range(10):
            messages.append(
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": f"t{i}",
                            "name": "read_file",
                            "input": {"path": f"f{i}.py"},
                        }
                    ],
                }
            )
            messages.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": f"t{i}",
                            "content": "data" * 500,
                        }
                    ],
                }
            )

        llm_compact_messages(messages, client, "test-model", max_tokens=3000)

        call_kwargs = client.messages.last_call
        assert call_kwargs is not None
        assert call_kwargs["model"] == "test-model"
        assert call_kwargs["system"] == COMPACT_SYSTEM_PROMPT
        # The user message should contain the serialized old conversation
        user_msg = call_kwargs["messages"][0]
        assert user_msg["role"] == "user"
        # 三段结构:任务(锚点)全量 → 待摘要区间 → 尾部全量(只作上下文)。
        # 三者恰好是结果里摘要两侧的证据集,摘要器据此判断重要性、保持一致
        content = user_msg["content"]
        i_task, i_old, i_tail = (content.index(h) for h in (_TASK_HEADER, _OLD_HEADER, _TAIL_HEADER))
        assert i_task < i_old < i_tail
        assert "[user]: Start" in content[i_task:i_old]                 # the task, whole
        assert f"f0.py" in content[i_old:i_tail]                         # old span is the subject
        assert "f9.py" in content[i_tail:] and _TAIL_OMITTED not in content  # newest exchange, whole

    def test_preserves_first_message(self):
        """First message should always be preserved."""
        fake_summary = "Summary"
        client = FakeClient(summary=fake_summary)

        messages = [{"role": "user", "content": "Important start"}]
        for i in range(8):
            messages.append(
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": f"t{i}",
                            "name": "run_command",
                            "input": {"command": f"echo {i}"},
                        }
                    ],
                }
            )
            messages.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": f"t{i}",
                            "content": "x" * 5000,
                        }
                    ],
                }
            )

        result = llm_compact_messages(messages, client, "model-id", max_tokens=3000)
        first = result[0]
        assert first["role"] == "user"
        assert "Important start" in first.get("content", "")

    def test_llm_result_over_budget_returns_preprocessed(self):
        """If LLM summary + recent messages still exceed budget, returns preprocessed result."""
        huge_summary = "x" * 100000
        client = FakeClient(summary=huge_summary)

        messages = [{"role": "user", "content": "Start"}]
        for i in range(8):
            messages.append(
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": f"t{i}",
                            "name": "read_file",
                            "input": {"path": f"f{i}.py"},
                        }
                    ],
                }
            )
            messages.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": f"t{i}",
                            "content": "data",
                        }
                    ],
                }
            )

        result = llm_compact_messages(messages, client, "model-id", max_tokens=3000)
        # Should return preprocessed messages — may be over budget
        assert len(result) > 0


class TestTwoStageCompaction:
    """Stage 1 clear -> stage 2 summarize (on miss) -> stage 3 fallback (on failure)."""

    def _history(self, rounds: int = 8):
        return _tool_history(rounds)

    def test_stage1_clear_alone_succeeds_when_within_target(self):
        """Tool-heavy history reduced below target by clearing — no LLM call."""
        client = FakeClient(summary="tiny summary")
        messages = _tool_history(20, result_text="测" * 12_000)  # ≈18K tokens each
        # total ≈360K; clearing lands at ~20K(窗)+30K(residue)≈50K
        result = llm_compact_messages(messages, client, "model-id", max_tokens=60_000)
        assert client.messages.last_call is None  # no LLM summarization ran
        # far band cleared to placeholders
        assert any("[Tool result cleared" in str(m.get("content")) for m in result)
        assert estimate_messages_tokens(result) <= 60_000

    def test_miss_target_triggers_summarize(self):
        """Stage 1 misses the target -> stage 2 structured summary runs."""
        client = FakeClient(summary="tiny summary")
        messages = self._history()
        result = llm_compact_messages(messages, client, "model-id", max_tokens=10)
        assert any("[Conversation Summary]" in str(m.get("content")) for m in result)
        assert client.messages.last_call["system"] == COMPACT_SYSTEM_PROMPT

    def test_stage2_keeps_fresh_full_page_verbatim(self):
        """读大文件→压缩→编辑:刚读入的整页必须逐字存活,只有旧历史进摘要。"""
        page = "x" * 100_000  # ~25K tokens
        messages = _tool_history(8) + [
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "p", "name": "read_file", "input": {"path": "big.py"}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "p", "content": page}]},
        ]
        result = llm_compact_messages(messages, FakeClient(summary="s"), "model-id", max_tokens=10)
        assert result[-1] == messages[-1]          # the fresh page, untouched
        assert result[-2]["role"] == "assistant"   # ...with its tool_use, paired
        assert "[Conversation Summary]" in result[1]["content"]
        assert len(result) == 5                    # msg0, summary, ack, tool_use, page
        # the 8 old rounds are gone into the summary, not left as blocks
        assert sum(m["role"] == "assistant" for m in result) == 2

    def test_stage2_keeps_budget_respecting_exchange_with_write_args(self):
        """P1:写 ~4K 参数 + 读回 ~29K 的回合在轮内预算内,压缩后必须逐字存活。"""
        args, page = "x" * 16_000, "x" * 116_084          # 4,000 / 29,021 tokens
        messages = _tool_history(8) + [
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "w", "name": "write_file",
                 "input": {"path": "new.py", "content": args}},
                {"type": "tool_use", "id": "p", "name": "read_file",
                 "input": {"path": "big.py"}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "w", "content": "ok"},
                {"type": "tool_result", "tool_use_id": "p", "content": page}]},
        ]
        assert estimate_messages_tokens(messages[-2:]) > _PROTECTED_EXCHANGE_MAX_TOKENS
        result = llm_compact_messages(messages, FakeClient(summary="s"), "model-id", max_tokens=10)
        assert result[-1] == messages[-1]          # the fresh page, untouched
        assert result[-2] == messages[-2]          # ...with both tool_uses, paired
        assert "[Conversation Summary]" in result[1]["content"]
        assert len(result) == 5                    # msg0, summary, ack, tool_uses, results

    def test_llm_failure_runs_mechanical_fallback(self):
        """Summarizer failure -> stage 3: all tool outputs cleared, text kept."""
        client = FailingClient()
        messages = self._history()
        result = llm_compact_messages(messages, client, "model-id", max_tokens=10)
        assert result[0]["role"] == "user"
        assert "Start" in result[0]["content"]
        for m in result:
            for block in (m.get("content") or []):
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    assert "[Tool result cleared" in block["content"]


def _status_error(code: int) -> anthropic.APIStatusError:
    return anthropic.APIStatusError(
        f"status {code}", response=Mock(status_code=code, headers={}, request=Mock()), body=None)


def _is_mechanical_fallback(result: list[dict]) -> bool:
    """Stage 3 shape: no summary message, old text kept, results cleared."""
    assert not any("[Conversation Summary]" in str(m.get("content")) for m in result)
    assert len(result) > 5 and "Start" in result[0]["content"]
    return True


class TestSummaryAcceptance:
    """The summarizer follows the agent loop's request policy, and a summary
    is accepted only if it has a non-empty body and was not left cut —
    otherwise the existing evidence stays (mechanical fallback)."""

    @pytest.fixture(autouse=True)
    def _no_sleep(self, monkeypatch):
        monkeypatch.setattr(compact_module.time, "sleep", lambda s: None)

    def _history(self):
        return _tool_history(8)

    def test_empty_summary_is_rejected_and_history_kept(self):
        # 回归(P1):摘要服务返回空文本,旧代码仍生成只有 [Conversation Summary]
        # 标题的消息替换旧历史
        for empty in ("", "   \n\t"):
            result = llm_compact_messages(self._history(), FakeClient(summary=empty), "model-id", max_tokens=10)
            assert _is_mechanical_fallback(result)
            assert len(result) == len(self._history())

    def test_truncated_summary_is_continued_and_assembled(self):
        # 主循环策略:max_tokens 截断不丢弃——保留部分输出、升档、续写
        client = ScriptedClient(
            FakeResponse("Part 1.", stop_reason="max_tokens"),
            FakeResponse(" Part 2.", stop_reason="end_turn"),
        )
        result = llm_compact_messages(self._history(), client, "model-id", max_tokens=10)
        assert result[1]["content"] == "[Conversation Summary]\nPart 1. Part 2."
        assert len(client.messages.calls) == 2
        second = client.messages.calls[1]
        assert second["max_tokens"] == 2 * SUMMARY_MAX_TOKENS  # escalated once
        assert second["messages"][-2] == {"role": "assistant", "content": "Part 1."}
        assert second["messages"][-1]["role"] == "user" and "Continue the summary" in second["messages"][-1]["content"]
        assert client.messages.calls[0]["max_tokens"] == SUMMARY_MAX_TOKENS

    def test_still_cut_after_recovery_is_rejected(self):
        # 1 initial + 1 escalated continuation + MAX_RECOVERY_RETRIES further, then give up
        cut = FakeResponse("more", stop_reason="max_tokens")
        client = ScriptedClient(*([cut] * (2 + MAX_RECOVERY_RETRIES)))
        result = llm_compact_messages(self._history(), client, "model-id", max_tokens=10)
        assert _is_mechanical_fallback(result)
        assert len(client.messages.calls) == 2 + MAX_RECOVERY_RETRIES

    def test_cut_before_any_text_is_rejected_without_continuing(self):
        # 没有正文就无从续写:直接拒绝,不多打一次请求
        client = ScriptedClient(FakeResponse("", stop_reason="max_tokens"))
        result = llm_compact_messages(self._history(), client, "model-id", max_tokens=10)
        assert _is_mechanical_fallback(result)
        assert len(client.messages.calls) == 1

    def test_truncated_continuation_is_rejected_even_with_text(self):
        # 续写本身又被截断:有文字也不算完整
        client = ScriptedClient(
            FakeResponse("Part 1.", stop_reason="max_tokens"),
            FakeResponse(" Part 2.", stop_reason="max_tokens"),
        )
        result = llm_compact_messages(self._history(), client, "model-id", max_tokens=10)
        assert _is_mechanical_fallback(result)

    def test_transient_error_is_retried_then_succeeds(self):
        # 主循环策略:429/503/529 与连接错误指数退避重试
        client = ScriptedClient(_status_error(429), FakeResponse("good summary"))
        result = llm_compact_messages(self._history(), client, "model-id", max_tokens=10)
        assert "[Conversation Summary]\ngood summary" == result[1]["content"]
        assert len(client.messages.calls) == 2

    def test_connection_error_is_retried(self):
        client = ScriptedClient(anthropic.APIConnectionError(request=Mock()), FakeResponse("ok"))
        result = llm_compact_messages(self._history(), client, "model-id", max_tokens=10)
        assert "ok" in result[1]["content"] and len(client.messages.calls) == 2

    def test_transient_error_exhausts_retries_then_falls_back(self):
        client = ScriptedClient(_status_error(503))
        result = llm_compact_messages(self._history(), client, "model-id", max_tokens=10)
        assert _is_mechanical_fallback(result)
        assert len(client.messages.calls) == MAX_API_RETRIES

    def test_non_transient_error_is_not_retried(self):
        # 400 等非瞬时错误与未知异常:立即兜底,不重试
        for err in (_status_error(400), RuntimeError("boom")):
            client = ScriptedClient(err)
            result = llm_compact_messages(self._history(), client, "model-id", max_tokens=10)
            assert _is_mechanical_fallback(result)
            assert len(client.messages.calls) == 1

    # ── context-window rejection: task and subject stay whole, only the tail yields ──

    @staticmethod
    def _too_long():
        return anthropic.APIStatusError(
            "prompt is too long: 131500 tokens > 131072 maximum",
            response=Mock(status_code=400, headers={}, request=Mock()), body=None)

    def _with_marker_tail(self):
        """8 old rounds + a fresh ~10K exchange whose last words are a correction."""
        return _tool_history(8) + [
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "p", "name": "read_file", "input": {"path": "big.py"}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "p",
                 "content": "HEAD OF PAGE " + "x" * 40_000 + " LATEST CORRECTION: use approach B"}]},
        ]

    def test_request_carries_task_and_tail_whole(self):
        # 锚点(用户目标)与尾部(最新纠正)都在请求里,old_text 仍是唯一的摘要对象
        client = ScriptedClient(FakeResponse("s"))
        messages = [{"role": "user", "content": "TASK GOAL: fix login"}] + self._with_marker_tail()[1:]
        llm_compact_messages(messages, client, "model-id", max_tokens=10)
        content = client.messages.calls[0]["messages"][0]["content"]
        i_task, i_old, i_tail = (content.index(h) for h in (_TASK_HEADER, _OLD_HEADER, _TAIL_HEADER))
        assert "TASK GOAL: fix login" in content[i_task:i_old]
        assert "f0.py" in content[i_old:i_tail]
        assert "LATEST CORRECTION: use approach B" in content[i_tail:]
        assert _TAIL_OMITTED not in content and _TAIL_NONE not in content

    def test_rejected_request_halves_tail_then_retries(self):
        # 全量被拒 → API 是"超限"的唯一裁判 → 尾部减半重发;任务与 old_text 逐字不动
        client = ScriptedClient(self._too_long(), FakeResponse("s"))
        llm_compact_messages(self._with_marker_tail(), client, "model-id", max_tokens=10)
        assert len(client.messages.calls) == 2
        c1 = client.messages.calls[0]["messages"][0]["content"]
        c2 = client.messages.calls[1]["messages"][0]["content"]
        assert c2[:c2.index(_TAIL_HEADER)] == c1[:c1.index(_TAIL_HEADER)]
        assert estimate_tokens(c2) < estimate_tokens(c1)
        assert _TAIL_HEADER in c2 and _TAIL_OMITTED not in c2
        assert "LATEST CORRECTION" in c2[c2.index(_TAIL_HEADER):]   # head+tail keeps the tail's end

    def test_second_rejection_omits_tail_third_gives_up(self):
        client = ScriptedClient(*([self._too_long()] * 3))
        result = llm_compact_messages(self._with_marker_tail(), client, "model-id", max_tokens=10)
        assert _is_mechanical_fallback(result)
        assert len(client.messages.calls) == 3
        c2 = client.messages.calls[1]["messages"][0]["content"]
        c3 = client.messages.calls[2]["messages"][0]["content"]
        assert _TAIL_HEADER in c2                                   # 1: halved
        assert _TAIL_OMITTED in c3 and _TAIL_HEADER not in c3       # 2: omitted
        assert c3[:c3.index(_TAIL_OMITTED)] == c2[:c2.index(_TAIL_HEADER)]   # task + old never touched

    def test_plain_400_is_not_treated_as_overflow(self):
        client = ScriptedClient(_status_error(400))                 # message lacks "too long"
        result = llm_compact_messages(self._with_marker_tail(), client, "model-id", max_tokens=10)
        assert _is_mechanical_fallback(result) and len(client.messages.calls) == 1

    def test_no_tail_to_trim_propagates_at_once(self):
        # 结果本身超预算 → 整段进摘要、没有尾部 → 拒绝直接上抛,不做无意义重试;
        # 请求里写的是"没有逐字保留的消息",不是"超限省略"
        client = ScriptedClient(self._too_long())
        messages = _tool_history(8) + [
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "p", "name": "read_file", "input": {"path": "big.py"}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "p", "content": "x" * 200_000}]},   # 50K results
        ]
        result = llm_compact_messages(messages, client, "model-id", max_tokens=10)
        assert _is_mechanical_fallback(result) and len(client.messages.calls) == 1
        content = client.messages.calls[0]["messages"][0]["content"]
        assert _TAIL_NONE in content and _TAIL_OMITTED not in content and _TAIL_HEADER not in content


@pytest.mark.parametrize("first_message, system_prompt, summary_index, summary_header", [
    ("Start", COMPACT_SYSTEM_PROMPT, 1, "[Conversation Summary]"),
])
def test_repl_compact_uses_configured_client(
    monkeypatch, first_message, system_prompt, summary_index, summary_header
):
    from src import cli

    client = FakeClient(summary="Summary from the CLI client")
    messages = [{"role": "user", "content": first_message}]
    for i in range(3):
        messages.extend([
            {"role": "assistant", "content": "x" * 1000 if i == 0 else "Short reply"},
            {"role": "user", "content": "Continue"},
        ])

    monkeypatch.setattr(cli.sys, "argv", ["penguin", "--api-key", "test-key", "--resume", "test"])
    monkeypatch.setattr(cli, "Anthropic", lambda **kwargs: client)
    monkeypatch.setattr(cli, "register_delegate_tool", lambda client: None)
    monkeypatch.setattr(cli, "load_session", lambda session_id: (messages, "saved-model", {}))
    monkeypatch.setattr(cli._al, "MODEL_ID", "initial-model")
    monkeypatch.setattr(cli, "usage_stats", dict(cli.usage_stats))
    monkeypatch.setattr("src.compact.MAX_CONTEXT_TOKENS", 150)
    replies = iter(["/model compact-model", "/compact", "quit"])
    monkeypatch.setattr(cli, "pt_prompt", lambda *args, **kwargs: next(replies))

    cli.main()

    assert client.messages.last_call["model"] == "compact-model"
    assert client.messages.last_call["system"] == system_prompt
    assert messages[summary_index]["content"] == f"{summary_header}\nSummary from the CLI client"


# --- trim_messages (preprocessing-only) ---


class TestTrimMessages:
    def test_no_trimming_needed(self):
        messages = [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi"},
        ]
        assert trim_messages(messages) == messages

    def test_preserves_first_message(self):
        messages = [{"role": "user", "content": "Start"}]
        for i in range(10):
            messages.append(
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": f"t{i}",
                            "name": "run_command",
                            "input": {"command": f"echo {i}"},
                        }
                    ],
                }
            )
            messages.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": f"t{i}",
                            "content": "x" * 5000,
                        }
                    ],
                }
            )

        result = trim_messages(messages, max_tokens=3000)
        assert result[0] == messages[0]

    def test_over_budget_returns_preprocessed(self):
        """When over budget, trim_messages returns preprocessed result
        (it does not do LLM compaction or rule-based trimming)."""
        messages = [{"role": "user", "content": "Start"}]
        for i in range(10):
            messages.append(
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": f"t{i}",
                            "name": "read_file",
                            "input": {"path": f"file{i}.py"},
                        }
                    ],
                }
            )
            messages.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": f"t{i}",
                            "content": "x" * 20000,
                        }
                    ],
                }
            )

        result = trim_messages(messages, max_tokens=3000)
        # Should return preprocessed result even if over budget
        assert len(result) > 0
        # Large tool_results should have been truncated via head+tail
        for msg in result:
            if isinstance(msg.get("content"), list):
                for block in msg["content"]:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        rc = block.get("content", "")
                        assert "Truncated" in rc


class TestDerivedRatios:
    """Window measures are ratios of MAX_CONTEXT_TOKENS; the derived values must
    reproduce the calibrated absolutes and keep the budget/guard invariant."""

    def test_derived_values_match_calibrated_absolutes(self):
        assert RECENT_WINDOW_TOKENS == 20_000
        assert CLEAR_TARGET_TOKENS == 80_000
        assert SUMMARY_TARGET_TOKENS == 40_000
        assert CLEAR_RESIDUE_COUNT == 10
        assert _PROTECTED_EXCHANGE_MAX_TOKENS == 32_000
        assert MAX_TURN_RESULT_TOKENS == 30_000

    def test_turn_budget_never_exceeds_protected_tail_bound(self):
        # 0.30·C ≤ 0.40·C − S − M: a whole budget of tool RESULTS fits inside
        # the tail bound (with ~2K of room).  Note the two measure different
        # things — the budget counts results, the bound counts a whole tail
        # including tool_use args — so "the guard protects what the budget
        # admits" is enforced by _tail_cut measuring results against the
        # budget (TestTailCut), not by this comparison alone.
        assert MAX_TURN_RESULT_TOKENS <= _PROTECTED_EXCHANGE_MAX_TOKENS

    def test_floor_structure_preserved(self):
        # recent window + residue band = 50% floor → escalation ⟺ text > 30%
        assert RECENT_WINDOW_TOKENS + CLEAR_RESIDUE_COUNT * MAX_TOOL_RESULT_TOKENS \
            == int(MAX_CONTEXT_TOKENS * 0.50)


class TestApplyTurnBudget:
    """Per-turn result budget: backpressure, not truncation."""

    def _calls(self, *names):
        return [{"name": n, "id": f"t{i}"} for i, n in enumerate(names)]

    def _results(self, *contents):
        return [{"type": "tool_result", "tool_use_id": f"t{i}", "content": c}
                for i, c in enumerate(contents)]

    def test_within_budget_untouched(self):
        calls, results = self._calls("run_command", "run_command"), self._results("a" * 100, "b" * 100)
        assert apply_turn_budget(calls, results) == results

    def test_batch_overflow_first_fit_then_withheld(self):
        big = "x" * 40_000  # 10K tokens each; 3 of them = 30K, 4th overflows
        calls = self._calls(*["run_command"] * 4)
        results = self._results(big, big, big, big)
        out = apply_turn_budget(calls, results)
        assert out[0]["content"] == big and out[2]["content"] == big  # first-fit kept
        assert out[3].get("is_error") is True
        assert "fewer tools per turn" in out[3]["content"]
        assert "ran successfully" in out[3]["content"]  # tool itself was fine
        assert "not shown" in out[3]["content"]         # ...but distinguish from failure
        assert "FAILED" not in out[3]["content"]
        assert estimate_tokens(out[3]["content"]) < 80

    def test_withheld_failure_keeps_real_exit_status(self):
        # 回归(P1):第一项读取几乎耗尽轮内预算,第二项命令返回 [exit code 1]。
        # 旧文案一律写 "The tool ran successfully ... retry this one" —— 真实失败
        # 被改写成成功;若命令已有部分副作用,照做会重复执行。扣留正文时必须
        # 保留真实退出状态,并区分"执行失败"与"结果未展示"。
        page = "[Showing lines 1-2000 of 1832 total]\n" + "c" * 100_000      # ~25K
        failed_cmd = ("[exit code 1]\n" + "y" * 40_000
                      + "\n AssertionError: assert 1 == 2")                  # 10K, over the rest
        calls = self._calls("read_file", "run_command")
        results = self._results(page, failed_cmd)
        out = apply_turn_budget(calls, results)
        assert out[0]["content"] == page                  # the read kept whole
        notice = out[1]["content"]
        assert out[1].get("is_error") is True
        assert "exit code 1" in notice                    # real status survives
        assert "AssertionError: assert 1 == 2" in notice  # ...and the failure line
        assert "FAILED" in notice
        assert "ran successfully" not in notice           # never rewritten as success
        assert "side effects" in notice                   # rerun warning, not a blind retry
        assert "yyyy" not in notice                       # body really withheld
        assert estimate_tokens(notice) < 200

    def test_sole_call_truncation_keeps_status_line(self):
        # 单调用截断是 head+tail:首行状态契约保证退出码存活
        failed_cmd = "[exit code 1]\n" + "y" * 200_000
        calls, results = self._calls("run_command"), self._results(failed_cmd)
        out = apply_turn_budget(calls, results)
        assert out[0]["content"].startswith("[exit code 1]")

    def test_read_file_overflow_advises_smaller_limit(self):
        # 单页 100KB ≈ 25K 装得下;两页同批才溢出 → 第二页被扣留,建议的 limit 按
        # **剩余**预算折算(≈5K/25K × 2000 行),不是按整份预算算出一个比原页还大的数
        page = "[Showing lines 1-2000 of 1832 total]\n" + "c" * 100_000
        calls, results = self._calls("read_file", "read_file"), self._results(page, page)
        out = apply_turn_budget(calls, results)
        assert out[0]["content"] == page            # first-fit: page one kept whole
        assert out[1].get("is_error") is True
        m = re.search(r"limit <= (\d+)", out[1]["content"])
        assert m and 0 < int(m.group(1)) < 1832     # a real reduction
        assert "1832 lines" in out[1]["content"]
        assert "cccc" not in out[1]["content"]      # nothing leaked into context

    def test_read_file_advice_without_a_fitting_line_count_says_alone(self):
        # 剩余预算连一行都装不下(页本身就是单行长行):不再给 floor 兜出来的
        # "limit <= 50" 死胡同,而是明说"单独重读"
        long_line = "[Showing lines 1-1 of 1 total]\n[chars 0-18000 of 25001 in this range]\n" + "汉" * 18_000
        page = "[Showing lines 1-2000 of 2000 total]\n" + "c" * 100_000
        calls, results = self._calls("read_file", "read_file"), self._results(page, long_line)
        out = apply_turn_budget(calls, results)
        assert out[0]["content"] == page
        assert "limit <=" not in out[1]["content"]
        assert "retry this one alone" in out[1]["content"]

    def test_sole_non_paging_call_is_truncated_not_withheld(self):
        huge = "y" * 200_000  # 50K tokens, delegate-like, no limit interface
        calls, results = self._calls("delegate"), self._results(huge)
        out = apply_turn_budget(calls, results)
        assert "is_error" not in out[0]
        assert "budget exceeded; result truncated" in out[0]["content"]
        assert estimate_tokens(out[0]["content"]) <= MAX_TURN_RESULT_TOKENS

    def test_small_result_after_withheld_one_still_fits(self):
        big = "x" * 40_000  # 10K
        calls = self._calls("read_file", "read_file", "read_file", "run_command")
        results = self._results(big, big, "x" * 60_000, "ok")  # 3rd (15K) > remaining 10K
        out = apply_turn_budget(calls, results)
        assert out[2].get("is_error") is True
        assert out[3]["content"] == "ok"  # remaining budget not zeroed by a withhold

    def test_order_follows_tool_use_not_size(self):
        big, small = "x" * 40_000, "s"
        calls = self._calls("run_command", "run_command")
        results = self._results(big, small)  # first big alone < 30K
        out = apply_turn_budget(calls, results)
        assert out[0]["content"] == big and out[1]["content"] == small


class TestReactiveCompact:
    """Last-resort trim must leave a history the API accepts: user-first, and
    every tool_result answered by a tool_use that is still in the history."""

    @staticmethod
    def _three_turns():
        """原始任务 + 三对工具调用与结果(finding 的输入)"""
        msgs = [{"role": "user", "content": "original task"}]
        for i in range(3):
            msgs.append({"role": "assistant", "content": [
                {"type": "tool_use", "id": f"t{i}", "name": "read_file", "input": {"path": f"f{i}"}}]})
            msgs.append({"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": f"t{i}", "content": "ok"}]})
        return msgs

    @staticmethod
    def _assert_pairs_closed(messages):
        """协议不变量:首条是 user 且不携带 tool_result(没有前驱可配对);
        其后每个 tool_result 的 id 都在其紧邻的前一条 assistant 里"""
        assert messages[0]["role"] == "user"
        assert next(_iter_tool_results(messages[0]), None) is None, "orphan tool_result in the first message"
        for prev, msg in zip(messages, messages[1:]):
            for block, _, _ in _iter_tool_results(msg):
                ids = {b["id"] for b in prev.get("content", []) if isinstance(b, dict) and b.get("type") == "tool_use"}
                assert block["tool_use_id"] in ids, f"orphan tool_result {block['tool_use_id']}"

    def test_finding_history_keeps_task_and_closes_pairs(self):
        # 旧实现:按条数裁 5 条 → 首条是没有对应调用的 tool_result,原始任务消失;
        # 主循环原样重发 → 长度错误变成消息协议错误
        out = reactive_compact(self._three_turns(), keep_recent=5)
        assert out[0]["content"] == "original task"
        assert out[1]["role"] == "assistant"
        self._assert_pairs_closed(out)
        assert len(out) == 5                           # anchor + 2 whole turns (the partial one is dropped)

    def test_pairing_holds_for_every_cut(self):
        hist = [{"role": "user", "content": "task"}]
        for i in range(8):
            hist.append({"role": "assistant", "content": [
                {"type": "tool_use", "id": f"a{i}", "name": "read_file", "input": {"path": f"f{i}"}},
                {"type": "tool_use", "id": f"b{i}", "name": "run_command", "input": {"command": "ls"}}]})
            hist.append({"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": f"a{i}", "content": "x" * 50},
                {"type": "tool_result", "tool_use_id": f"b{i}", "content": "y" * 50}]})
        for keep in range(1, len(hist)):
            out = reactive_compact(hist, keep_recent=keep)
            assert out[0]["content"] == "task"
            assert len(out) <= 1 + keep                # anchor + at most `keep` messages
            self._assert_pairs_closed(out)

    def test_cut_on_assistant_keeps_whole_turn(self):
        # 切点落在 assistant 上:本来就是完整回合开头,原样保留
        hist = self._three_turns() + [
            {"role": "assistant", "content": "done"},
            {"role": "user", "content": "next task"},
        ]                                                   # 9 messages; keep 4 → cut at index 5 = assistant t2
        out = reactive_compact(hist, keep_recent=4)
        assert out == [hist[0]] + hist[5:]

    def test_cut_on_plain_user_message(self):
        # 切点落在纯文本 user(新任务)上:不是孤儿,不必推进;锚点在前,两个 user 相邻
        # 与主动压缩路径 [msg0, summary(user), ack, ...] 同一形态,API 会合并
        hist = self._three_turns() + [
            {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
            {"role": "user", "content": "next task"},
            {"role": "assistant", "content": [{"type": "text", "text": "ok"}]},
        ]                                                   # 10; keep 2 → cut at index 8 = plain user
        out = reactive_compact(hist, keep_recent=2)
        assert out == [hist[0]] + hist[8:]

    def test_short_history_untouched(self):
        hist = self._three_turns()
        assert reactive_compact(hist, keep_recent=7) is hist
        assert reactive_compact(hist, keep_recent=10) is hist

