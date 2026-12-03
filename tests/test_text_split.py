import random
import re

import pytest

from murf_mcp.text_split import PAUSE_TAG, has_speech, split_text


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", text)


def test_short_text_is_one_chunk():
    assert split_text("  Hello world.  ", 100) == ["Hello world."]


def test_empty_text_gives_no_chunks():
    assert split_text("   \n ", 10) == []


def test_invalid_limit():
    with pytest.raises(ValueError):
        split_text("abc", 0)


def test_prefers_paragraphs_then_sentences():
    text = "First paragraph here.\n\nSecond paragraph. It has two sentences."
    assert split_text(text, 30) == [
        "First paragraph here.",
        "Second paragraph.",
        "It has two sentences.",
    ]


def test_sentences_are_packed_greedily():
    text = "One. Two. Three. Four."
    assert split_text(text, 10) == ["One. Two.", "Three.", "Four."]


@pytest.mark.parametrize(
    "text",
    [
        "Dr. Smith met Mrs. Jones at 10:30 to discuss version 3.5 and 1,000 users.",
        "See example.com e.g. for details, J. K. Rowling wrote it.",
    ],
)
def test_abbreviations_numbers_and_initials_do_not_end_sentences(text):
    chunks = split_text(text + " Second sentence is here.", len(text) + 5)
    assert chunks[0] == text


def test_clauses_used_when_a_sentence_is_too_long():
    text = "alpha beta gamma, delta epsilon zeta; eta theta iota"
    assert split_text(text, 20) == ["alpha beta gamma,", "delta epsilon zeta;", "eta theta iota"]


def test_hindi_danda_is_a_sentence_boundary():
    text = "यह पहला वाक्य है। यह दूसरा वाक्य है। यह तीसरा है।"
    chunks = split_text(text, 20)
    assert chunks == ["यह पहला वाक्य है।", "यह दूसरा वाक्य है।", "यह तीसरा है।"]


def test_cjk_sentences_split_without_spaces():
    text = "今天天气很好。我们去公园吧！你觉得怎么样？"
    assert split_text(text, 8) == ["今天天气很好。", "我们去公园吧！", "你觉得怎么样？"]


def test_pause_tags_are_never_split():
    text = "word " * 10 + "[pause 1.5s]" + " more" * 10
    for limit in range(5, 40):
        for chunk in split_text(text, limit):
            assert chunk.count("[") == chunk.count("]")


def test_hard_split_keeps_oversized_tag_whole():
    chunks = split_text("x" * 5 + "[pause 0.5s]" + "y" * 5, 6)
    assert any("[pause 0.5s]" in chunk for chunk in chunks)


def test_has_speech():
    assert has_speech("Hello [pause 1s]")
    assert has_speech("नमस्ते")
    assert not has_speech("[pause 1s] ... !")


_ALPHABET = list("abcdefghij") + list("नमस्ते") + list("你好世界") + [" ", " ", " ", "\n"] + list(".,!?;:।。，") + ["[pause 0.5s]", "Dr.", "3.5", "\n\n"]


def test_random_text_invariants():
    for seed in range(200):
        _check_random_text(random.Random(seed))


def _check_random_text(rng: random.Random) -> None:
    text = "".join(rng.choice(_ALPHABET) for _ in range(rng.randint(0, 400)))
    limit = rng.randint(12, 120)
    chunks = split_text(text, limit)
    tags_in = PAUSE_TAG.findall(text)

    # No text lost or reordered (whitespace between chunks may change).
    assert _squash("".join(chunks)) == _squash(text)
    # Pause tags survive intact.
    assert [t for c in chunks for t in PAUSE_TAG.findall(c)] == tags_in
    for chunk in chunks:
        assert chunk == chunk.strip() and chunk
        # Only a chunk made of a single oversized tag may exceed the limit.
        if len(chunk) > limit:
            assert PAUSE_TAG.search(chunk) and len(chunk) <= limit + len("[pause 0.5s]")


def test_long_punctuation_runs_split_in_linear_time():
    import time

    for text in ("." * 100_000 + "x", "!" * 100_000 + "a", "." + ")" * 100_000 + "x"):
        started = time.perf_counter()
        chunks = split_text(text)
        assert time.perf_counter() - started < 1.0
        assert "".join(chunks) == text
