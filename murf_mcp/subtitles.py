"""
Build SRT and WebVTT subtitles from word timings (standard library only).

Words are grouped into cues that are easy to read: at most MAX_LINES lines of at most
MAX_LINE_WIDTH columns (CJK characters count as two columns), never longer than
MAX_CUE_MS, and a new cue starts after sentence punctuation or a long silence. Cues
never span two script turns, so a cue always belongs to one speaker.

When Murf returns no word timings (Gen3 currently doesn't), estimate_words() spreads a
clip's known duration over its words in proportion to their length, after taking out
the "[pause Ns]" tags, so the subtitles still follow the audio closely.
"""

import re
import unicodedata
from dataclasses import dataclass
from typing import Iterable, List, Optional, Sequence, Tuple

from murf_mcp.text_split import PAUSE_TAG

MAX_LINE_WIDTH = 42
MAX_LINES = 2
MAX_CUE_MS = 6000
MIN_CUE_MS = 700  # short cues are extended (up to the next cue) to stay readable
MAX_GAP_MS = 600  # a silence this long starts a new cue

SENTENCE_END = tuple(".!?…。！？।॥؟۔")
_CLOSERS = "\"'”’»)]）」』"
_PAUSE_SECONDS = re.compile(r"^\[\s*pause\s+(\d+(?:\.\d+)?)\s*s\s*\]$", re.IGNORECASE)


@dataclass(frozen=True)
class Word:
    text: str
    start_ms: int
    end_ms: int


@dataclass(frozen=True)
class Cue:
    start_ms: int
    end_ms: int
    lines: Tuple[str, ...]
    speaker: Optional[str] = None


# ----------------------------------------------------------------------------- text


def _is_cjk(ch: str) -> bool:
    """Characters written without spaces between words (Han, kana, Hangul, CJK marks)."""
    return unicodedata.east_asian_width(ch) in ("W", "F")


def _width(text: str) -> int:
    return sum(2 if _is_cjk(ch) else 1 for ch in text)


def _is_cjk_letter(ch: str) -> bool:
    return _is_cjk(ch) and unicodedata.category(ch)[0] in "LN"


def tokenize(text: str) -> List[str]:
    """
    Split text into subtitle tokens: space-separated words, with each CJK character its
    own token (punctuation stays attached), so lines can wrap anywhere in CJK text.
    """
    tokens: List[str] = []
    for word in text.split():
        current = ""
        last_letter = ""  # last letter or digit in `current`
        for ch in word:
            is_mark = unicodedata.category(ch)[0] == "P"
            if last_letter and not is_mark and (_is_cjk_letter(ch) or _is_cjk_letter(last_letter)):
                tokens.append(current)
                current = last_letter = ""
            current += ch
            if not is_mark:
                last_letter = ch
        tokens.append(current)
    return tokens


def join_tokens(tokens: Iterable[str]) -> str:
    """Join tokens with spaces, except between two CJK tokens."""
    text = ""
    for token in tokens:
        if text and not (_is_cjk(text[-1]) and _is_cjk(token[0])):
            text += " "
        text += token
    return text


def _ends_sentence(token: str) -> bool:
    return token.rstrip(_CLOSERS).endswith(SENTENCE_END)


# ----------------------------------------------------------------------------- timing


def estimate_words(text: str, duration_ms: int) -> List[Word]:
    """
    Approximate word timings for one clip of known duration.

    Pause tags take their stated length; the rest of the time is shared between words
    by length, with a little extra after sentence and clause punctuation.
    """
    items: List[Tuple[str, float]] = []  # (token, weight); token "" = a pause
    pause_ms = 0.0
    position = 0
    for match in PAUSE_TAG.finditer(text):
        items.extend((t, _weight(t)) for t in tokenize(text[position : match.start()]))
        pause = _PAUSE_SECONDS.match(match.group())
        if pause:
            items.append(("", float(pause.group(1)) * 1000))
            pause_ms += float(pause.group(1)) * 1000
        position = match.end()
    items.extend((t, _weight(t)) for t in tokenize(text[position:]))

    total_weight = sum(w for t, w in items if t)
    if not total_weight or duration_ms <= 0:
        return []
    # Never let stated pauses eat the whole clip.
    pause_scale = min(1.0, 0.8 * duration_ms / pause_ms) if pause_ms else 1.0
    speech_ms = duration_ms - pause_ms * pause_scale

    words: List[Word] = []
    clock = 0.0
    for token, weight in items:
        if not token:
            clock += weight * pause_scale
            continue
        length = speech_ms * weight / total_weight
        words.append(Word(token, round(clock), round(clock + length)))
        clock += length
    return words


def _weight(token: str) -> float:
    weight = _width(token) + 1.0  # +1: the gap between words
    if _ends_sentence(token):
        weight += 4
    elif token.rstrip(_CLOSERS).endswith((",", ";", ":", "，", "、", "；", "،")):
        weight += 2
    return weight


RawWord = Tuple[Optional[str], Optional[int], Optional[int]]  # (text, start_ms, end_ms)


def clean_words(words: Sequence[RawWord], duration_ms: int) -> Optional[List[Word]]:
    """
    Murf word timings clamped to the clip, or None if they are unusable (missing or
    out of order), in which case the caller should estimate instead.
    """
    cleaned: List[Word] = []
    last_start = 0
    for text, start_ms, end_ms in words:
        text = " ".join((text or "").split())
        if not text:
            continue
        if start_ms is None or end_ms is None or start_ms < last_start:
            return None
        start = min(start_ms, duration_ms)
        cleaned.append(Word(text, start, min(max(end_ms, start), duration_ms)))
        last_start = start_ms
    return cleaned or None


# ----------------------------------------------------------------------------- cues


def _wrap(tokens: Sequence[str], max_width: int, max_lines: int) -> Optional[Tuple[str, ...]]:
    """Lines for these tokens, as balanced as possible, or None if they don't fit."""
    whole = join_tokens(tokens)
    if _width(whole) <= max_width:
        return (whole,)
    if max_lines < 2:
        return None
    best: Optional[Tuple[str, ...]] = None
    best_width = 0
    for split in range(1, len(tokens)):
        first = join_tokens(tokens[:split])
        if _width(first) > max_width:
            break
        rest = _wrap(tokens[split:], max_width, max_lines - 1)
        if rest is None:
            continue
        widest = max(_width(line) for line in (first, *rest))
        if best is None or widest < best_width:
            best, best_width = (first, *rest), widest
    return best


def _layout(tokens: Sequence[str], max_width: int, max_lines: int) -> Optional[Tuple[str, ...]]:
    """Like _wrap, but a single token too long for a line still gets a cue of its own."""
    if len(tokens) == 1:
        return (tokens[0],)
    return _wrap(tokens, max_width, max_lines)


def build_cues(
    words: Sequence[Word],
    speaker: Optional[str] = None,
    *,
    max_line_width: int = MAX_LINE_WIDTH,
    max_lines: int = MAX_LINES,
    max_cue_ms: int = MAX_CUE_MS,
    max_gap_ms: int = MAX_GAP_MS,
) -> List[Cue]:
    """Group one turn's words (in order) into cues."""
    cues: List[Cue] = []
    group: List[Word] = []

    def flush() -> None:
        if group:
            lines = _layout([w.text for w in group], max_line_width, max_lines)
            assert lines is not None  # every group was checked to fit when it grew
            cues.append(Cue(group[0].start_ms, group[-1].end_ms, lines, speaker))
            group.clear()

    for word in words:
        if group:
            too_long = word.end_ms - group[0].start_ms > max_cue_ms
            gap = word.start_ms - group[-1].end_ms > max_gap_ms
            fits = _layout([w.text for w in (*group, word)], max_line_width, max_lines)
            if too_long or gap or fits is None:
                flush()
        group.append(word)
        if _ends_sentence(word.text):
            flush()
    flush()
    return cues


def finalize(cues: Sequence[Cue], min_cue_ms: int = MIN_CUE_MS) -> List[Cue]:
    """Sort cues, remove overlaps and lengthen very short ones where there is room."""
    ordered = sorted(cues, key=lambda c: (c.start_ms, c.end_ms))
    result: List[Cue] = []
    for index, cue in enumerate(ordered):
        next_start = ordered[index + 1].start_ms if index + 1 < len(ordered) else None
        end = max(cue.end_ms, cue.start_ms + min_cue_ms)
        if next_start is not None and next_start > cue.start_ms:
            end = min(end, next_start)
        end = max(end, cue.start_ms + 1)
        result.append(Cue(cue.start_ms, end, cue.lines, cue.speaker))
    return result


# ----------------------------------------------------------------------------- formats


def _timestamp(ms: int, separator: str) -> str:
    ms = max(0, int(ms))
    hours, rest = divmod(ms, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    seconds, millis = divmod(rest, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}{separator}{millis:03d}"


def to_srt(cues: Sequence[Cue]) -> str:
    blocks = [
        f"{n}\n{_timestamp(c.start_ms, ',')} --> {_timestamp(c.end_ms, ',')}\n" + "\n".join(c.lines)
        for n, c in enumerate(cues, 1)
    ]
    return "\n\n".join(blocks) + "\n" if blocks else ""


def _vtt_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def to_vtt(cues: Sequence[Cue], voice_tags: bool = False) -> str:
    """WebVTT. With voice_tags, each cue is marked with its speaker (<v Name>)."""
    blocks = ["WEBVTT"]
    for cue in cues:
        lines = [_vtt_escape(line) for line in cue.lines]
        if voice_tags and cue.speaker:
            # The annotation ends at ">", so it must not contain one (or a line break).
            name = _vtt_escape(" ".join(cue.speaker.split()))
            lines = [f"<v {name}>{line}</v>" for line in lines]
        timing = f"{_timestamp(cue.start_ms, '.')} --> {_timestamp(cue.end_ms, '.')}"
        blocks.append(timing + "\n" + "\n".join(lines))
    return "\n\n".join(blocks) + "\n"
