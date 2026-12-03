"""Voice search and formatting against a snapshot of the real Murf gen3 voice catalog."""

import json
import random
import re
from pathlib import Path
from typing import List, Set

import pytest
from murf import ApiVoice
from murf.core.unchecked_base_model import construct_type

from murf_mcp.utils import format_voices, search_voice

FIXTURE = Path(__file__).parent / "fixtures" / "voices_sample.json"


@pytest.fixture(scope="module")
def voices() -> List[ApiVoice]:
    # construct_type is how the Murf SDK itself parses API responses (camelCase aliases).
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    return [construct_type(type_=ApiVoice, object_=item) for item in raw]


def ids(found: List[ApiVoice]) -> List[str]:
    return [v.voice_id or "" for v in found]


def supports(voice: ApiVoice, locale: str) -> bool:
    return voice.locale == locale or locale in (voice.supported_locales or {})


def primary_styles(voice: ApiVoice) -> Set[str]:
    details = (voice.supported_locales or {})[voice.locale or ""]
    return set(details.available_styles or [])


def pick_unused(voices: List[ApiVoice], queries: List[str]) -> List[str]:
    """Mimic planning.resolve_speakers: each speaker takes the first voice not yet used."""
    used: List[str] = []
    for query in queries:
        candidates = search_voice(voices, query=query, max_results=len(voices))
        used.append(next(v.voice_id for v in candidates if v.voice_id not in used))
    return used


# --- locale and language -------------------------------------------------------


def test_male_hi_in_prefers_native_hindi_males(voices):
    found = search_voice(voices, query="male hi-IN", max_results=len(voices))
    natives = [v for v in voices if v.locale == "hi-IN" and v.gender == "Male"]
    assert {v.voice_id for v in found[: len(natives)]} == {v.voice_id for v in natives}
    # Multilingual voices that support hi-IN follow; voices without hi-IN are excluded.
    assert all(v.gender == "Male" and supports(v, "hi-IN") for v in found)
    assert "en-US-wayne" in ids(found)[len(natives) :]


def test_female_en_us_gives_distinct_native_voices_per_speaker(voices):
    found = search_voice(voices, query="female en-US", max_results=5)
    assert all(v.locale == "en-US" and v.gender == "Female" for v in found)

    first, second = pick_unused(voices, ["female en-US", "female en-US"])
    assert first != second
    assert all(v.startswith("en-US-") for v in (first, second))


@pytest.mark.parametrize(
    ("query", "locales"),
    [
        ("hindi", {"hi-IN"}),
        ("japanese", {"ja-JP"}),
        ("spanish", {"es-ES", "es-MX"}),
        ("indian english", {"en-IN"}),
        ("canadian french", {"fr-CA"}),
        ("british", {"en-UK"}),
        ("american", {"en-US"}),
        ("en_us", {"en-US"}),
        ("EN-gb", {"en-UK"}),
        ("hinglish", {"hi-IN"}),  # only Ayushi supports hi-LATN; her primary locale is hi-IN
    ],
)
def test_language_and_locale_words(voices, query, locales):
    assert search_voice(voices, query=query)[0].locale in locales


@pytest.mark.parametrize(
    ("query", "locales", "gender"),
    [
        ("british male", {"en-UK"}, "Male"),
        ("spanish female", {"es-ES", "es-MX"}, "Female"),
        ("Indian English woman", {"en-IN"}, "Female"),
    ],
)
def test_language_with_gender(voices, query, locales, gender):
    found = search_voice(voices, query=query, max_results=3)
    assert all(v.locale in locales and v.gender == gender for v in found)


def test_unknown_region_falls_back_to_language(voices):
    assert search_voice(voices, query="es-AR")[0].locale in {"es-ES", "es-MX"}


def test_native_locale_beats_multilingual_voice_with_more_matches(voices):
    # Josephine (de-DE) supports en-UK with Calm, but native en-UK voices come first.
    found = search_voice(voices, query="young female en-UK calm", max_results=4)
    assert ids(found)[0] == "en-UK-ruby"
    assert all(v.locale == "en-UK" for v in found)


# --- styles ---------------------------------------------------------------------


def test_style_query_ranks_voices_with_that_style(voices):
    found = search_voice(voices, query="narration", max_results=10)
    assert all("Narration" in primary_styles(v) for v in found)


def test_multi_word_style(voices):
    assert ids(search_voice(voices, query="Newscast Formal"))[0] == "en-US-natalie"


def test_style_case_insensitive(voices):
    found = search_voice(voices, query="male newscast", max_results=5)
    assert all({"Newscast", "NewsCast"} & primary_styles(v) for v in found)


def test_style_must_exist_in_requested_locale(voices):
    found = search_voice(voices, query="calm hindi", max_results=2)
    assert {v.voice_id for v in found} == {"hi-IN-shaan", "hi-IN-shweta"}


# --- names and IDs ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"query": "natalie"}, "en-US-natalie"),
        ({"query": "Rahul"}, "hi-IN-rahul"),
        ({"query": "hi-IN-kabir"}, "hi-IN-kabir"),
        ({"voice_id": "en-US-natalie"}, "en-US-natalie"),
        ({"voice_id": "EN-us-NATALIE"}, "en-US-natalie"),
        ({"voice_id": "natalie"}, "en-US-natalie"),
        ({"voice_id": "Jong-su"}, "ko-KR-jong-su"),
        ({"voice_id": "adelie"}, "fr-FR-adélie"),
    ],
)
def test_exact_name_and_voice_id(voices, kwargs, expected):
    assert ids(search_voice(voices, **kwargs))[0] == expected


def test_voice_id_lookup_returns_single_voice(voices):
    assert ids(search_voice(voices, voice_id="natalie", max_results=5)) == ["en-US-natalie"]


def test_name_outranks_other_criteria(voices):
    assert ids(search_voice(voices, query="narration ruby"))[0] == "en-UK-ruby"


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"query": "natlie"}, "en-US-natalie"),
        ({"query": "Samanta"}, "en-US-samantha"),
        ({"voice_id": "en-US-natlie"}, "en-US-natalie"),
    ],
)
def test_typo_tolerance_for_names(voices, kwargs, expected):
    assert ids(search_voice(voices, **kwargs))[0] == expected


def test_typo_tolerance_for_other_words(voices):
    found = search_voice(voices, query="femal spansh narator", max_results=3)
    assert all(v.gender == "Female" and v.locale in {"es-ES", "es-MX"} for v in found)
    assert search_voice(voices, query="hindii")[0].locale == "hi-IN"


def test_short_tokens_are_not_fuzzy_matched(voices):
    # "en" must not act as a wildcard that matches every English voice or name.
    assert ids(search_voice(voices, query="en", max_results=3)) == ids(
        search_voice(voices, max_results=3)
    )


# --- filters and fallbacks -----------------------------------------------------------


@pytest.mark.parametrize(
    ("query", "gender"),
    [("female", "Female"), ("male", "Male"), ("man", "Male"), ("non-binary", "NonBinary")],
)
def test_gender_is_a_hard_filter(voices, query, gender):
    found = search_voice(voices, query=query, max_results=len(voices))
    assert found and all(v.gender == gender for v in found)


def test_unsatisfiable_locale_is_relaxed_before_gender(voices):
    # The only non-binary voice is en-US; asking for Hindi still returns it.
    assert ids(search_voice(voices, query="nonbinary hindi")) == ["en-US-river"]


@pytest.mark.parametrize("query", [None, "", "   ", "xyzzy plugh", "voice with"])
def test_always_returns_something(voices, query):
    assert len(search_voice(voices, query=query, max_results=3)) == 3


def test_empty_voices_raises():
    with pytest.raises(ValueError):
        search_voice([], query="male")


def test_max_results(voices):
    assert len(search_voice(voices, query="male")) == 1
    assert len(search_voice(voices, query="female", max_results=4)) == 4
    females = sum(v.gender == "Female" for v in voices)
    assert len(search_voice(voices, query="female", max_results=500)) == females


def test_ranking_is_deterministic_and_order_independent(voices):
    queries = ["male hi-IN", "female en-US", "narration", "", "british", "natlie"]
    expected = [ids(search_voice(voices, query=q, max_results=len(voices))) for q in queries]
    shuffled = list(voices)
    random.Random(7).shuffle(shuffled)
    for _ in range(3):
        for source in (voices, shuffled):
            got = [ids(search_voice(source, query=q, max_results=len(voices))) for q in queries]
            assert got == expected


# --- formatting ------------------------------------------------------------------------


def test_format_voices_content(voices):
    natalie = search_voice(voices, voice_id="en-US-natalie")[0]
    text = format_voices([natalie])
    lines = text.splitlines()
    assert lines[0] == "Natalie (F) | voice_id: en-US-natalie | Female | Young Adult"
    assert lines[1].startswith("  en-US (English (US & Canada)): Angry, Conversational")
    assert "Newscast Formal" in lines[1]
    assert lines[2] == "  +40 more locales:"
    assert lines[3].startswith("    same styles: bg-BG, bn-IN")
    assert "    Promo: fr-FR" in lines
    # Every supported locale is listed exactly once.
    listed = re.findall(r"\b[a-z]{2}-[A-Z]{2,}\b", text.split("\n", 1)[1])
    assert sorted(listed) == sorted(natalie.supported_locales or {})


def test_format_voices_is_compact(voices):
    text = format_voices(voices)
    assert len(text) < 300 * len(voices)  # the old one-line-per-locale listing was ~5x larger
    assert all(len(block.splitlines()) <= 8 for block in text.split("\n\n"))


def test_format_single_locale_voice(voices):
    text = format_voices(search_voice(voices, voice_id="hi-IN-shweta"))
    assert text == (
        "Shweta (F) | voice_id: hi-IN-shweta | Female | Middle-Aged\n"
        "  hi-IN (Hindi (India)): Calm, Conversational, Promo, Sad"
    )


def test_format_deduplicates_styles(voices):
    # The API lists Alia's Promo style twice.
    text = format_voices(search_voice(voices, voice_id="en-IN-alia"))
    assert text.endswith("en-IN (English (India)): Documentary, Narration, Promo")


def test_format_empty():
    assert format_voices([]) == "No voices available."


async def test_search_uses_the_requested_models_catalog(fake_murf, service, monkeypatch):
    from murf_mcp import server
    from murf_fakes import make_voice

    monkeypatch.setattr(server, "murf", service)
    fake_murf.voices_by_model["gen2"] = [make_voice("en-US-oldtimer", "Male")]
    gen2 = await server.recommend_or_search_voices(
        speakers=[server.VoiceQuery(query="male")], model_version="GEN2"
    )
    assert gen2.startswith("Recommended GEN2 voices") and "en-US-oldtimer" in gen2
    default = await server.recommend_or_search_voices(speakers=[server.VoiceQuery(query="male")])
    assert default.startswith("Recommended GEN3 voices") and "en-US-oldtimer" not in default
