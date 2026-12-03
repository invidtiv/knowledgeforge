from __future__ import annotations

from knowledgeforge.ingestion.chunker import (
    count_tokens,
    split_by_tokens_with_lines,
    _get_tokenizer,
)


def test_words_tokenizer_uses_local_fallback() -> None:
    assert _get_tokenizer("words") is None
    assert count_tokens("alpha beta gamma", "words") == 3


def test_word_fallback_splits_without_remote_tokenizer() -> None:
    chunks = split_by_tokens_with_lines(
        "one two three\nfour five six\nseven eight nine",
        max_size=4,
        overlap=1,
        tokenizer_model="words",
    )

    assert [chunk.text for chunk in chunks] == [
        "one two three",
        "four five six",
        "seven eight nine",
    ]
    assert [chunk.start_line for chunk in chunks] == [1, 2, 3]
