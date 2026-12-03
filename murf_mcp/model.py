from typing import Dict, Literal, Optional

from pydantic import BaseModel, Field

AudioFormat = Literal["MP3", "WAV", "FLAC", "OGG"]
SubtitleFormat = Literal["none", "srt", "vtt", "both"]
Channels = Literal["stereo", "mono"]
SampleRate = Literal[8000, 24000, 44100, 48000]


class PronunciationOverride(BaseModel):
    type: Literal["IPA", "SAY_AS"] = Field(
        description='"IPA" (pronunciation written without slashes, e.g. "laɪv") '
        'or "SAY_AS" (words to say instead, e.g. "twenty twenty two").'
    )
    pronunciation: str


class Speaker(BaseModel):
    """A person in the script. Every turn by this speaker uses the same voice."""

    speaker_index: Optional[int] = Field(
        default=None,
        description="ID that turns use to refer to this speaker. Defaults to the "
        "speaker's position in the list (0, 1, 2...).",
    )
    name: Optional[str] = Field(
        default=None, description='Label such as "Host" or "Priya", used in messages.'
    )
    query: Optional[str] = Field(
        default=None,
        description="Keywords to find a voice: gender (male/female/nonbinary), accent, "
        "voice name, locale (en-US, en-UK, hi-IN...) or style (Conversational...). "
        "Speakers found by query always get different voices.",
    )
    voice_id: Optional[str] = Field(
        default=None,
        description="Exact Murf voice ID, e.g. en-US-natalie. Only use if known.",
    )
    locale: Optional[str] = Field(
        default=None,
        description='Default language for this speaker\'s turns, e.g. "en-US", "hi-IN".',
    )
    style: Optional[str] = Field(
        default=None,
        description='Default speaking style for this speaker, e.g. "Conversational".',
    )
    rate: Optional[int] = Field(
        default=None, ge=-50, le=50, description="Default speed, -50 to 50."
    )
    pitch: Optional[int] = Field(
        default=None, ge=-50, le=50, description="Default pitch, -50 to 50."
    )
    volume_offset: Optional[int] = Field(
        default=None,
        ge=-50,
        le=50,
        description="Only set if the user asks to change loudness. Murf volume offset "
        "for all of this speaker's audio, -50 (much quieter) to 50 (much louder); "
        "0 or unset = unchanged.",
    )
    pan: Optional[float] = Field(
        default=None,
        ge=-1,
        le=1,
        description="Stereo position: -1 = full left, 0 = center, 1 = full right. "
        "Leave unset to spread speakers slightly left/right automatically.",
    )


class Turn(BaseModel):
    """One line of the script, spoken by one speaker. Unset settings use the speaker's."""

    text: str = Field(
        description='Text to speak. Supports pauses like "[pause 0.5s]" (0.1s to 5s).'
    )
    speaker_index: int = Field(description="speaker_index of the speaker who says it.")
    locale: Optional[str] = Field(
        default=None, description="Language for this turn; overrides the speaker's."
    )
    style: Optional[str] = Field(
        default=None, description="Speaking style for this turn; overrides the speaker's."
    )
    rate: Optional[int] = Field(
        default=None, ge=-50, le=50, description="Speed for this turn, -50 to 50."
    )
    pitch: Optional[int] = Field(
        default=None, ge=-50, le=50, description="Pitch for this turn, -50 to 50."
    )
    volume_offset: Optional[int] = Field(
        default=None,
        ge=-50,
        le=50,
        description="Only set if the user asks. Extra volume offset for this turn, "
        "added to the speaker's (e.g. -20 for a whisper). Range -50 to 50.",
    )
    variation: int = Field(
        default=1,
        ge=0,
        le=5,
        description="More variation in pause, pitch and speed (0 to 5).",
    )
    audio_duration: float = Field(
        default=0.0,
        ge=0,
        description="Target duration in seconds for this turn. 0 = natural duration.",
    )
    pronunciation_dictionary: Optional[Dict[str, PronunciationOverride]] = Field(
        default=None,
        description="Custom pronunciations keyed by the word as it appears in text.",
    )
    model_version: Optional[Literal["GEN2", "GEN3"]] = Field(
        default=None,
        description="Murf synthesis model. Leave unset to use GEN3 (the default). "
        "Set GEN2 only if the user explicitly asks for Gen2.",
    )


class OutputSettings(BaseModel):
    """How the final audio file is written."""

    format: AudioFormat = "MP3"
    channels: Channels = Field(
        default="stereo",
        description='"stereo" (default; speakers can be placed left/right) or "mono".',
    )
    sample_rate: SampleRate = 44100
    subtitles: SubtitleFormat = Field(
        default="none",
        description='Only if the user asks: also save subtitles next to the audio: "srt", '
        '"vtt" or "both". If the result says timings are estimated, tell the user Murf '
        "returned no word timestamps for this model, so subtitle timing is approximate.",
    )
    zero_retention: bool = Field(
        default=False,
        description="Only if the user explicitly asks for no data retention / privacy: "
        "Murf returns the audio inline and keeps no copy. Murf lists this as an "
        "Enterprise plan feature (https://murf.ai/api/docs/enterprise); Gen3 only.",
    )


class VoiceQuery(BaseModel):
    query: Optional[str] = Field(
        default=None,
        description="Keywords: gender (male/female/nonbinary), accent, voice name, "
        "locale (en-US, en-UK, es-ES...) or style (Conversational, Narration...).",
    )
    voice_id: Optional[str] = Field(
        default=None, description="Exact Murf voice ID to look up, e.g. en-US-natalie."
    )
