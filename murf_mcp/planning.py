"""
Resolve and validate a text_to_speech request before anything is sent to Murf.

Every problem is collected and reported at once, in plain text, so the model can fix
the whole request in one retry instead of discovering errors one API call at a time.
"""

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from murf import ApiVoice
from rapidfuzz import process

from murf_mcp.config import ZERO_RETENTION_MODEL
from murf_mcp.model import Speaker, Turn
from murf_mcp.text_split import MAX_CHARS_PER_REQUEST, has_speech
from murf_mcp.utils import search_voice

DEFAULT_VOICE_ID = "en-US-natalie"
# Automatic stereo placement for multi-speaker scripts: spread within +/- this value.
AUTO_PAN_WIDTH = 0.3


class RequestError(Exception):
    """Invalid request. str() is a plain-text list of every problem found."""

    def __init__(self, problems: Sequence[str]):
        self.problems = list(problems)
        lines = "\n".join(f"{n}. {p}" for n, p in enumerate(self.problems, 1))
        super().__init__(
            f"The request has {len(self.problems)} problem(s). Fix them and call "
            f"text_to_speech again:\n{lines}"
        )


@dataclass
class ResolvedSpeaker:
    index: int
    label: str
    voice: ApiVoice
    voice_id: str
    settings: Speaker
    pan: float = 0.0


@dataclass
class TurnPlan:
    position: int
    turn: Turn
    speaker: ResolvedSpeaker
    locale: Optional[str]
    style: Optional[str]
    rate: int
    pitch: int
    volume_offset: Optional[int] = field(init=False)

    def __post_init__(self) -> None:
        # None means "leave the volume alone": only set when the user asked for it.
        offsets = [
            o for o in (self.speaker.settings.volume_offset, self.turn.volume_offset)
            if o is not None
        ]
        self.volume_offset = max(-50, min(50, sum(offsets))) if offsets else None


def _find_voice(voices: Sequence[ApiVoice], voice_id: str) -> Optional[ApiVoice]:
    """Match a voice by ID, or by actor name as the API allows ("natalie")."""
    wanted = voice_id.strip().lower()
    for voice in voices:
        vid = (voice.voice_id or "").lower()
        if vid == wanted or vid.endswith(f"-{wanted}"):
            return voice
    for voice in voices:
        name = (voice.display_name or "").split(" ")[0].lower()
        if name == wanted:
            return voice
    return None


def _closest_ids(voices: Sequence[ApiVoice], voice_id: str, limit: int = 5) -> str:
    ids = [v.voice_id for v in voices if v.voice_id]
    matches = process.extract(voice_id, ids, limit=limit)
    return ", ".join(m[0] for m in matches)


def _speaker_label(index: int, speaker: Speaker) -> str:
    return f'speaker {index} ("{speaker.name}")' if speaker.name else f"speaker {index}"


def resolve_speakers(
    speakers: Sequence[Speaker], voices: Sequence[ApiVoice], problems: List[str]
) -> Dict[int, ResolvedSpeaker]:
    """Give every speaker a voice. Speakers found by query never share a voice."""
    indexed: List[Tuple[int, Speaker]] = []
    seen_indexes: Dict[int, int] = {}
    for position, speaker in enumerate(speakers):
        index = speaker.speaker_index if speaker.speaker_index is not None else position
        if index in seen_indexes:
            problems.append(
                f"speakers[{position}] reuses speaker_index {index} "
                f"(already used by speakers[{seen_indexes[index]}]). "
                "Give every speaker a unique speaker_index."
            )
            continue
        seen_indexes[index] = position
        indexed.append((index, speaker))

    resolved: Dict[int, ResolvedSpeaker] = {}
    used_by: Dict[str, int] = {}

    # Explicit voice IDs first, so query-based speakers avoid them.
    for index, speaker in indexed:
        if not speaker.voice_id:
            continue
        label = _speaker_label(index, speaker)
        voice = _find_voice(voices, speaker.voice_id)
        if voice is None or not voice.voice_id:
            problems.append(
                f"{label}: voice_id '{speaker.voice_id}' does not exist. "
                f"Closest voice IDs: {_closest_ids(voices, speaker.voice_id)}. "
                "Use recommend_or_search_voices to find one."
            )
            continue
        if voice.voice_id in used_by:
            other = used_by[voice.voice_id]
            problems.append(
                f"{label} and speaker {other} both use voice {voice.voice_id}. "
                "Different speakers need different voices; to vary one voice, use a "
                "single speaker with different style/rate/pitch per turn."
            )
            continue
        used_by[voice.voice_id] = index
        resolved[index] = ResolvedSpeaker(index, label, voice, voice.voice_id, speaker)

    for index, speaker in indexed:
        if speaker.voice_id:
            continue
        label = _speaker_label(index, speaker)
        if speaker.query:
            candidates = search_voice(voices, query=speaker.query, max_results=len(voices))
        else:
            default = _find_voice(voices, DEFAULT_VOICE_ID)
            candidates = ([default] if default else []) + list(voices)
        voice = next((v for v in candidates if v.voice_id and v.voice_id not in used_by), None)
        if voice is None or not voice.voice_id:
            wanted = f" matching '{speaker.query}'" if speaker.query else ""
            problems.append(
                f"{label}: no unused voice{wanted} left; every matching voice is taken "
                "by another speaker. Use a different query or voice_id."
            )
            continue
        used_by[voice.voice_id] = index
        resolved[index] = ResolvedSpeaker(index, label, voice, voice.voice_id, speaker)

    _assign_pans(resolved)
    return resolved


def _assign_pans(speakers: Dict[int, ResolvedSpeaker]) -> None:
    """Use explicit pans; spread the rest evenly across +/- AUTO_PAN_WIDTH."""
    ordered = [speakers[i] for i in sorted(speakers)]
    count = len(ordered)
    for position, speaker in enumerate(ordered):
        if speaker.settings.pan is not None:
            speaker.pan = speaker.settings.pan
        elif count > 1:
            speaker.pan = round(-AUTO_PAN_WIDTH + 2 * AUTO_PAN_WIDTH * position / (count - 1), 2)


def _locale_key(voice: ApiVoice, locale: str) -> Optional[str]:
    for key in voice.supported_locales or {}:
        if key.lower() == locale.lower():
            return key
    return None


def _styles(voice: ApiVoice, locale: Optional[str]) -> List[str]:
    locales = voice.supported_locales or {}
    details = locales.get(locale or voice.locale or "")
    if details and details.available_styles:
        return list(details.available_styles)
    return list(voice.available_styles or [])


def plan_turns(
    turns: Sequence[Turn],
    speakers: Dict[int, ResolvedSpeaker],
    problems: List[str],
    known_speakers: Sequence[int],
) -> List[TurnPlan]:
    """Merge speaker defaults into each turn and check it against the voice's catalog."""
    plans: List[TurnPlan] = []
    for position, turn in enumerate(turns):
        where = f"content[{position}]"
        if turn.speaker_index not in known_speakers:
            available = ", ".join(str(i) for i in sorted(known_speakers)) or "none"
            problems.append(
                f"{where}: speaker_index {turn.speaker_index} is not defined in speakers "
                f"(defined: {available})."
            )
            continue
        if not has_speech(turn.text):
            problems.append(f"{where}: text is empty or has nothing to say.")
            continue
        speaker = speakers.get(turn.speaker_index)
        if speaker is None:  # speaker itself was invalid; already reported
            continue

        where = f"{where} ({speaker.label}, voice {speaker.voice_id})"
        defaults = speaker.settings
        voice = speaker.voice
        ok = True

        locale = turn.locale or defaults.locale
        if locale:
            key = _locale_key(voice, locale)
            if key is None:
                supported = ", ".join(sorted(voice.supported_locales or {})) or "none listed"
                problems.append(
                    f"{where}: locale '{locale}' is not supported by this voice. "
                    f"Supported locales: {supported}."
                )
                ok = False
            locale = key

        style = turn.style or defaults.style
        if style and ok:
            available = _styles(voice, locale)
            match = next((s for s in available if s.lower() == style.lower()), None)
            if match is None:
                in_locale = f" in {locale or voice.locale}" if (locale or voice.locale) else ""
                problems.append(
                    f"{where}: style '{style}' is not available{in_locale}. "
                    f"Available styles: {', '.join(available) or 'none listed'}."
                )
                ok = False
            style = match

        if turn.audio_duration and len(turn.text) > MAX_CHARS_PER_REQUEST:
            problems.append(
                f"{where}: turns with audio_duration can have at most "
                f"{MAX_CHARS_PER_REQUEST} characters (has {len(turn.text)}). "
                "Split it into several turns."
            )
            ok = False

        if ok:
            plans.append(
                TurnPlan(
                    position=position,
                    turn=turn,
                    speaker=speaker,
                    locale=locale,
                    style=style,
                    rate=turn.rate if turn.rate is not None else (defaults.rate or 0),
                    pitch=turn.pitch if turn.pitch is not None else (defaults.pitch or 0),
                )
            )
    return plans


def plan_request(
    speakers: Sequence[Speaker],
    turns: Sequence[Turn],
    voices: Sequence[ApiVoice],
    zero_retention: bool = False,
) -> Tuple[Dict[int, ResolvedSpeaker], List[TurnPlan]]:
    """Resolve voices and validate every turn. Raises RequestError listing all problems."""
    problems: List[str] = []
    if not speakers:
        problems.append("speakers is empty. Add at least one speaker.")
    if not turns:
        problems.append("content is empty. Add at least one turn.")
    if problems:
        raise RequestError(problems)

    resolved = resolve_speakers(speakers, voices, problems)
    known = [
        s.speaker_index if s.speaker_index is not None else i for i, s in enumerate(speakers)
    ]
    plans = plan_turns(turns, resolved, problems, known)
    if zero_retention:
        problems.extend(
            f"content[{position}]: model_version {turn.model_version} cannot be used with "
            f"zero_retention, which is {ZERO_RETENTION_MODEL} only. Remove model_version."
            for position, turn in enumerate(turns)
            if turn.model_version not in (None, ZERO_RETENTION_MODEL)
        )
    if problems:
        raise RequestError(problems)
    return resolved, plans
