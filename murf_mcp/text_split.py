"""
Split long text into chunks for Murf's Synthesize Speech endpoint, using delimiters only.

Boundaries are tried from strongest to weakest, so a chunk only breaks mid-sentence
when a single sentence is longer than the limit:

    paragraphs -> lines -> sentences -> clauses -> words -> characters

Sentence and clause marks cover Latin scripts, Devanagari (। ॥), CJK (。！？，、) and
Arabic/Urdu (؟ ۔ ،). ASCII marks only count when followed by whitespace or the end of
the text, so "3.5", "1,000", "10:30" and "example.com" are not split. A full stop after
a common abbreviation ("Dr.", "e.g.") or a single-letter initial ("J. K.") does not end
a sentence.

Murf pause tags such as "[pause 0.5s]" are never split.
"""

import re
from typing import Callable, List, Optional, Tuple

# Murf's documented per-request limit for Synthesize Speech.
MAX_CHARS_PER_REQUEST = 3000

_CLOSERS = "\"'”’»)\\]"
PAUSE_TAG = re.compile(r"\[[^\[\]\n]*\]")
# Pause tags are masked as "\1\0\0...": "\1" marks where a tag starts, "\0" its inside.
_TAG_START = "\1"
_TAG_INSIDE = "\0"

_ABBREVIATIONS = frozenset(
    "mr mrs ms dr prof sr jr st mt vs etc eg ie approx dept est fig inc ltd co corp "
    "no vol jan feb mar apr jun jul aug sep sept oct nov dec".split()
)
_WORD_BEFORE_DOT = re.compile(r"(\w+(?:\.\w+)*)$")


def _ends_sentence(masked: str, match: "re.Match") -> bool:
    """False for a lone "." after an abbreviation or initial, e.g. "Dr." or "J."."""
    if match.group().rstrip(_CLOSERS + " \t\r\n\f\v") != ".":
        return True
    word = _WORD_BEFORE_DOT.search(masked, max(0, match.start() - 32), match.start())
    if not word:
        return True
    token = word.group(1).replace(".", "").lower()
    return not (token in _ABBREVIATIONS or (len(token) == 1 and token.isalpha()))

# The lookbehind only lets a match start at the first mark of a run, and the possessive
# quantifiers never give characters back. Without them a long run like "....x" is
# rescanned from every position (quadratic: ~30s for 40k characters, blocking the server).
_SENTENCE_END = re.compile(
    rf"(?<![.!?…])[.!?…]++[{_CLOSERS}]*+(?=\s|$)\s*"
    rf"|[।॥。！？؟۔]+[{_CLOSERS}]*\s*"
)

# (pattern, accept) per level; accept filters out false boundaries.
_BOUNDARIES = [
    # Paragraphs: a blank line.
    (re.compile(r"\n[ \t]*\n\s*"), None),
    # Lines.
    (re.compile(r"\n\s*"), None),
    # Sentences.
    (_SENTENCE_END, _ends_sentence),
    # Clauses.
    (re.compile(r"[,;:](?=\s)\s*|[，、；：،]\s*|\s[–—]\s*"), None),
    # Words.
    (re.compile(r"\s+"), None),
]


def has_speech(text: str) -> bool:
    """True if the text has something to say besides pause tags and punctuation."""
    return any(ch.isalnum() for ch in PAUSE_TAG.sub("", text))


def split_text(text: str, max_chars: int = MAX_CHARS_PER_REQUEST) -> List[str]:
    """
    Split `text` into stripped, non-empty chunks of at most `max_chars` characters.

    Text that already fits is returned as a single chunk.
    """
    if max_chars < 1:
        raise ValueError("max_chars must be at least 1.")

    text = text.strip()
    if not text:
        return []
    if len(text) <= max_chars:
        return [text]

    # Hide pause tags behind same-length masks so no boundary falls inside one.
    masked = PAUSE_TAG.sub(
        lambda m: _TAG_START + _TAG_INSIDE * (len(m.group()) - 1), text
    )
    spans = _split_span(masked, 0, len(text), max_chars, level=0)
    chunks = (text[start:end].strip() for start, end in spans)
    return [chunk for chunk in chunks if chunk]


def _split_span(
    masked: str, start: int, end: int, max_chars: int, level: int
) -> List[Tuple[int, int]]:
    """Split masked[start:end] into (start, end) spans that each fit in max_chars."""
    if end - start <= max_chars:
        return [(start, end)]
    if level == len(_BOUNDARIES):
        return _hard_split(masked, start, end, max_chars)

    pattern, accept = _BOUNDARIES[level]
    pieces = _cut_after(masked, start, end, pattern, accept)
    if len(pieces) == 1:
        return _split_span(masked, start, end, max_chars, level + 1)

    # Greedily pack whole pieces; break oversized pieces at the next level down.
    spans: List[Tuple[int, int]] = []
    chunk: Optional[Tuple[int, int]] = None  # (start, end) of the chunk being packed
    for piece_start, piece_end in pieces:
        if piece_end - piece_start > max_chars:
            if chunk is not None:
                spans.append(chunk)
                chunk = None
            spans.extend(_split_span(masked, piece_start, piece_end, max_chars, level + 1))
        elif chunk is None:
            chunk = (piece_start, piece_end)
        elif piece_end - chunk[0] <= max_chars:
            chunk = (chunk[0], piece_end)
        else:
            spans.append(chunk)
            chunk = (piece_start, piece_end)
    if chunk is not None:
        spans.append(chunk)
    return spans


def _cut_after(
    masked: str,
    start: int,
    end: int,
    pattern: "re.Pattern",
    accept: Optional[Callable[[str, "re.Match"], bool]],
) -> List[Tuple[int, int]]:
    """Cut masked[start:end] after every accepted delimiter, keeping the delimiter."""
    pieces = []
    piece_start = start
    for match in pattern.finditer(masked, start, end):
        if match.end() >= end or (accept and not accept(masked, match)):
            continue
        pieces.append((piece_start, match.end()))
        piece_start = match.end()
    pieces.append((piece_start, end))
    return pieces


def _hard_split(masked: str, start: int, end: int, max_chars: int) -> List[Tuple[int, int]]:
    """Last resort: fixed-size cuts that never land inside a pause tag."""
    spans = []
    while end - start > max_chars:
        cut = start + max_chars
        # Step back to the start of a pause tag we would cut through...
        while cut > start and masked[cut] == _TAG_INSIDE:
            cut -= 1
        # ...unless that tag starts this chunk: then keep the whole (oversized) tag.
        if cut == start:
            cut = start + max_chars
            while cut < end and masked[cut] == _TAG_INSIDE:
                cut += 1
        spans.append((start, cut))
        start = cut
    spans.append((start, end))
    return spans
