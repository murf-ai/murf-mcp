import random
import re
import unicodedata


from murf_mcp.subtitles import (
    Cue,
    Word,
    build_cues,
    clean_words,
    estimate_words,
    finalize,
    join_tokens,
    to_srt,
    to_vtt,
    tokenize,
)


def words_from(text: str, step: int = 300, gap: int = 0):
    return [Word(t, i * (step + gap), i * (step + gap) + step) for i, t in enumerate(tokenize(text))]


def _width(line: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in line)


# ----------------------------------------------------------------------------- tokens


def test_tokenize_latin_and_hindi_by_spaces():
    assert tokenize("Hello,  world!") == ["Hello,", "world!"]
    assert tokenize("नमस्ते दुनिया।") == ["नमस्ते", "दुनिया।"]


def test_tokenize_cjk_per_character_with_punctuation_attached():
    assert tokenize("你好，世界。") == ["你", "好，", "世", "界。"]
    assert tokenize("「你好」") == ["「你", "好」"]
    assert tokenize("用GPT写") == ["用", "GPT", "写"]


def test_join_tokens_spacing():
    assert join_tokens(["Hello,", "world"]) == "Hello, world"
    assert join_tokens(["你", "好，", "世", "界"]) == "你好，世界"
    assert join_tokens(["用", "GPT", "写"]) == "用 GPT 写"


# ----------------------------------------------------------------------------- estimation


def test_estimate_spreads_duration_and_honors_pauses():
    words = estimate_words("Hello there. [pause 1s] Bye now.", 3000)
    assert [w.text for w in words] == ["Hello", "there.", "Bye", "now."]
    assert words[0].start_ms == 0
    assert words[-1].end_ms == 3000
    assert words[2].start_ms - words[1].end_ms == 1000  # the pause
    assert all(a.end_ms <= b.start_ms for a, b in zip(words, words[1:]))


def test_estimate_scales_down_impossible_pauses():
    words = estimate_words("Hi [pause 5s] there", 1000)
    assert words[-1].end_ms == 1000 and words[0].end_ms > 0


def test_estimate_edge_cases():
    assert estimate_words("[pause 1s]", 1000) == []
    assert estimate_words("Hello", 0) == []


def test_clean_words():
    raw = [("Hello", 0, 300), ("", 300, 310), ("world", 320, 900)]
    assert clean_words(raw, 800) == [Word("Hello", 0, 300), Word("world", 320, 800)]
    assert clean_words([("a", None, 10)], 100) is None
    assert clean_words([("a", 50, 60), ("b", 10, 20)], 100) is None  # out of order
    assert clean_words([], 100) is None


# ----------------------------------------------------------------------------- cues


def test_cues_respect_line_width_and_line_count():
    text = " ".join(["word"] * 60)
    cues = build_cues(words_from(text, step=50))
    assert len(cues) > 1
    for cue in cues:
        assert 1 <= len(cue.lines) <= 2
        assert all(len(line) <= 42 for line in cue.lines)
    assert " ".join(" ".join(c.lines) for c in cues) == text


def test_cues_split_after_sentences():
    cues = build_cues(words_from("Hi there. How are you?"))
    assert [c.lines for c in cues] == [("Hi there.",), ("How are you?",)]


def test_cues_never_exceed_max_duration():
    cues = build_cues(words_from("a b c d e f g h i j k l", step=1000))
    assert all(c.end_ms - c.start_ms <= 6000 for c in cues)


def test_long_gap_starts_new_cue():
    words = [Word("one", 0, 300), Word("two", 400, 700), Word("three", 2000, 2300)]
    assert [c.lines for c in build_cues(words)] == [("one two",), ("three",)]


def test_lines_are_balanced():
    text = "The quick brown fox jumps over the lazy dog and keeps running far"
    [cue] = build_cues(words_from(text, step=50))
    assert len(cue.lines) == 2
    assert abs(len(cue.lines[0]) - len(cue.lines[1])) <= 10


def test_cjk_lines_use_display_width():
    text = "今天天气很好我们一起去公园散步然后去吃午饭再回家休息一下吧好不好呀朋友们大家"
    cues = build_cues(words_from(text, step=100))
    for cue in cues:
        assert all(_width(line) <= 42 for line in cue.lines)
        assert all(" " not in line for line in cue.lines)


def test_oversized_single_word_gets_its_own_cue():
    long = "x" * 60
    cues = build_cues([Word("a", 0, 100), Word(long, 100, 200), Word("b", 200, 300)])
    assert [c.lines for c in cues] == [("a",), (long,), ("b",)]


def test_finalize_sorts_extends_and_removes_overlaps():
    cues = [
        Cue(5000, 5100, ("late",)),
        Cue(0, 100, ("short",)),
        Cue(400, 2000, ("overlaps",)),
    ]
    result = finalize(cues)
    assert [c.lines[0] for c in result] == ["short", "overlaps", "late"]
    assert result[0].end_ms == 400  # extended, but only up to the next cue
    assert result[1].end_ms == 2000
    assert result[2].end_ms == 5700  # extended to the minimum duration


# ----------------------------------------------------------------------------- formats


def test_srt_format():
    cues = [Cue(0, 1500, ("Hello",)), Cue(3_723_004, 3_724_000, ("two", "lines"))]
    assert to_srt(cues) == (
        "1\n00:00:00,000 --> 00:00:01,500\nHello\n\n"
        "2\n01:02:03,004 --> 01:02:04,000\ntwo\nlines\n"
    )
    assert to_srt([]) == ""


def test_vtt_format_and_escaping():
    cues = [Cue(0, 1000, ("a < b & c > d",), speaker="Host <1>")]
    assert to_vtt(cues) == "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\na &lt; b &amp; c &gt; d\n"
    tagged = to_vtt(cues, voice_tags=True)
    assert "<v Host &lt;1&gt;>a &lt; b &amp; c &gt; d</v>" in tagged
    assert "-->" not in tagged.split("\n", 3)[3]  # no arrow inside cue text
    assert to_vtt([]) == "WEBVTT\n"


def test_random_word_streams_produce_valid_srt():
    for seed in range(20):
        _check_random_words(random.Random(seed))


def _check_random_words(rng: random.Random) -> None:
    vocab = ["hello", "world.", "नमस्ते", "你", "好。", "a", "supercalifragilistic", "ok?", "and,"]
    clock, words = 0, []
    for _ in range(rng.randint(1, 80)):
        start = clock + rng.choice([0, 50, 900])
        end = start + rng.randint(1, 800)
        words.append(Word(rng.choice(vocab), start, end))
        clock = end
    cues = finalize(build_cues(words))
    assert sum(len(" ".join(c.lines).replace(" ", "")) for c in cues) == sum(len(w.text) for w in words)
    for a, b in zip(cues, cues[1:]):
        assert a.end_ms <= b.start_ms
    srt = to_srt(cues)
    assert len(re.findall(r"^\d+$", srt, re.MULTILINE)) == len(cues)
