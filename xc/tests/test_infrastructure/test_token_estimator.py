"""Compare display estimates, message framing and serialized gateway budgets."""

from __future__ import annotations

import json
import re
from copy import deepcopy

import pytest
from xcagi_core import context_tokens

from app.infrastructure.llm.token_estimator import (
    estimate_context_tokens,
    estimate_messages_tokens,
    estimate_tokens,
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (None, 0),
        ("", 0),
        ("   \n\t  ", 0),
        ("！？。，！？", 0),
        ("1234567890", 0),
        ("你好世界", 6),
        ("你", 1),
        ("hello world", 2),
        ("hello", 1),
        ("你好 world", 4),
        ("你好，world！", 4),
        ("你" * 1000 + " word" * 1000, 2800),
        ("Hello WORLD", 2),
        ("test", 1),
    ],
)
def test_text_and_request_estimates(text: str | None, expected: int) -> None:
    result = estimate_tokens(text)
    assert type(result) is int and result == expected
    if text is not None:
        assert context_tokens(text) == max(expected, (len(text.encode()) + 3) // 4)


@pytest.mark.parametrize("text", ["中" * 500, "1234" * 500, "ok", "😀"])
def test_messages_include_framing_and_serialized_fields(text: str) -> None:
    from langchain_core.messages import convert_to_messages
    from langchain_core.messages.utils import count_tokens_approximately

    rows = [
        {"role": "user", "content": text},
        {"role": "assistant", "content": "", "name": "agent"},
    ]
    size = len(json.dumps(rows, ensure_ascii=False).encode())
    expected = max(
        int(count_tokens_approximately(convert_to_messages(rows))),
        estimate_messages_tokens(rows),
        (size + 3) // 4,
    )
    assert estimate_context_tokens(rows) == expected + 4 * len(rows) + 3


def test_bad_wire_unicode_cannot_be_silently_discounted():
    with pytest.raises(UnicodeEncodeError):
        context_tokens("中文" * 2048 + "\ud800")


@pytest.mark.parametrize(
    ("messages", "expected"),
    [
        (None, 0),
        ([], 0),
        ([{"role": "user", "content": "你好世界"}], 6),
        (
            [
                {"role": "system", "content": "你好"},
                {"role": "user", "content": "hello"},
                {"role": "assistant", "content": "世界"},
            ],
            7,
        ),
        (
            [
                {"role": "user", "content": "你好"},
                "not a dict",
                None,
                42,
                {"role": "assistant", "content": "世界"},
            ],
            6,
        ),
        ([{"role": "user", "content": "你好"}, {"role": "system"}, {"content": "世界"}], 6),
        ([{"role": "user", "content": "你好"}, {"role": "system", "content": None}], 3),
        ([{"role": "user", "content": ["hello", "world"]}], 2),
        ([{"role": "user", "content": ""}, {"role": "assistant", "content": ""}], 0),
        ([{"role": "user", "content": "hi"}], 1),
        ([{"content": "你"}, {"content": "好"}], 2),  # Truncate per message.
    ],
)
def test_message_estimates_preserve_input(messages, expected: int) -> None:
    original = deepcopy(messages)
    result = estimate_messages_tokens(messages)
    assert type(result) is int and result == expected
    assert messages == original


@pytest.mark.parametrize(
    "text",
    [
        "\u4dff\u4e00\u9fff\ua000𠀀😀",
        "中" * 2047,
        "中" * 2048,
        "中" * 2049,
        "中" * 2047 + "ABC" + "文" * 2049,
        "中A" * 3000,
        "😀A𠀀中" * 3000,
        "A" * 64 + "中" * 10000,
        "中" * 64 + "中A" * 3000,
        "采购订单库存盘点，产品编号 ABC123；" * 5000,
        "word " * 20000,
        "A" * 2047,
        "A" * 2048,
        "A" * 2049,
        " " * 2047 + "AB",
        " " * 2047 + "AéB",
        " " * 2047 + "éAB",
        " " * 2047 + "A中B",
        " " * 2047 + "A0B",
        " " * 2047 + "A_B",
        "word " * 200000,
        "A " * 500000,
        "word" * 3000,
    ],
)
def test_long_token_estimate_matches_original_codepoint_contract(text: str) -> None:
    expected = int(
        len(re.findall(r"[\u4e00-\u9fff]", text)) * 1.5 + len(re.findall(r"[a-zA-Z]+", text)) * 1.3
    )
    assert estimate_tokens(text) == expected
    assert context_tokens(text) == max(expected, (len(text.encode()) + 3) // 4)
    assert estimate_messages_tokens([{"content": text}]) == expected
