import os
import platform
import re
import subprocess
import unicodedata
from dataclasses import dataclass, field
from typing import Dict, FrozenSet, List, Optional, Sequence, Set, Tuple

from murf import ApiVoice
from rapidfuzz import fuzz, process


class MurfError(Exception):
    pass


class FileMissingError(MurfError):
    pass


class AudioPlayerError(MurfError):
    pass


# The only files play opens: os.startfile on Windows would run a .bat or .exe.
AUDIO_EXTENSIONS = frozenset({".mp3", ".wav", ".flac", ".ogg"})


def open_audio(file_path: str) -> None:
    """Open an audio file with the system's default audio player."""
    if not file_path:
        raise FileMissingError("File not found: no path given.")
    # Absolute, so a name starting with "-" can't be read as an option of the player.
    file_path = os.path.abspath(file_path)
    if not os.path.isfile(file_path):
        raise FileMissingError(f"File not found: {file_path}")
    if os.path.splitext(file_path)[1].lower() not in AUDIO_EXTENSIONS:
        raise MurfError(f"Only audio files can be played ({', '.join(sorted(AUDIO_EXTENSIONS))}).")

    system = platform.system()
    if system == "Windows":
        os.startfile(file_path)  # type: ignore[attr-defined]
        return

    # An argument list, never a shell command: quotes or "$(...)" in a file name are
    # passed to the player as-is and can't run anything.
    command = "open" if system == "Darwin" else "xdg-open"
    try:
        result = subprocess.run([command, file_path], capture_output=True, check=False)
    except FileNotFoundError as e:
        raise AudioPlayerError(f"'{command}' not found on this system.") from e
    if result.returncode != 0:
        raise AudioPlayerError("Failed to open file: no default audio player found.")


# --- Voice search -------------------------------------------------------------
#
# A query such as "young female hi-IN narration" is parsed into typed criteria
# (gender, locales, styles, descriptors, names). Gender and locale are filters;
# everything else adds points. Results are sorted by score, then by a fixed
# tie-break, so the same query always yields the same order.

_GENDER_WORDS: Dict[str, str] = {
    **dict.fromkeys(["male", "man", "men", "boy", "guy", "masculine"], "male"),
    **dict.fromkeys(["female", "woman", "women", "girl", "lady", "feminine"], "female"),
    **dict.fromkeys(["nonbinary", "non-binary", "nb", "neutral", "androgynous"], "nonbinary"),
}
# Words that map onto the words used in voice descriptions ("Young Adult", "Middle-Aged").
_DESCRIPTOR_ALIASES: Dict[str, str] = {
    **dict.fromkeys(["youthful", "youth", "younger", "teen", "teenage"], "young"),
    **dict.fromkeys(["old", "older", "elderly", "mature", "senior"], "middle"),
}
# Language words missing from Murf's locale details ("Mandarin (China)", "Bangla (India)").
_LANGUAGE_ALIASES: Dict[str, str] = {
    "chinese": "mandarin",
    "bengali": "bangla",
    "filipino": "tagalog",
}
# Demonyms and abbreviations for the region part of locale details.
_REGION_ALIASES: Dict[str, str] = {
    **dict.fromkeys(["american", "america", "usa"], "us"),
    **dict.fromkeys(["british", "britain", "england", "gb"], "uk"),
    **dict.fromkeys(["australian", "aussie"], "australia"),
    "indian": "india",
    "scottish": "scotland",
    "mexican": "mexico",
    "brazilian": "brazil",
    "canadian": "canada",
}
_LOCALE_ALIASES: Dict[str, str] = {"en-gb": "en-uk"}
_STOPWORDS = frozenset(
    "a an and the with for of in on to or voice voices speaker speakers accent accented "
    "language style tone sounding like native speaking who that is it".split()
)
_LOCALE_RE = re.compile(r"^([a-z]{2,3})-([a-z]{2,8})$")
_VOICE_ID_RE = re.compile(r"^([a-z]{2,3}-[a-z]+)-(.+)$")
_WORD_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")

# Scoring weights. A name match outranks everything; a native (primary) locale
# outranks a merely supported one plus a style and a descriptor bonus.
_NAME_EXACT = 1000
_NAME_FUZZY = 500
_PRIMARY_LOCALE = 100
_SUPPORTED_LOCALE = 20
_STYLE_IN_LOCALE = 30
_STYLE_ELSEWHERE = 10
_DESCRIPTOR = 20
# Typo correction: tokens shorter than this are never fuzzy-matched (avoids "en" ~ everything).
_FUZZY_MIN_LENGTH = 4
_FUZZY_CUTOFF = 80


def _normalize(text: str) -> str:
    """Lowercase, strip accents and turn underscores into hyphens ("en_US" -> "en-us")."""
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join(stripped.lower().replace("_", "-").split())


def _words(text: str) -> List[str]:
    return _WORD_RE.findall(_normalize(text))


@dataclass(frozen=True)
class _VoiceProfile:
    """Normalized, precomputed view of one voice for scoring."""

    voice: ApiVoice
    voice_id: str
    names: FrozenSet[str]
    gender: str
    primary: str
    locale_styles: Dict[str, FrozenSet[str]]
    descriptors: FrozenSet[str]

    def styles_in(self, locales: Set[str]) -> FrozenSet[str]:
        return frozenset().union(*(self.locale_styles.get(loc, frozenset()) for loc in locales))

    @property
    def all_styles(self) -> FrozenSet[str]:
        return self.styles_in(set(self.locale_styles))


def _profile(voice: ApiVoice) -> _VoiceProfile:
    voice_id = _normalize(voice.voice_id or "")
    # Voice IDs look like "<locale>-<name>": "en-US-natalie", "ko-KR-jong-su".
    id_match = _VOICE_ID_RE.match(voice_id)
    primary = _normalize(voice.locale or "") or (id_match[1] if id_match else "")
    names = {_normalize(re.sub(r"\s*\(.*\)\s*$", "", voice.display_name or ""))}
    if id_match:
        names.add(id_match[2])

    locale_styles = {
        _normalize(code): frozenset(_normalize(s) for s in details.available_styles or [])
        for code, details in (voice.supported_locales or {}).items()
    }
    if primary and not locale_styles.get(primary):
        locale_styles[primary] = frozenset(_normalize(s) for s in voice.available_styles or [])

    return _VoiceProfile(
        voice=voice,
        voice_id=voice_id,
        names=frozenset(n for n in names if n),
        gender=_normalize(str(voice.gender or "")),
        primary=primary,
        locale_styles=locale_styles,
        descriptors=frozenset(_words((voice.description or "").replace("-", " "))),
    )


@dataclass(frozen=True)
class _Catalog:
    """Profiles plus the vocabulary used to interpret query words."""

    profiles: List[_VoiceProfile]
    locales: FrozenSet[str]
    languages: Dict[str, FrozenSet[str]]
    regions: Dict[str, FrozenSet[str]]
    styles: FrozenSet[str]
    names: FrozenSet[str]
    descriptors: FrozenSet[str]
    vocabulary: Tuple[str, ...]


def _build_catalog(voices: Sequence[ApiVoice]) -> _Catalog:
    profiles = [_profile(v) for v in voices]
    languages: Dict[str, Set[str]] = {}
    regions: Dict[str, Set[str]] = {}
    for voice in voices:
        for code, details in (voice.supported_locales or {}).items():
            # Details look like "English (US & Canada)": language, then region in brackets.
            language, _, region = (details.detail or "").partition("(")
            for word in _words(language):
                languages.setdefault(word, set()).add(_normalize(code))
            for word in _words(region):
                regions.setdefault(word, set()).add(_normalize(code))
    for alias, word in _LANGUAGE_ALIASES.items():
        if word in languages:
            languages.setdefault(alias, languages[word])
    for alias, word in _REGION_ALIASES.items():
        if word in regions:
            regions.setdefault(alias, regions[word])

    styles = frozenset(s for p in profiles for s in p.all_styles)
    names = frozenset(n for p in profiles for n in p.names)
    descriptors = frozenset(d for p in profiles for d in p.descriptors)
    single_words = {
        *_GENDER_WORDS,
        *_DESCRIPTOR_ALIASES,
        *languages,
        *regions,
        *names,
        *descriptors,
        *(s for s in styles if " " not in s),
    }
    return _Catalog(
        profiles=profiles,
        locales=frozenset(loc for p in profiles for loc in [p.primary, *p.locale_styles] if loc),
        languages={k: frozenset(v) for k, v in languages.items()},
        regions={k: frozenset(v) for k, v in regions.items()},
        styles=styles,
        names=names,
        descriptors=descriptors,
        vocabulary=tuple(sorted(single_words)),
    )


_catalog_cache: Optional[Tuple[Sequence[ApiVoice], int, _Catalog]] = None


def _catalog(voices: Sequence[ApiVoice]) -> _Catalog:
    """Build the catalog once per voice list (the server reuses one cached list)."""
    global _catalog_cache
    cached = _catalog_cache
    if cached is not None and cached[0] is voices and cached[1] == len(voices):
        return cached[2]
    catalog = _build_catalog(voices)
    _catalog_cache = (voices, len(voices), catalog)
    return catalog


@dataclass
class _Query:
    """A query split into typed criteria."""

    genders: Set[str] = field(default_factory=set)
    locale_groups: List[FrozenSet[str]] = field(default_factory=list)
    styles: List[str] = field(default_factory=list)
    descriptors: Set[str] = field(default_factory=set)
    names: Set[str] = field(default_factory=set)
    fuzzy_names: Set[str] = field(default_factory=set)
    language_groups: List[FrozenSet[str]] = field(default_factory=list)
    region_groups: List[FrozenSet[str]] = field(default_factory=list)


def _locale_group(token: str, catalog: _Catalog) -> Optional[FrozenSet[str]]:
    """Map "en-us" to {"en-us"}; an unknown region of a known language ("es-ar") to all "es-*"."""
    token = _LOCALE_ALIASES.get(token, token)
    if token in catalog.locales:
        return frozenset([token])
    match = _LOCALE_RE.match(token)
    if match:
        same_language = frozenset(loc for loc in catalog.locales if loc.startswith(match[1] + "-"))
        return same_language or None
    return None


def _apply_word(word: str, query: _Query, catalog: _Catalog, fuzzy: bool = False) -> bool:
    """Record what a single word means; return False if it means nothing known."""
    if word in _GENDER_WORDS:
        query.genders.add(_GENDER_WORDS[word])
    elif word in catalog.names:
        (query.fuzzy_names if fuzzy else query.names).add(word)
    elif word in catalog.styles:
        query.styles.append(word)
    elif word in catalog.languages:
        query.language_groups.append(catalog.languages[word])
    elif word in catalog.regions:
        query.region_groups.append(catalog.regions[word])
    elif word in catalog.descriptors or word in _DESCRIPTOR_ALIASES:
        query.descriptors.add(_DESCRIPTOR_ALIASES.get(word, word))
    else:
        return False
    return True


def _correct(word: str, catalog: _Catalog) -> Optional[str]:
    """Best vocabulary word for a typo or a word form ("natlie", "narrator", "news")."""
    if len(word) < _FUZZY_MIN_LENGTH:
        return None
    prefixed = [
        v
        for v in catalog.vocabulary
        if len(v) >= _FUZZY_MIN_LENGTH and (v.startswith(word) or word.startswith(v))
    ]
    if prefixed:
        return min(prefixed, key=lambda v: (len(v), v))
    best = process.extractOne(
        word, catalog.vocabulary, scorer=fuzz.ratio, score_cutoff=_FUZZY_CUTOFF
    )
    return best[0] if best else None


def _parse_query(text: str, catalog: _Catalog) -> _Query:
    query = _Query()
    tokens = [t for t in re.split(r"[\s,;/+&()]+", _normalize(text)) if t]
    max_style_words = max((s.count(" ") + 1 for s in catalog.styles), default=1)
    i = 0
    while i < len(tokens):
        token = tokens[i]
        # Multi-word styles first ("newscast formal" before "newscast").
        for n in range(min(max_style_words, len(tokens) - i), 1, -1):
            phrase = " ".join(tokens[i : i + n])
            if phrase in catalog.styles:
                query.styles.append(phrase)
                i += n
                break
        else:
            i += 1
            if token in _STOPWORDS:
                continue
            if any(token == p.voice_id for p in catalog.profiles):
                query.names.add(token)
                continue
            group = _locale_group(token, catalog)
            if group:
                query.locale_groups.append(group)
                continue
            # A voice ID with a typo ("en-us-natlie"): locale part plus name part.
            prefix = _VOICE_ID_RE.match(token)
            if prefix and prefix[1] in catalog.locales:
                query.locale_groups.append(frozenset([prefix[1]]))
                token = prefix[2]
            if not _apply_word(token, query, catalog):
                corrected = _correct(token, catalog)
                if corrected:
                    _apply_word(corrected, query, catalog, fuzzy=True)

    # "indian english" means English as spoken in India, not English or anything Indian.
    if query.language_groups and query.region_groups:
        regional = frozenset().union(*query.region_groups)
        query.locale_groups += [(g & regional) or g for g in query.language_groups]
    else:
        query.locale_groups += query.language_groups or query.region_groups
    query.locale_groups = list(dict.fromkeys(query.locale_groups))
    return query


def _supports(profile: _VoiceProfile, group: FrozenSet[str]) -> bool:
    return profile.primary in group or any(loc in group for loc in profile.locale_styles)


def _target_locales(profile: _VoiceProfile, query: _Query) -> Set[str]:
    """Locales the voice would speak for this query (its primary one if none was asked)."""
    if not query.locale_groups:
        return {profile.primary}
    targets: Set[str] = set()
    for group in query.locale_groups:
        if profile.primary in group:
            targets.add(profile.primary)
        else:
            targets |= {loc for loc in profile.locale_styles if loc in group}
    return targets


def _score(profile: _VoiceProfile, query: _Query, target_styles: FrozenSet[str]) -> int:
    """Points for the soft criteria; gender and locale filtering happen in search_voice."""
    score = 0
    if query.names & (profile.names | {profile.voice_id}):
        score += _NAME_EXACT
    elif query.fuzzy_names & profile.names:
        score += _NAME_FUZZY
    for group in query.locale_groups:
        if profile.primary in group:
            score += _PRIMARY_LOCALE
        elif _supports(profile, group):
            score += _SUPPORTED_LOCALE
    for style in query.styles:
        if style in target_styles:
            score += _STYLE_IN_LOCALE
        elif style in profile.all_styles:
            score += _STYLE_ELSEWHERE
    if query.descriptors & profile.descriptors:
        score += _DESCRIPTOR
    return score


def _rank_key(profile: _VoiceProfile, query: _Query) -> Tuple[int, int, int, str]:
    """Higher score first; ties go to voices with more styles where they will speak,
    then to more specialised voices (fewer locales), then alphabetically by ID."""
    target_styles = profile.styles_in(_target_locales(profile, query))
    return (
        -_score(profile, query, target_styles),
        -len(target_styles),
        len(profile.locale_styles),
        profile.voice_id,
    )


def _find_by_id_or_name(catalog: _Catalog, wanted: str) -> Optional[ApiVoice]:
    """Exact voice ID ("en-US-natalie") or actor name ("natalie"), case-insensitive."""
    wanted = _normalize(wanted)
    for matches in (lambda p: p.voice_id == wanted, lambda p: wanted in p.names):
        found = sorted((p for p in catalog.profiles if matches(p)), key=lambda p: p.voice_id)
        if found:
            return found[0].voice
    return None


def search_voice(
    voices: Sequence[ApiVoice],
    query: Optional[str] = None,
    voice_id: Optional[str] = None,
    max_results: int = 1,
) -> List[ApiVoice]:
    """Rank voices for a free-text query such as "british male narration" or "female hi-IN".

    Understands gender words (hard filter), locale codes ("hi-IN", "en_us"), language and
    region words ("hindi", "indian english", "british"), styles ("newscast formal"),
    description words ("young", "middle-aged"), voice names and voice IDs, with typo
    tolerance. A requested locale must be supported by the voice; voices whose primary
    locale matches rank above those that merely support it. ``voice_id`` (an exact ID or
    an actor name like "natalie") returns that voice alone; an unknown one is searched
    for like a query.

    Always returns at least one voice: when filters exclude everything they are relaxed
    (locale first, then gender). Raises ValueError if ``voices`` is empty.
    """
    if not voices:
        raise ValueError("No voices available to search.")

    catalog = _catalog(voices)
    if voice_id:
        found = _find_by_id_or_name(catalog, voice_id)
        if found is not None:
            return [found]
        query = f"{query or ''} {voice_id}"

    parsed = _parse_query(query or "", catalog)

    def gender_ok(p: _VoiceProfile) -> bool:
        return not parsed.genders or p.gender in parsed.genders

    def locale_ok(p: _VoiceProfile) -> bool:
        return all(_supports(p, group) for group in parsed.locale_groups)

    candidates = (
        [p for p in catalog.profiles if gender_ok(p) and locale_ok(p)]
        or [p for p in catalog.profiles if gender_ok(p)]
        or catalog.profiles
    )
    ranked = sorted(candidates, key=lambda p: _rank_key(p, parsed))
    return [p.voice for p in ranked[: max(max_results, 1)]]


def _style_list(styles: Optional[List[str]]) -> str:
    unique = sorted(set(styles or []), key=str.lower)
    return ", ".join(unique) if unique else "no styles listed"


def format_voices(voices: List[ApiVoice]) -> str:
    """Format voices compactly for the LLM: identity, primary locale with its styles,
    then the other supported locales grouped by their style sets."""
    if not voices:
        return "No voices available."

    blocks = []
    for voice in voices:
        supported = voice.supported_locales or {}
        primary = voice.locale or ""
        primary_details = supported.get(primary)
        primary_styles = (
            primary_details.available_styles if primary_details else voice.available_styles
        )
        detail = (
            f" ({primary_details.detail})" if primary_details and primary_details.detail else ""
        )
        lines = [
            f"{voice.display_name or 'Unknown'} | voice_id: {voice.voice_id or 'Unknown'} | "
            f"{voice.gender or 'Unknown gender'} | {voice.description or 'No description'}",
            f"  {primary or 'Unknown locale'}{detail}: {_style_list(primary_styles)}",
        ]

        groups: Dict[str, List[str]] = {}
        for code, details in supported.items():
            if code != primary:
                groups.setdefault(_style_list(details.available_styles), []).append(code)
        if groups:
            same = _style_list(primary_styles)
            lines.append(f"  +{sum(len(c) for c in groups.values())} more locales:")
            ordered = sorted(groups.items(), key=lambda g: (g[0] != same, -len(g[1]), g[0]))
            for styles, codes in ordered:
                label = "same styles" if styles == same else styles
                lines.append(f"    {label}: {', '.join(sorted(codes))}")
        blocks.append("\n".join(lines))

    return "\n\n".join(blocks)
