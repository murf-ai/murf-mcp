import pytest

from murf_mcp.model import Speaker, Turn
from murf_mcp.planning import RequestError, plan_request
from murf_fakes import default_voices, make_voice


@pytest.fixture
def voices():
    return default_voices()


def _problems(speakers, turns, voices, **kwargs):
    with pytest.raises(RequestError) as info:
        plan_request(speakers, turns, voices, **kwargs)
    return info.value.problems


def test_simple_request(voices):
    resolved, plans = plan_request(
        [Speaker(voice_id="en-US-ken")], [Turn(text="Hello.", speaker_index=0)], voices
    )
    assert resolved[0].voice_id == "en-US-ken"
    assert plans[0].rate == 0 and plans[0].pitch == 0 and plans[0].volume_offset is None


def test_all_problems_are_collected(voices):
    speakers = [
        Speaker(voice_id="en-US-nobody"),
        Speaker(voice_id="en-US-ken"),
        Speaker(speaker_index=1, voice_id="en-UK-hazel"),
        Speaker(speaker_index=5, voice_id="ken"),
    ]
    turns = [
        Turn(text="Hi", speaker_index=9),
        Turn(text="[pause 1s] ...", speaker_index=1),
        Turn(text="Hi", speaker_index=1, locale="fr-FR"),
        Turn(text="Hi", speaker_index=1, style="Whisper"),
    ]
    problems = _problems(speakers, turns, voices)
    text = "\n".join(problems)
    assert len(problems) == 7
    assert "voice_id 'en-US-nobody' does not exist" in text and "Closest voice IDs" in text
    assert "reuses speaker_index 1" in text
    assert "both use voice en-US-ken" in text  # "ken" resolves by actor name
    assert "speaker_index 9 is not defined" in text
    assert "nothing to say" in text
    assert "locale 'fr-FR' is not supported" in text and "en-US" in text
    assert "style 'Whisper' is not available" in text and "Narration" in text


def test_error_message_is_numbered_plain_text(voices):
    with pytest.raises(RequestError) as info:
        plan_request([], [], voices)
    message = str(info.value)
    assert message.startswith("The request has 2 problem(s)")
    assert "1. speakers is empty" in message and "2. content is empty" in message


def test_query_speakers_get_distinct_voices(voices):
    voices.append(make_voice("en-US-iris", "Female"))
    speakers = [Speaker(query="female"), Speaker(query="female"), Speaker(voice_id="en-US-natalie")]
    resolved, _ = plan_request(speakers, [Turn(text="Hi", speaker_index=0)], voices)
    ids = [resolved[i].voice_id for i in range(3)]
    assert len(set(ids)) == 3
    assert ids[2] == "en-US-natalie"  # explicit IDs are reserved first
    assert all(v != "en-US-natalie" for v in ids[:2])


def test_no_voice_left(voices):
    one = [make_voice("en-US-solo")]
    problems = _problems([Speaker(), Speaker()], [Turn(text="Hi", speaker_index=0)], one)
    assert len(problems) == 1 and problems[0].startswith("speaker 1: no unused voice left")
    problems = _problems([Speaker(query="female"), Speaker(query="female")], [Turn(text="Hi", speaker_index=0)], one)
    assert "matching 'female'" in problems[0]


def test_speaker_defaults_merge_with_turn_overrides(voices):
    speakers = [
        Speaker(voice_id="en-US-natalie", locale="hi-IN", style="conversational", rate=10,
                pitch=-5, volume_offset=-10)
    ]
    turns = [
        Turn(text="One", speaker_index=0),
        Turn(text="Two", speaker_index=0, locale="EN-us", style="PROMO", rate=-20, volume_offset=-45),
    ]
    _, (first, second) = plan_request(speakers, turns, voices)
    assert (first.locale, first.style, first.rate, first.pitch) == ("hi-IN", "Conversational", 10, -5)
    assert first.volume_offset == -10
    # Locale and style are canonicalized to the catalog's spelling.
    assert (second.locale, second.style, second.rate, second.pitch) == ("en-US", "Promo", -20, -5)
    assert second.volume_offset == -50  # summed and clamped


def test_style_checked_against_the_turns_locale(voices):
    speakers = [Speaker(voice_id="en-US-natalie")]
    problems = _problems(speakers, [Turn(text="Hi", speaker_index=0, locale="hi-IN", style="Promo")], voices)
    assert "not available in hi-IN" in problems[0]


def test_audio_duration_turns_are_limited(voices):
    turn = Turn(text="word " * 700, speaker_index=0, audio_duration=10)
    problems = _problems([Speaker(voice_id="en-US-ken")], [turn], voices)
    assert "at most 3000 characters" in problems[0]


def test_zero_retention_rejects_gen2_turns(voices):
    turns = [Turn(text="Hi", speaker_index=0, model_version="GEN2"), Turn(text="Yo", speaker_index=0, model_version="GEN3")]
    problems = _problems([Speaker(voice_id="en-US-ken")], turns, voices, zero_retention=True)
    assert len(problems) == 1 and "content[0]" in problems[0] and "GEN3 only" in problems[0]
    plan_request([Speaker(voice_id="en-US-ken")], turns, voices)  # fine without it


@pytest.mark.parametrize(
    "count, explicit, expected",
    [
        (1, {}, [0.0]),
        (2, {}, [-0.3, 0.3]),
        (3, {}, [-0.3, 0.0, 0.3]),
        (2, {0: -1.0}, [-1.0, 0.3]),
        (2, {0: 0.0, 1: 0.0}, [0.0, 0.0]),
    ],
)
def test_pan_assignment(voices, count, explicit, expected):
    ids = ["en-US-natalie", "en-US-ken", "en-UK-hazel"]
    speakers = [Speaker(voice_id=ids[i], pan=explicit.get(i)) for i in range(count)]
    resolved, _ = plan_request(speakers, [Turn(text="Hi", speaker_index=0)], voices)
    assert [resolved[i].pan for i in range(count)] == expected


def test_custom_speaker_indexes(voices):
    speakers = [Speaker(speaker_index=10, voice_id="en-US-ken"), Speaker(speaker_index=3, voice_id="en-UK-hazel")]
    resolved, plans = plan_request(speakers, [Turn(text="Hi", speaker_index=3)], voices)
    assert plans[0].speaker.voice_id == "en-UK-hazel"
    assert resolved[3].pan == -0.3 and resolved[10].pan == 0.3  # spread by index order


def test_turns_are_checked_against_their_models_catalog(voices):
    # GEN2's catalog lists ken without the Narration style, and has no hazel.
    gen2 = [make_voice("en-US-ken", "Male", {"en-US": ["Conversational"]}), *voices[:1]]
    catalogs = {"GEN3": voices, "GEN2": gen2}
    speakers = [Speaker(voice_id="en-US-ken"), Speaker(voice_id="en-UK-hazel")]
    turns = [
        Turn(text="Narrated on Gen3.", speaker_index=0, style="Narration"),
        Turn(text="Narrated on Gen2.", speaker_index=0, style="Narration", model_version="GEN2"),
        Turn(text="Hazel on Gen3.", speaker_index=1),
        Turn(text="Hazel on Gen2.", speaker_index=1, model_version="GEN2"),
    ]
    problems = _problems(
        speakers, turns, voices, turn_models=["GEN3", "GEN2", "GEN3", "GEN2"], catalogs=catalogs
    )
    assert len(problems) == 2
    assert "content[1]" in problems[0] and "style 'Narration' is not available" in problems[0]
    assert "content[3]" in problems[1] and "not available for model GEN2" in problems[1]
    assert "recommend_or_search_voices using model_version GEN2" in problems[1]

    # A speaker whose first turn uses GEN2 is looked up in GEN2's catalog.
    only_gen2 = _problems(
        [Speaker(voice_id="en-UK-hazel")], [Turn(text="Hi.", speaker_index=0)], voices,
        turn_models=["GEN2"], catalogs=catalogs,
    )
    assert only_gen2[0].startswith("speaker 0: voice_id 'en-UK-hazel' does not exist for model GEN2.")


def test_speakers_resolve_in_their_turns_model(voices):
    # A voice that only GEN2 has is found when the speaker's turns use GEN2.
    gen2 = [*voices, make_voice("en-US-oldtimer", "Male")]
    resolved, plans = plan_request(
        [Speaker(voice_id="en-US-oldtimer")],
        [Turn(text="Hi.", speaker_index=0, model_version="GEN2")],
        voices,
        turn_models=["GEN2"],
        catalogs={"GEN3": voices, "GEN2": gen2},
    )
    assert resolved[0].voice_id == "en-US-oldtimer" and len(plans) == 1


def test_requests_longer_than_the_audio_cap_are_refused(monkeypatch):
    from murf_mcp import config
    from murf_mcp.planning import check_length, estimate_minutes

    monkeypatch.setattr(config, "MAX_AUDIO_MINUTES", 30)
    fits = [Turn(text="word " * 5_000, speaker_index=0)]  # 25k chars, ~25 min
    check_length(fits)
    too_long = fits + [Turn(text="more " * 2_000, speaker_index=0)]  # +10 min
    with pytest.raises(RequestError, match="at most 30 minutes"):
        check_length(too_long)
    assert estimate_minutes([Turn(text="hi [pause 5s]", speaker_index=0, audio_duration=120)]) == 2
