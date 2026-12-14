#!/usr/bin/env python3
"""
Pre-translates Launch Library mission-purpose fields (description, type, program, agencies)
into every language the site supports, using the Gemini API, and writes
mission-purpose-gemini.json at the repo root.

index.html reads that file in the visitor's browser. The API key never goes in the page:
it lives in the GitHub Actions secret GEMINI_API_KEY and is only used on GitHub's servers.

If GEMINI_API_KEY is missing, this script exits 0 and leaves the existing JSON untouched
so a missing secret cannot break the share-card job that runs in the same workflow.

No dependencies beyond the Python standard library.
"""

import hashlib
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

OUTPUT_PATH = Path(__file__).parent / "mission-purpose-gemini.json"

# limit=7 matches index.html's own dbMissions = dbMissions.slice(0, 7) - the site never shows
# more than the 7 nearest upcoming launches, so translating further-out ones the UI never
# displays was pure wasted Gemini quota.
LL2_UPCOMING_URL = "https://ll.thespacedevs.com/2.2.0/launch/upcoming/?lsp__id=121&limit=7&mode=detailed"
# Past-launches strip on the site is a rolling 12 months, not "last 50" (see
# PAST_LAUNCH_WINDOW_MS / fetchPreviousLaunchPages in index.html) - a flat limit=50 here left
# ~70% of the cards the site can actually show (confirmed live: 111 of 161) permanently
# uncovered, since a mission that ages out of the 50 most recent never gets picked up by any
# future run either. Paginated the same way the site itself does: 100/page, net__gte cutoff,
# capped at 3 pages (300 launches - well over what a rolling year contains) as a quota guard.
LL2_PREVIOUS_URL = "https://ll.thespacedevs.com/2.2.0/launch/previous/?lsp__id=121&mode=detailed"
PAST_LAUNCH_WINDOW_DAYS = 365
LL2_PREVIOUS_PAGE_LIMIT = 100
LL2_PREVIOUS_MAX_PAGES = 3

GENERIC_DESCRIPTION = "SpaceX operational launch deployment mission."
# gemini-2.0-flash is retired for new AI Studio keys (HTTP 404). Prefer 3.8 Flash
# (the current public Flash). Also try 4.8 if a studio screen lists that id.
_DEFAULT_MODELS = [
    os.environ.get("GEMINI_MODEL") or "gemini-3.8-flash",
    "gemini-4.8-flash",
    "gemini-flash-latest",
    "gemini-3.7-flash",
    "gemini-3.6-flash",
]
GEMINI_MODELS = []
for _name in _DEFAULT_MODELS:
    if _name and _name not in GEMINI_MODELS:
        GEMINI_MODELS.append(_name)
# Mistral, last in the list: asked only when every Gemini model is overloaded or out of quota (2026-10-14: Gemini's
# free models answered almost nothing for two days). Same prompts, same JSON answers (generate() turns them into
# Gemini's shape). Its key is MISTRAL_API_KEY in GitHub Secrets; without it, Gemini alone as before.
MISTRAL_PREFIX = "mistral:"
MISTRAL_API_KEY = (os.environ.get("MISTRAL_API_KEY") or "").strip()
if MISTRAL_API_KEY:
    GEMINI_MODELS.append(MISTRAL_PREFIX + (os.environ.get("MISTRAL_MODEL") or "mistral-large-latest"))
_active_model = GEMINI_MODELS[0]

# The account's actual free-tier ceiling (confirmed live in AI Studio's rate-limit page) is 5
# requests/minute PER MODEL - i.e. one request every 12s, minimum. The old 4s pacing was 3x
# faster than that, so it was guaranteed to trip a 429 on every run regardless of how much
# headroom the quota actually had - not an external "high demand" problem, our own request
# rate was structurally too fast. 13s leaves a 1s margin per call.
GEMINI_CALL_PACING_SECONDS = 13


class GeminiAuthError(RuntimeError):
    """API key rejected — do not keep calling."""


class GeminiQuotaExceededError(RuntimeError):
    """Free-tier daily request quota is exhausted (HTTP 429 with "exceeded your current
    quota", distinct from a transient rate-limit 429) - every remaining call this run would
    fail identically, so retrying (per-attempt backoff, then the next fallback model) just
    burns hours for nothing. Confirmed live: a run that hit this kept retrying for 5.5 hours
    and translated almost nothing. The right response is to stop the whole run immediately
    and let the next scheduled run (quota resets daily) pick up where this one left off."""


class GeminiUnavailableError(GeminiQuotaExceededError):
    """Gemini itself is not answering - a call already tried every model, several times each, and got only "503 high
    demand" / timeouts (2026-10-12: a run spent 30+ minutes retrying one call after another this way and translated
    nothing). Handled as the quota is (a subclass, so every place that stops on it stops on this too): what is done is
    saved, the run stops, the next scheduled run tries again."""


def gemini_outage(error) -> bool:
    text = str(error).lower()
    return any(s in text for s in ("http 500", "http 502", "http 503", "http 504", "unavailable", "high demand",
                                   "overloaded", "timed out"))


# The free quota is per model and per day (20 requests each - 2026-10-13: "limit: 20"). A model whose quota is used up
# is left for the rest of the run and the next one is asked - the run used to stop at the first model's limit, leaving
# the other models' quota unused while descriptions (the SDA launches' "ששוגרה") waited for days.
_models_out_of_quota = set()


def models_in_order() -> list:
    order = [_active_model] + [m for m in GEMINI_MODELS if m != _active_model]
    left = [m for m in order if m in GEMINI_MODELS and m not in _models_out_of_quota]
    if not left:
        raise GeminiQuotaExceededError("Gemini free-tier quota exhausted on every model")
    return left


def quota_used_up(model: str) -> None:
    _models_out_of_quota.add(model)
    print(f"Model {model}: today's free quota is used up; trying another.", file=sys.stderr)


# a call that failed with every model: every model's quota used up, or Gemini being down, ends the run (both handled as
# GeminiQuotaExceededError by the callers); anything else is this one call's problem (its caller skips it and goes on)
def gemini_give_up(last_error):
    if all(m in _models_out_of_quota for m in GEMINI_MODELS):
        raise GeminiQuotaExceededError(f"Gemini free-tier quota exhausted on every model: {last_error}")
    # Mistral is asked only after every Gemini model failed - its key being rejected leaves Gemini's outage as the answer
    if gemini_outage(last_error) or "Mistral key rejected" in str(last_error):
        raise GeminiUnavailableError(f"Gemini is not answering this run ({last_error}) - stopping, the next run tries again")
    raise RuntimeError(last_error)


# a model Gemini says doesn't exist (404) is not asked again this run
def drop_model(model: str) -> None:
    if model in GEMINI_MODELS and len(GEMINI_MODELS) > 1:
        GEMINI_MODELS.remove(model)


def gemini_url(model: str) -> str:
    return f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


# One request to a model - Gemini's own API, or Mistral's for a "mistral:" model - answered in Gemini's shape
# ({"candidates": [{"content": {"parts": [{"text": ...}]}}]}), so every caller reads it the same way.
def generate(model: str, payload: bytes, api_key: str, timeout: int) -> dict:
    if model.startswith(MISTRAL_PREFIX):
        body = json.loads(payload.decode("utf-8"))
        cfg = body.get("generationConfig") or {}
        request = {
            "model": model[len(MISTRAL_PREFIX):],
            "messages": [{"role": "user", "content": body["contents"][0]["parts"][0]["text"]}],
            "temperature": cfg.get("temperature", 0.2),
            "max_tokens": cfg.get("maxOutputTokens", 8192),
            "response_format": {"type": "json_object"},
        }
        req = urllib.request.Request(
            "https://api.mistral.ai/v1/chat/completions",
            data=json.dumps(request).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "application/json",
                     "Authorization": "Bearer " + MISTRAL_API_KEY, "User-Agent": "spacexfantracker-gemini-purpose/1.0"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                # a rejected Mistral key must not stop the run the way a rejected Gemini key does - only Mistral is
                # left out (the callers drop a 404 model)
                raise urllib.error.HTTPError(e.url, 404, "Mistral key rejected", e.headers, io.BytesIO(b"Mistral key rejected"))
            raise
        content = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        return {"candidates": [{"content": {"parts": [{"text": content}]}}]}
    req = urllib.request.Request(
        gemini_url(model),
        data=payload,
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
            "User-Agent": "spacexfantracker-gemini-purpose/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))

# Must match MISSION_PURPOSE_I18N in index.html (except en, and iw which is the same as he).
LANG_NAMES = {
    "he": "Hebrew",
    "es": "Spanish",
    "fr": "French",
    "de": "German",
    "ru": "Russian",
    "zh": "Simplified Chinese",
    "it": "Italian",
    "cs": "Czech",
    "sv": "Swedish",
    "nl": "Dutch",
    "da": "Danish",
    "pt": "Portuguese",
    "pl": "Polish",
    "hi": "Hindi",
    "ar": "Arabic",
    "tr": "Turkish",
}

# Hebrew first and on its own - the site's main language gets the first, smallest request for every text, so it is
# translated even when Gemini is overloaded and the bigger requests after it fail (2026-10-13: whole runs lost to 503s
# and timeouts). Then the others in two batches, so one Gemini reply stays small enough to parse reliably.
LANG_BATCHES = [
    ["he"],
    ["es", "fr", "de", "ru", "zh", "it", "cs"],
    ["sv", "nl", "da", "pt", "pl", "hi", "ar", "tr"],
]

# Same forms the site already uses in STARSHIP_I18N / STARLINK_I18N.
STARSHIP_TERM = {
    "he": "סטארשיפ", "es": "Starship", "fr": "Starship", "de": "Starship",
    "ru": "Старшип", "zh": "星舰", "it": "Starship", "cs": "Starship",
    "sv": "Starship", "nl": "Starship", "da": "Starship", "pt": "Starship",
    "pl": "Starship", "hi": "स्टारशिप", "ar": "ستارشيب", "tr": "Starship",
}
STARLINK_TERM = {
    "he": "סטארלינק", "es": "Starlink", "fr": "Starlink", "de": "Starlink",
    "ru": "Старлинк", "zh": "星链", "it": "Starlink", "cs": "Starlink",
    "sv": "Starlink", "nl": "Starlink", "da": "Starlink", "pt": "Starlink",
    "pl": "Starlink", "hi": "स्टारलिंक", "ar": "ستارلينك", "tr": "Starlink",
}
# he: "פלקון כבד" per explicit user request - the literal Hebrew translation of "Heavy" (not a
# phonetic transliteration). Without pinning this, Gemini picked its own transliteration
# ("פלקון האווי") instead, the same inconsistency "Falcon 9" had before it was pinned.
FALCON_HEAVY_TERM = {
    "he": "פלקון כבד", "es": "Falcon Heavy", "fr": "Falcon Heavy", "de": "Falcon Heavy",
    "ru": "Фалкон Хэви", "zh": "猎鹰重型", "it": "Falcon Heavy", "cs": "Falcon Heavy",
    "sv": "Falcon Heavy", "nl": "Falcon Heavy", "da": "Falcon Heavy", "pt": "Falcon Heavy",
    "pl": "Falcon Heavy", "hi": "फाल्कन हेवी", "ar": "فالكون هيفي", "tr": "Falcon Heavy",
}
# Pins the noun "launch" (a ROCKET launch, not a product/service launch) only for languages
# where a live mistranslation was actually confirmed - Hebrew's own word for "launch" defaults
# to "השקה" (product launch) instead of "שיגור" (rocket launch) when a generic MT engine
# translates it with no domain context, confirmed live in the update-log feature this pins for.
# Other languages are left to the model's own judgment in UPDATE_PROMPT's general instruction
# below rather than guessing at a term with no confirmed issue to fix.
LAUNCH_NOUN_TERM = {
    "he": "שיגור",
}

PROMPT = """You translate SpaceX launch-library mission fields from English into several languages.

Return ONLY valid JSON. Top-level keys must be exactly these language codes:
{lang_keys}

Each language value must be an object with exactly these keys:
description, missionType, programStr, agenciesStr

Rules:
- Natural, accurate translation. Do not translate word-by-word.
- zh must be Simplified Chinese.
- Keep these as-is in every language (do not translate or respell them): SpaceX, Falcon, Falcon 9, Falcon Heavy, Dragon, Crew Dragon, Starshield, Starfall, USSF, NASA, NOAA, NRO, GPS, LEO, MEO, GEO, GTO, ISS, VLEO, and mission codes such as USSF-153.
- For "Starship" use exactly: {starship_terms}
- For "Starlink" use exactly: {starlink_terms}
- Program names, exactly as the site already shows them (keep any other program name as it is): {program_terms}
- "satellite bus" is the satellite platform/chassis, NEVER a road vehicle. Translate that meaning in each language (Hebrew: פלטפורמת הלוויין).
- "classified" means secret/restricted, not "sorted". "splashdown" is a water landing. "rideshare" is a shared launch.
- In Hebrew, ALWAYS translate "booster" as "בוסטר" (definite "הבוסטר", plural "בוסטרים", "side boosters" as "הבוסטרים הצדדיים"), NEVER "מאיץ".
- These descriptions are written before the launch, often from a template. "launched by X" / "launched for X" says whose
  mission it is (who runs or orders it), NOT that it has already flown: translate it as the mission of X / for X (Hebrew:
  "משימה מסווגת של הסוכנות לפיתוח החלל (SDA) עבור..."), never in the past tense. Use the past tense only where the
  English itself reports something that already happened (e.g. "was launched on 3 May 2024", "previously flew").
- Ordinary English words inside a mission's name are translated, only the name's own codes and brands stay as they
  are: "Tranche 2 Transport Layer" -> Hebrew "שכבת התעבורה של Tranche 2", "Tracking Layer" -> "שכבת המעקב".
- Empty English input must stay an empty string in every language.
- Do not add labels, markdown, or commentary.

English:
description: {description}
missionType: {missionType}
programStr: {programStr}
agenciesStr: {agenciesStr}
"""

# Mission NAMES are translated separately from the description/type/program/agencies block
# above, and kept in their own top-level "names" map (see main()) keyed by a hash of the name
# itself, not the description - many different missions (every "Starlink Group X-Y" batch)
# share the exact same description, so a description-keyed entry can't also hold a
# mission-specific name without one mission's name leaking onto another's card/modal title.
# Batched (many names in ONE call, not one call per name) for the same reason the description
# batches above are: this is called once or twice per workflow run, not once per launch.
NAME_PROMPT = """You translate SpaceX launch/mission names from English into several languages,
for use as a short UI title (a card heading or modal title), not prose.

Return ONLY valid JSON. Top-level keys must be exactly these language codes:
{lang_keys}

Each language value must be a JSON ARRAY of exactly {count} strings - the translations, in the
SAME ORDER as the numbered names below (item 1's translation first, item 2's second, and so on).
Do not skip, merge, or reorder any entry, and do not repeat the original name anywhere in the
output - only the translated string for each position.

Rules:
- Translate ordinary descriptive words naturally (e.g. "Group", "Mission", "Dedicated",
  "Rideshare", "Transport Layer", "Constellation", "Flight").
- Vehicle/spacecraft family names - Falcon, Falcon 9, Dragon, Crew Dragon, Cygnus - SHOULD be
  translated/transliterated naturally into each language's own conventional spelling (e.g.
  Hebrew "פלקון 9"), the same way the rest of this site already renders them. Do NOT leave them
  in English.
- Do NOT translate, transliterate, or respell the brand name "SpaceX", or alphanumeric
  mission/satellite designations and product names - keep these exactly as-is in every language:
  SpaceX, O3b, mPower, and any code-like token such as USSF-153, NROL-95, SDA, GPS, CRS-2,
  SpX-35, NG-25.
- zh must be Simplified Chinese.
- For "Starship" use exactly: {starship_terms}
- For "Starlink" use exactly: {starlink_terms}
- For "Falcon Heavy" use exactly: {falcon_heavy_terms}
- Do not add labels, markdown, or commentary.
{examples_block}
Names:
{names_block}
"""

# Translation memory for NAME_PROMPT. Each name was translated on its own, whenever it first
# appeared, so the same term could come out differently from one name to the next - "SDA Tranche 1
# Transport Layer A" kept "Tranche" in Hebrew while "SDA Tranche 2 Transport Layer D", translated
# later, got "טראנץ'" (reported live). Instead of fixing terms one by one, every batch is shown
# how the site already translated the most similar names, and told to word the same terms the same way.
NAME_EXAMPLES_INTRO = """
Translations this site ALREADY shows for related names. Word the same terms exactly the same way
in your translations (a term kept in English there stays in English; a term translated there is
translated the same way), so names read consistently across the site:
"""
# Words too common to say two names are related (every name has a rocket, most have numbers)
NAME_EXAMPLE_STOPWORDS = {"falcon", "heavy", "starship", "flight", "mission", "and", "the", "of", "x"}
MAX_EXAMPLES_PER_NAME = 3
MAX_EXAMPLES_PER_BATCH = 24


def name_tokens(name: str) -> set:
    return {t for t in re.findall(r"[a-z][a-z0-9]+", name.lower()) if t not in NAME_EXAMPLE_STOPWORDS}


def pick_name_examples(names: list, names_store: dict) -> list:
    """[(english, {lang: translation})] - the stored names that share the rarest words with the
    names about to be translated. Only entries that know their English original ("en") can be matched."""
    known = [(e["en"], e) for e in names_store.values()
             if isinstance(e, dict) and isinstance(e.get("en"), str) and e["en"] not in names]
    if not known:
        return []
    doc_freq = {}
    known_tokens = []
    for en, entry in known:
        toks = name_tokens(en)
        known_tokens.append(toks)
        for t in toks:
            doc_freq[t] = doc_freq.get(t, 0) + 1
    picked = []
    seen = set()
    for name in names:
        toks = name_tokens(name)
        scored = []
        for (en, entry), ktoks in zip(known, known_tokens):
            shared = toks & ktoks
            if shared:
                scored.append((sum(1.0 / doc_freq[t] for t in shared), en, entry))
        scored.sort(key=lambda x: -x[0])
        for _, en, entry in scored[:MAX_EXAMPLES_PER_NAME]:
            if en not in seen:
                seen.add(en)
                picked.append((en, entry))
    return picked[:MAX_EXAMPLES_PER_BATCH]


def name_examples_block(examples: list, langs: list) -> str:
    lines = []
    for en, entry in examples:
        shown = [f"{lang}: {entry[lang]}" for lang in langs if isinstance(entry.get(lang), str) and entry[lang].strip()]
        if shown:
            lines.append(f"- {en}\n  " + "\n  ".join(shown))
    return (NAME_EXAMPLES_INTRO + "\n".join(lines) + "\n") if lines else ""


# Official update-log entries for a launch (Launch Library's launch.updates[].comment - terse
# operations-log lines like "NET Sep 22, TBC." or "GO for launch.") shown in the site's
# "Pre-Launch Updates" popup (renderModalUpdates in index.html, Starship flights only - see
# is_starship_launch below). Same array-indexed response shape as NAME_PROMPT and for the same
# reason (a JSON-key-per-entry format risks truncating a large batch past maxOutputTokens).
# The programs a launch belongs to (LL2 launch.program[] - Artemis, Commercial Crew, Starlink...), shown in the
# site's "Program" tile and its card (openProgramModal in index.html): each program's name and its description,
# sent as one numbered list (name, description, name, description...). Same array response shape as UPDATE_PROMPT.
PROGRAM_PROMPT = """You translate the names and descriptions of spaceflight programs (SpaceX, NASA, US Space
Force and other space-agency programs) from English into several languages, for an information card on a
rocket-launch tracking website.

Return ONLY valid JSON. Top-level keys must be exactly these language codes:
{lang_keys}

Each language value must be a JSON ARRAY of exactly {count} strings - the translations, in the
SAME ORDER as the numbered entries below. Do not skip, merge, or reorder any entry.

Rules:
- Natural, accurate, fluent translation - not word-for-word. Entries alternate: a program NAME, then that
  program's DESCRIPTION. Translate a name the way that language's press refers to the program (keep a brand
  or proper name such as Artemis, Gemini or Apollo in its usual form for that language).
- "launch" ALWAYS means a ROCKET launch, never a product launch.{launch_term_note}
- Keep as-is, untranslated, in every language: SpaceX, NASA, ESA, JAXA, ULA, Falcon 9, Falcon Heavy, Dragon,
  Crew Dragon, Cygnus, ISS, and acronyms / codes (CRS, NSSL, SDA, CLPS...).
- "Starship": {starship_terms}
- "Starlink": {starlink_terms}
- zh must be Simplified Chinese.
- Write each translation ONLY in its own language's alphabet (plus the names / acronyms kept as they are).
- Do not add labels, markdown, or commentary.

Entries:
{entries_block}
"""


# The hand-written program cards (program-profiles.json - overview paragraphs, milestones, SpaceX's role, fact
# values) shown in the site's Program card. Same array response shape; long texts, so fewer languages per call.
PROFILE_PROMPT = """You translate the texts of an information card about a spaceflight program (NASA, SpaceX,
US Space Force, European and commercial programs) from English into several languages, for a rocket-launch
tracking website. The entries are short fact values, milestone lines and paragraphs.

Return ONLY valid JSON. Top-level keys must be exactly these language codes:
{lang_keys}

Each language value must be a JSON ARRAY of exactly {count} strings - the translations, in the
SAME ORDER as the numbered entries below. Do not skip, merge, split, or reorder any entry.

Rules:
- Natural, accurate, fluent translation in the style of a good encyclopedia or science magazine - not
  word-for-word. Keep every fact, number and date exactly as in the source; add nothing.
- "launch" ALWAYS means a ROCKET launch, never a product launch.{launch_term_note}
- Keep as-is, untranslated, in every language: SpaceX, NASA, ESA, JAXA, CSA, NOAA, Roscosmos, Falcon 9, Falcon
  Heavy, Dragon, Crew Dragon, Cargo Dragon, Cygnus, Starliner, Orion, SLS, Raptor, Sentinel, GOES, GPS, ISS and
  other acronyms, codes and mission names (Ax-1, Crew-1, IM-1, CRS-21...). Company names stay as they are.
- A fact value that is only names, numbers or units (e.g. "NASA", "~400 km", "33 + 6 Raptor") stays the same,
  apart from writing numbers and units the way the language does.
- "Starship": {starship_terms}
- "Starlink": {starlink_terms}
- zh must be Simplified Chinese.
- Write each translation ONLY in its own language's alphabet (plus the names / acronyms kept as they are).
- Do not add labels, markdown, or commentary.

Entries:
{entries_block}
"""


UPDATE_PROMPT = """You translate short official status-update log entries for a SpaceX rocket
launch, from English into several languages, for a chronological update feed on a
launch-tracking website.

Return ONLY valid JSON. Top-level keys must be exactly these language codes:
{lang_keys}

Each language value must be a JSON ARRAY of exactly {count} strings - the translations, in the
SAME ORDER as the numbered entries below. Do not skip, merge, or reorder any entry.

Rules:
- Natural, accurate translation - not word-for-word. These are terse launch-operations log
  entries, not full sentences - expand abbreviations naturally in the translation: NET = No
  Earlier Than, TBC = To Be Confirmed, TBD = To Be Determined, "GO for launch" means the launch
  has been approved/authorized to proceed.
- CRITICAL: "launch" / "launched" / "launch window" here ALWAYS means a ROCKET launch (SpaceX
  sending a vehicle to space) - NEVER a product or service launch. Use each language's own
  correct term for a rocket launch specifically.{launch_term_note}
- zh must be Simplified Chinese.
- Keep as-is, untranslated, in every language: SpaceX, Falcon, Falcon 9, Falcon Heavy, Starship,
  Dragon, dates, times, and mission/satellite codes such as USSF-153.
- In Hebrew, ALWAYS translate "booster" as "בוסטר" ("הבוסטר", "בוסטרים"), NEVER "מאיץ".
- Do not add labels, markdown, or commentary.

Entries:
{entries_block}
"""


def call_gemini_update_batch(api_key: str, comments: list, langs: list, prompt: str = None, max_tokens: int = 8192) -> dict:
    """Same call/response shape as call_gemini_name_batch below (array of translations,
    index-matched to the input order) - see that function's own comment for why."""
    pinned = {lang: LAUNCH_NOUN_TERM[lang] for lang in langs if lang in LAUNCH_NOUN_TERM}
    launch_term_note = (
        " Specifically: " + ", ".join(f"{lang}={term}" for lang, term in pinned.items())
        if pinned else ""
    )
    entries_block = "\n".join(f"{i + 1}. {c}" for i, c in enumerate(comments))
    body = {
        "contents": [{"parts": [{"text": (prompt or UPDATE_PROMPT).format(
            lang_keys=", ".join(langs),
            count=len(comments),
            launch_term_note=launch_term_note,
            entries_block=entries_block,
            starship_terms=", ".join(f"{lang}={STARSHIP_TERM[lang]}" for lang in langs if lang in STARSHIP_TERM),
            starlink_terms=", ".join(f"{lang}={STARLINK_TERM[lang]}" for lang in langs if lang in STARLINK_TERM),
        )}]}],
        "generationConfig": {
            "temperature": 0.2,
            "responseMimeType": "application/json",
            "maxOutputTokens": max_tokens,
        },
    }
    payload = json.dumps(body).encode("utf-8")
    global _active_model
    models_to_try = models_in_order()
    last_error = None
    for model in models_to_try:
        for attempt in range(3):
            try:
                data = generate(model, payload, api_key, timeout=120 if max_tokens > 8192 else 60)
                text = (
                    data.get("candidates", [{}])[0]
                    .get("content", {})
                    .get("parts", [{}])[0]
                    .get("text", "")
                )
                parsed = json.loads(strip_json_fences(text))
                if not isinstance(parsed, dict):
                    raise ValueError("Gemini did not return a JSON object")
                out = {}
                for lang in langs:
                    arr = parsed.get(lang)
                    if not isinstance(arr, list) or len(arr) != len(comments):
                        continue
                    cleaned = {}
                    for comment, val in zip(comments, arr):
                        if isinstance(val, str) and val.strip():
                            cleaned[comment] = val.strip()
                    if cleaned:
                        out[lang] = cleaned
                if not out:
                    raise ValueError("Gemini returned no usable update translations")
                if model != _active_model:
                    print(f"Using Gemini model {model}")
                    _active_model = model
                return out
            except urllib.error.HTTPError as e:
                detail = ""
                try:
                    detail = e.read().decode("utf-8", errors="replace")[:400]
                except Exception:
                    detail = str(e)
                last_error = RuntimeError(f"HTTP {e.code} {model}: {detail}")
                if e.code in (401, 403):
                    raise GeminiAuthError(f"Gemini rejected the API key (HTTP {e.code}): {detail}")
                if e.code in (404, 400) and attempt == 0:
                    print(f"Model {model} is not available ({e.code}); trying another.", file=sys.stderr)
                    if e.code == 404:
                        drop_model(model)
                    break
                if e.code == 429:
                    if "exceeded your current quota" in detail.lower():
                        quota_used_up(model)
                        break
                    wait = 15 * (attempt + 1)
                    print(f"Warning: Gemini rate-limited; retrying in {wait}s...", file=sys.stderr)
                    time.sleep(wait)
                    continue
                if gemini_outage(last_error):
                    print(f"Model {model} is overloaded ({e.code}); trying another.", file=sys.stderr)
                    break
                if attempt < 2:
                    wait = 8 * (attempt + 1)
                    print(f"Warning: Gemini update-batch call failed ({last_error}); retrying in {wait}s...", file=sys.stderr)
                    time.sleep(wait)
                    continue
                break
            except Exception as e:
                last_error = e
                if gemini_outage(e):
                    print(f"Model {model} did not answer in time; trying another.", file=sys.stderr)
                    break
                wait = 8 * (attempt + 1)
                print(f"Warning: Gemini update-batch call failed ({e}); retrying in {wait}s...", file=sys.stderr)
                time.sleep(wait)
    gemini_give_up(last_error)


# SpaceX's own post-launch timeline events (content.spacex.com, shown in the site's hero status and
# "Mission Status" list for EVERY vehicle - Falcon 9, Falcon Heavy, Starship). The site shows each
# event's English title as-is and a one-line explanation under it in the visitor's language. Hand-
# written explanations in index.html cover the events seen so far; this generates one for every
# event text SpaceX publishes (new wording, new mission phases), stored in the "timeline" map keyed
# by the event text itself, and index.html uses it wherever its own dictionary has nothing.
SPACEX_UPCOMING_TILES_URL = "https://content.spacex.com/api/spacex-website/launches-page-tiles/upcoming"
SPACEX_MISSION_URL = "https://content.spacex.com/api/spacex-website/missions/"
# "en" too: an event nobody has seen before has no English explanation either
TIMELINE_LANG_BATCHES = [["en"] + LANG_BATCHES[0]] + LANG_BATCHES[1:]
TIMELINE_LANGS = ["en"] + list(LANG_NAMES)
TIMELINE_DEPLOY_TEMPLATE = "{payload} deploys, manifested by {company}"

TIMELINE_PROMPT = """You write short explanations for the events of a SpaceX rocket launch's official
post-launch timeline (e.g. "Max Q", "MECO", "Boostback burn start", "Payload deploy complete"), for a
launch-tracking website. The site shows the event title in English and your explanation under it.

Return ONLY valid JSON. Top-level keys must be exactly these language codes:
{lang_keys}

Each language value must be a JSON ARRAY of exactly {count} strings, in the SAME ORDER as the numbered
events below. Do not skip, merge, or reorder any entry.

Rules:
- Each string is ONE short plain-language sentence (max ~14 words) saying what happens at that moment,
  for a general audience. No trailing period. Do not repeat the event title itself.
- If an event's text already contains an explanation in parentheses, e.g. "Max Q (moment of peak
  aerodynamic stress on the rocket)", your string must be a faithful translation of that parenthetical
  (in "en": the parenthetical as-is), not a new explanation.
- Know the terms: MECO = main engine cutoff, SECO = second engine cutoff, SES = second engine start,
  BECO = booster engine cutoff, boostback burn = the booster turning back toward its landing site,
  entry burn = slowing down before re-entering the atmosphere, hot-staging = the upper stage igniting
  before separation, deorbit burn = the burn that brings the vehicle out of orbit, orbital insertion
  burn = the burn that places the vehicle into its orbit, "shutdown"/"ends" = engines turn off,
  "start"/"begins" = engines ignite.
- "launch" here ALWAYS means a ROCKET launch, never a product launch.{launch_term_note}
- zh must be Simplified Chinese.
- Keep as-is in every language: SpaceX, Falcon 9, Falcon Heavy, Dragon, Raptor, Super Heavy, Max Q, MECO,
  SECO, BECO. For "Starship" use exactly: {starship_terms}. For "Starlink" use exactly: {starlink_terms}
- In Hebrew, ALWAYS use "בוסטר" / "הבוסטר" / "הבוסטרים הצדדיים" for booster / side boosters, NEVER "מאיץ" / "מאיצי הצד".
- Only an event whose OWN text contains the literal tokens {{payload}} / {{company}} is a template (for
  many satellites): keep those two tokens exactly as written there. Never write curly braces or any
  placeholder into any other explanation - e.g. "Payload deploy start" is about the ship's payload in
  plain words, not a template.
- Do not add labels, markdown, or commentary.

Events:
{entries_block}
"""


def call_gemini_timeline_batch(api_key: str, events: list, langs: list) -> dict:
    """Same array-per-language response shape as call_gemini_update_batch (index-matched to the
    input order); returns {lang: {event_text: explanation}}."""
    pinned = {lang: LAUNCH_NOUN_TERM[lang] for lang in langs if lang in LAUNCH_NOUN_TERM}
    launch_term_note = (
        " Specifically: " + ", ".join(f"{lang}={term}" for lang, term in pinned.items())
        if pinned else ""
    )
    body = {
        "contents": [{"parts": [{"text": TIMELINE_PROMPT.format(
            lang_keys=", ".join(langs),
            count=len(events),
            launch_term_note=launch_term_note,
            starship_terms=", ".join(f"{lang}={STARSHIP_TERM.get(lang, 'Starship')}" for lang in langs),
            starlink_terms=", ".join(f"{lang}={STARLINK_TERM.get(lang, 'Starlink')}" for lang in langs),
            entries_block="\n".join(f"{i + 1}. {e}" for i, e in enumerate(events)),
        )}]}],
        "generationConfig": {
            "temperature": 0.2,
            "responseMimeType": "application/json",
            "maxOutputTokens": 8192,
        },
    }
    payload = json.dumps(body).encode("utf-8")
    global _active_model
    models_to_try = models_in_order()
    last_error = None
    for model in models_to_try:
        for attempt in range(3):
            try:
                data = generate(model, payload, api_key, timeout=60)
                text = (
                    data.get("candidates", [{}])[0]
                    .get("content", {})
                    .get("parts", [{}])[0]
                    .get("text", "")
                )
                parsed = json.loads(strip_json_fences(text))
                if not isinstance(parsed, dict):
                    raise ValueError("Gemini did not return a JSON object")
                out = {}
                for lang in langs:
                    arr = parsed.get(lang)
                    if not isinstance(arr, list) or len(arr) != len(events):
                        continue
                    cleaned = {}
                    for event, val in zip(events, arr):
                        # a placeholder is only right in the rideshare template itself
                        if isinstance(val, str) and val.strip() and ("{" in event or "{" not in val):
                            cleaned[event] = val.strip().rstrip(".\u3002")
                    if cleaned:
                        out[lang] = cleaned
                if not out:
                    raise ValueError("Gemini returned no usable timeline explanations")
                if model != _active_model:
                    print(f"Using Gemini model {model}")
                    _active_model = model
                return out
            except urllib.error.HTTPError as e:
                detail = ""
                try:
                    detail = e.read().decode("utf-8", errors="replace")[:400]
                except Exception:
                    detail = str(e)
                last_error = RuntimeError(f"HTTP {e.code} {model}: {detail}")
                if e.code in (401, 403):
                    raise GeminiAuthError(f"Gemini rejected the API key (HTTP {e.code}): {detail}")
                if e.code in (404, 400) and attempt == 0:
                    print(f"Model {model} is not available ({e.code}); trying another.", file=sys.stderr)
                    if e.code == 404:
                        drop_model(model)
                    break
                if e.code == 429:
                    if "exceeded your current quota" in detail.lower():
                        quota_used_up(model)
                        break
                    wait = 15 * (attempt + 1)
                    print(f"Warning: Gemini rate-limited; retrying in {wait}s...", file=sys.stderr)
                    time.sleep(wait)
                    continue
                if gemini_outage(last_error):
                    print(f"Model {model} is overloaded ({e.code}); trying another.", file=sys.stderr)
                    break
                if attempt < 2:
                    wait = 8 * (attempt + 1)
                    print(f"Warning: Gemini timeline-batch call failed ({last_error}); retrying in {wait}s...", file=sys.stderr)
                    time.sleep(wait)
                    continue
                break
            except Exception as e:
                last_error = e
                if gemini_outage(e):
                    print(f"Model {model} did not answer in time; trying another.", file=sys.stderr)
                    break
                wait = 8 * (attempt + 1)
                print(f"Warning: Gemini timeline-batch call failed ({e}); retrying in {wait}s...", file=sys.stderr)
                time.sleep(wait)
    gemini_give_up(last_error)


def call_gemini_name_batch(api_key: str, names: list, langs: list, examples: list = None) -> dict:
    """Returns {lang: {original_name: translated_name}} for whichever languages came back as a
    correctly-sized array - see NAME_PROMPT's own comment for why this is array-of-translations
    (index-matched to the input order) rather than an object keyed by the original name: the
    latter forces every one of the (often long) original names to be repeated as a JSON key once
    per language, which measured live pushed real responses past maxOutputTokens and got the
    response truncated mid-string, producing invalid JSON for the whole batch instead of a clean
    partial result."""
    starship_terms = ", ".join(f"{lang}={STARSHIP_TERM[lang]}" for lang in langs)
    starlink_terms = ", ".join(f"{lang}={STARLINK_TERM[lang]}" for lang in langs)
    falcon_heavy_terms = ", ".join(f"{lang}={FALCON_HEAVY_TERM[lang]}" for lang in langs)
    names_block = "\n".join(f"{i + 1}. {n}" for i, n in enumerate(names))
    body = {
        "contents": [{"parts": [{"text": NAME_PROMPT.format(
            lang_keys=", ".join(langs),
            count=len(names),
            starship_terms=starship_terms,
            starlink_terms=starlink_terms,
            falcon_heavy_terms=falcon_heavy_terms,
            examples_block=name_examples_block(examples or [], langs),
            names_block=names_block,
        )}]}],
        "generationConfig": {
            "temperature": 0.2,
            "responseMimeType": "application/json",
            "maxOutputTokens": 8192,
        },
    }
    payload = json.dumps(body).encode("utf-8")
    global _active_model
    models_to_try = models_in_order()
    last_error = None
    for model in models_to_try:
        for attempt in range(3):
            try:
                data = generate(model, payload, api_key, timeout=60)
                text = (
                    data.get("candidates", [{}])[0]
                    .get("content", {})
                    .get("parts", [{}])[0]
                    .get("text", "")
                )
                parsed = json.loads(strip_json_fences(text))
                if not isinstance(parsed, dict):
                    raise ValueError("Gemini did not return a JSON object")
                out = {}
                for lang in langs:
                    arr = parsed.get(lang)
                    if not isinstance(arr, list) or len(arr) != len(names):
                        # Wrong length means we can't trust the ordering - a mismatched array
                        # would silently pair the wrong translation with the wrong name, which
                        # is worse than just not having one. Skip this language for this batch;
                        # it stays untranslated and gets retried the next time this script runs.
                        continue
                    cleaned = {}
                    for name, val in zip(names, arr):
                        if isinstance(val, str) and val.strip():
                            cleaned[name] = val.strip()
                    if cleaned:
                        out[lang] = cleaned
                if not out:
                    raise ValueError("Gemini returned no usable name translations")
                if model != _active_model:
                    print(f"Using Gemini model {model}")
                    _active_model = model
                return out
            except urllib.error.HTTPError as e:
                detail = ""
                try:
                    detail = e.read().decode("utf-8", errors="replace")[:400]
                except Exception:
                    detail = str(e)
                last_error = RuntimeError(f"HTTP {e.code} {model}: {detail}")
                if e.code in (401, 403):
                    raise GeminiAuthError(f"Gemini rejected the API key (HTTP {e.code}): {detail}")
                if e.code in (404, 400) and attempt == 0:
                    print(f"Model {model} is not available ({e.code}); trying another.", file=sys.stderr)
                    if e.code == 404:
                        drop_model(model)
                    break
                if e.code == 429:
                    if "exceeded your current quota" in detail.lower():
                        quota_used_up(model)
                        break
                    wait = 15 * (attempt + 1)
                    print(f"Warning: Gemini rate-limited; retrying in {wait}s...", file=sys.stderr)
                    time.sleep(wait)
                    continue
                if gemini_outage(last_error):
                    print(f"Model {model} is overloaded ({e.code}); trying another.", file=sys.stderr)
                    break
                if attempt < 2:
                    wait = 8 * (attempt + 1)
                    print(f"Warning: Gemini name-batch call failed ({last_error}); retrying in {wait}s...", file=sys.stderr)
                    time.sleep(wait)
                    continue
                break
            except Exception as e:
                last_error = e
                if gemini_outage(e):
                    print(f"Model {model} did not answer in time; trying another.", file=sys.stderr)
                    break
                wait = 8 * (attempt + 1)
                print(f"Warning: Gemini name-batch call failed ({e}); retrying in {wait}s...", file=sys.stderr)
                time.sleep(wait)
    gemini_give_up(last_error)


def fetch_launches(url: str, retries: int = 4) -> list:
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "spacexfantracker-gemini-purpose/1.0"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return data.get("results", []) or []
        except Exception as e:
            wait = 20 * (attempt + 1)
            print(f"Warning: failed to fetch {url}: {e}", file=sys.stderr)
            if attempt < retries - 1:
                print(f"Retrying in {wait}s...", file=sys.stderr)
                time.sleep(wait)
    return []


def fetch_json(url: str):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "spacexfantracker-gemini-purpose/1.0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


# Same slug guesses as candidateSlugsFromMissionName in index.html (SpaceX's CMS slugs are
# inconsistent: ussf153 / sl-15-27 / starship-flight-14), for launches the upcoming-tiles feed
# doesn't list yet.
def candidate_slugs(full_name: str) -> list:
    slugs = []

    def add(v):
        v = (v or "").lower().strip("/")
        if len(v) >= 4 and v not in slugs and not re.fullmatch(r"starlink|falcon|mission|spacex", v):
            slugs.append(v)

    raw = re.sub(r"\s*\([^)]*\)\s*$", "", full_name or "")
    m = re.search(r"\(\s*starship\s+flight\s+(\d+)\s*\)", full_name or "", re.I)
    if m:
        add(f"starship-flight-{m.group(1)}")
    payload = raw.split("|")[-1].strip() if "|" in raw else raw.strip()
    m = re.search(r"starlink(?:\s+group)?\s+(\d+)\s*[-\u2013]\s*(\d+)", raw, re.I)
    if m:
        add(f"sl-{m.group(1)}-{m.group(2)}")
    # same as index.html: SDA Transport Layer ("sda-t1tl-a"), Dragon cargo ("crs35"), Cygnus ("ng25" / "ng-25")
    m = re.search(r"tranche\s+(\d+)\s+transport\s+layer\s+([a-z])\b", raw, re.I)
    if m:
        add(f"sda-t{m.group(1)}tl-{m.group(2).lower()}")
    m = re.search(r"\bspx[\s-]*(\d+)\b", raw, re.I)
    if m:
        add(f"crs{m.group(1)}")
    m = re.search(r"\bng[\s-]*(\d+)\b", raw, re.I)
    if m:
        add(f"ng{m.group(1)}")
        add(f"ng-{m.group(1)}")
    add(re.sub(r"[^a-z0-9]", "", payload.lower()))
    add(re.sub(r"[^a-z0-9]+", "-", payload.lower()).strip("-"))
    return slugs[:5]


def normalize_timeline_event(text: str) -> str:
    # must match normTimelineEvent in index.html (the "timeline" map is keyed by this)
    return re.sub(r"\s+", " ", text or "").strip()


# Every post-launch timeline event SpaceX has published for the launches the site can show:
# everything in SpaceX's own upcoming-launches feed, plus a slug guess for each upcoming LL2
# launch the feed doesn't list (yet).
def fetch_timeline_events(upcoming: list) -> list:
    slugs = []
    tiles = fetch_json(SPACEX_UPCOMING_TILES_URL)
    for t in tiles if isinstance(tiles, list) else []:
        link = ((t or {}).get("link") or "").strip("/")
        if link and link not in slugs:
            slugs.append(link)
    guesses = [candidate_slugs(l.get("name") or "") for l in upcoming]
    events, seen, fetched = [], set(), set()

    def take(slug):
        if slug in fetched:
            return False
        fetched.add(slug)
        mission = fetch_json(SPACEX_MISSION_URL + urllib.request.quote(slug))
        entries = ((mission or {}).get("postLaunchTimeline") or {}).get("timelineEntries")
        if not isinstance(entries, list) or not entries:
            return False
        for e in entries:
            text = normalize_timeline_event((e or {}).get("description"))
            # a rideshare lists every satellite this way (~80 on a Transporter) - one template for all
            # of them, filled in by index.html (geminiTimelineExplain)
            if re.match(r"^.+? deploys, manifested by .+$", text, re.I):
                text = TIMELINE_DEPLOY_TEMPLATE
            if text and text not in seen:
                seen.add(text)
                events.append(text)
        return True

    for slug in slugs:
        take(slug)
    for group in guesses:
        if any(g in fetched for g in group):
            continue
        for g in group:
            if take(g):
                break
    return events


# Mirrors index.html's own fetchPreviousLaunchPages: same page size, same net__gte cutoff, same
# page cap - so this script and the site agree on exactly which past launches "count".
def fetch_previous_launches() -> list:
    cutoff_iso = datetime.fromtimestamp(
        time.time() - PAST_LAUNCH_WINDOW_DAYS * 86400, tz=timezone.utc
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    collected = []
    offset = 0
    for _page in range(LL2_PREVIOUS_MAX_PAGES):
        url = (
            f"{LL2_PREVIOUS_URL}&limit={LL2_PREVIOUS_PAGE_LIMIT}&offset={offset}"
            f"&net__gte={cutoff_iso}"
        )
        rows = fetch_launches(url)
        if not rows:
            break
        collected.extend(rows)
        if len(rows) < LL2_PREVIOUS_PAGE_LIMIT:
            break
        offset += LL2_PREVIOUS_PAGE_LIMIT
        time.sleep(1)
    return collected


# The older launches the site carries in index.html itself (HISTORICAL_RAW_LAUNCHES - the mission patches strip's
# archive, 2024 on): their patch cards show the same description, so it is translated here too, after everything
# else (the last part of the backlog). Read straight out of the page, the same raw Launch Library rows.
INDEX_PATH = Path(__file__).resolve().parent / "index.html"


def load_historical_launches() -> list:
    try:
        page = INDEX_PATH.read_text(encoding="utf-8")
        marker = "const HISTORICAL_RAW_LAUNCHES = "
        start = page.index(marker) + len(marker)
        rows, _ = json.JSONDecoder().raw_decode(page[start:])
        return [r for r in rows if isinstance(r, dict)]
    except Exception as e:
        print(f"Warning: could not read HISTORICAL_RAW_LAUNCHES from index.html: {e}", file=sys.stderr)
        return []


# Must match mapLaunchToSchema's own name cleanup in index.html EXACTLY (same regexes, same
# order, same whitespace collapsing) - the client hashes its own cleaned m.name to look up the
# "names" map, so if this script hashed a differently-cleaned name, every single lookup would
# miss (different hash) and silently fall back to the live Google endpoint for every mission,
# defeating the entire point of pre-translating names here. Confirmed live: this is exactly what
# happened when the Bandwagon parenthetical-stripping regex was added client-side only - every
# Bandwagon title's card fell back to Google (which doesn't phoneticize "Falcon 9" the way the
# Gemini names map does) until this second regex was added here too. Starship/Transporter added
# alongside Bandwagon later, same reasoning each time - keep this list in sync with the JS one.
def clean_mission_name(name: str) -> str:
    name = re.sub(r"\s*Block\s*5\b", "", name, flags=re.IGNORECASE)
    name = re.sub(r"((?:bandwagon|starship|transporter)[^(]*)\([^)]*\)\s*$", r"\1", name, flags=re.IGNORECASE)
    name = re.sub(r"\s{2,}", " ", name)
    return name.strip()


def extract_fields(launch: dict) -> dict:
    mission = launch.get("mission") or {}
    description = launch.get("mission_description") or mission.get("description") or ""
    mission_type = mission.get("type") or ""

    programs = []
    for item in launch.get("program") or []:
        name = (item or {}).get("name") or ""
        stripped = re.sub(r"^\s*SpaceX\s+", "", name, flags=re.I).strip()
        programs.append(stripped or name)
    program_str = ", ".join(name for name in programs if name)

    agencies = []
    for item in mission.get("agencies") or []:
        name = (item or {}).get("name")
        if name:
            agencies.append(name)
    if not agencies:
        provider = (launch.get("launch_service_provider") or {}).get("name")
        if provider:
            agencies = [provider]
    agencies_str = ", ".join(agencies)

    return {
        "description": description,
        "missionType": mission_type,
        "programStr": program_str,
        "agenciesStr": agencies_str,
    }


# Must match index.html's own category classification (vLower.includes('starship') in
# mapLaunchToSchema) - the update-log popup only ever shows for Starship flights, so
# translating every other launch's updates here would just burn Gemini quota on comments the
# site never displays.
def is_starship_launch(launch: dict) -> bool:
    vehicle_name = ((launch.get("rocket") or {}).get("configuration") or {}).get("full_name") or ""
    return "starship" in vehicle_name.lower()


# Must match index.html's own GENERIC_UPDATE_COMMENT_RE (renderModalUpdates) - the API's
# placeholder entry present on nearly every launch ("Added launch."), which the site filters out
# rather than displays, so translating it here would be pure wasted quota.
GENERIC_UPDATE_RE = re.compile(r"^added launch\.?$", re.IGNORECASE)


def description_hash(description: str) -> str:
    return hashlib.sha256(description.encode("utf-8")).hexdigest()


# Same hash, different name at the call site - the "names" map is keyed by hash-of-the-name
# itself (see call_gemini_name_batch's own comment for why it can't share entries' description
# key), not hash-of-the-description.
def name_hash(name: str) -> str:
    return hashlib.sha256(name.encode("utf-8")).hexdigest()


# A program card's translatable texts, in a fixed order: fact values, overview paragraphs, milestone lines, the
# SpaceX paragraph. index.html (programProfileTexts) flattens a card the same way to read the translations back.
def profile_texts(prof: dict) -> list:
    texts = [str(v) for _, v in (prof.get("facts") or [])]
    texts += [str(x) for x in (prof.get("overview") or [])]
    texts += [str(m[1]) for m in (prof.get("milestones") or [])]
    if prof.get("spacex"):
        texts.append(str(prof["spacex"]))
    return texts


def load_existing() -> dict:
    default = {"version": 1, "generatedAt": "", "entries": {}, "names": {}, "updates": {}, "timeline": {}, "programs": {}, "missionPrograms": {}, "programProfiles": {}}
    if not OUTPUT_PATH.exists():
        return default
    try:
        data = json.loads(OUTPUT_PATH.read_text(encoding="utf-8"))
    except Exception:
        return default
    if not isinstance(data, dict):
        return default
    data.setdefault("version", 1)
    data.setdefault("entries", {})
    data.setdefault("names", {})
    data.setdefault("updates", {})
    data.setdefault("timeline", {})
    data.setdefault("programs", {})
    data.setdefault("missionPrograms", {})
    data.setdefault("programProfiles", {})
    if not isinstance(data["entries"], dict):
        data["entries"] = {}
    if not isinstance(data["names"], dict):
        data["names"] = {}
    if not isinstance(data["updates"], dict):
        data["updates"] = {}
    if not isinstance(data["timeline"], dict):
        data["timeline"] = {}
    if not isinstance(data["programs"], dict):
        data["programs"] = {}
    if not isinstance(data["missionPrograms"], dict):
        data["missionPrograms"] = {}
    if not isinstance(data["programProfiles"], dict):
        data["programProfiles"] = {}
    return data


def strip_json_fences(text: str) -> str:
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


# Each fix to PROMPT that changes how some descriptions come out gets a number here, with the English it touches: an
# entry translated under an earlier number (its "rev", 1 when it has none) whose English matches is translated again -
# so a fix reaches the descriptions already translated, not only the ones still to come, and only those it concerns.
PROMPT_REVISIONS = {
    # 2026-10-11: "Classified mission launched by the Space Development Agency (SDA)..." (an upcoming launch) came out
    # as "ששוגרה" - already launched
    2: re.compile(r"\blaunch(?:ed|es)?\s+(?:by|for)\b", re.IGNORECASE),
    # 2026-10-14: "... for Tranche 2 Transport Layer." came back with "Transport Layer" left in English
    3: re.compile(r"\b(?:Transport|Tracking)\s+Layer\b", re.IGNORECASE),
}
PROMPT_REVISION = max(PROMPT_REVISIONS)


# The revision each language was translated under ("revs": {lang: n}; older entries have one "rev" for all, or none = 1)
def lang_rev(entry, lang: str) -> int:
    if not isinstance(entry, dict):
        return 1
    revs = entry.get("revs") if isinstance(entry.get("revs"), dict) else {}
    rev = revs.get(lang, entry.get("rev", 1))
    return rev if isinstance(rev, int) else 1


def lang_outdated(entry, lang: str, description: str) -> bool:
    rev = lang_rev(entry, lang)
    return any(number > rev and pattern.search(description or "") for number, pattern in PROMPT_REVISIONS.items())


# a language batch with nothing to do: every language there, none of them made under a PROMPT a later fix concerns
def batch_done(entry, batch: list, description: str, fields: dict = None) -> bool:
    return langs_complete(entry, batch) and not any(
        lang_outdated(entry, lang, description) or program_name_left_out(entry, lang, fields) for lang in batch)


# The programs' names the site already shows, per language ({lang: {English name: translated}}), from the "programs"
# map this job keeps (set in main()). A description's translation takes them as they are, so a program reads the same
# in a launch's description as under its "Program" heading: 2026-10-15 "Commercial Resupply Services" stayed in
# English in NG-25's description while the site says "שירותי אספקה מסחריים".
PROGRAM_GLOSSARY = {}


def set_program_glossary(programs_store: dict) -> None:
    PROGRAM_GLOSSARY.clear()
    for entry in (programs_store or {}).values():
        if not isinstance(entry, dict) or not entry.get("name"):
            continue
        for lang, t in (entry.get("t") or {}).items():
            name_t = (t or {}).get("name") if isinstance(t, dict) else None
            if name_t and name_t != entry["name"]:
                PROGRAM_GLOSSARY.setdefault(lang, {})[entry["name"]] = name_t


def program_terms_for(langs: list) -> str:
    parts = []
    for lang in langs:
        for en, tr in sorted((PROGRAM_GLOSSARY.get(lang) or {}).items()):
            parts.append(f'{lang}: "{en}" = "{tr}"')
    return "; ".join(parts) or "none"


# a translation that kept a program's English name where the site has that program's name in this language
def program_name_left_out(entry, lang: str, fields: dict) -> bool:
    if not fields or not isinstance(entry, dict) or not isinstance(entry.get(lang), dict):
        return False
    english = " ".join(str(fields.get(k) or "") for k in ("description", "programStr"))
    done = " ".join(str(entry[lang].get(k) or "") for k in ("description", "programStr"))
    return any(en in english and en in done and tr not in done for en, tr in (PROGRAM_GLOSSARY.get(lang) or {}).items())


def mark_batch_done(entry: dict, batch: list) -> None:
    revs = entry.get("revs") if isinstance(entry.get("revs"), dict) else {}
    for lang in batch:
        revs[lang] = PROMPT_REVISION
    entry["revs"] = revs


def langs_complete(entry, langs) -> bool:
    if not isinstance(entry, dict):
        return False
    for lang in langs:
        block = entry.get(lang)
        if not isinstance(block, dict) or not str(block.get("description") or "").strip():
            return False
    return True


# Same shape check as langs_complete above, but for the "names" map - each lang value there is
# a plain translated string (not a {description, missionType, ...} object), since a name only
# ever has the one field.
def name_langs_complete(entry, langs) -> bool:
    if not isinstance(entry, dict):
        return False
    for lang in langs:
        val = entry.get(lang)
        if not isinstance(val, str) or not val.strip():
            return False
    return True


# Used to decide, BEFORE spending any quota, whether this run should even bother fetching/
# translating the past-launch backlog - see main()'s own comment. Mirrors the same
# dedup-by-hash and dedup-by-name logic the real translation loops below use, so "still needs
# work" here means exactly what those loops would actually attempt.
def upcoming_still_needs_entries(upcoming: list, entries: dict) -> bool:
    seen_hashes = set()
    for launch in upcoming:
        fields = extract_fields(launch)
        description = fields["description"]
        if not description or len(description) <= 30 or description.strip() == GENERIC_DESCRIPTION:
            continue
        key = description_hash(description)
        if key in seen_hashes:
            continue
        seen_hashes.add(key)
        existing = entries.get(key) if isinstance(entries.get(key), dict) else {}
        if any(not batch_done(existing, batch, description, fields) for batch in LANG_BATCHES):
            return True
    return False


def upcoming_still_needs_names(upcoming: list, names_store: dict) -> bool:
    seen_names = set()
    for launch in upcoming:
        raw_name = clean_mission_name((launch.get("name") or "").strip())
        if not raw_name or raw_name in seen_names:
            continue
        seen_names.add(raw_name)
        existing = names_store.get(name_hash(raw_name))
        if not name_langs_complete(existing, list(LANG_NAMES)):
            return True
    return False


# Qualifying update-log comments for one launch - Starship only (matches index.html's own
# category gate) and skips the API's generic "Added launch." placeholder, the same two filters
# renderModalUpdates applies client-side. Shared by the priority check below and the real
# translation pass in main() so the two can never disagree about which comments "count".
def extract_update_comments(launch: dict) -> list:
    if not is_starship_launch(launch):
        return []
    out = []
    for update in launch.get("updates") or []:
        comment = ((update or {}).get("comment") or "").strip()
        if not comment or GENERIC_UPDATE_RE.match(comment):
            continue
        out.append(comment)
    return out


# Same "check before spending quota" role as upcoming_still_needs_names/-entries above.
def upcoming_still_needs_updates(upcoming: list, updates_store: dict) -> bool:
    seen = set()
    for launch in upcoming:
        for comment in extract_update_comments(launch):
            if comment in seen:
                continue
            seen.add(comment)
            existing = updates_store.get(name_hash(comment))
            if not name_langs_complete(existing, list(LANG_NAMES)):
                return True
    return False


def normalize_lang_block(block) -> dict:
    if not isinstance(block, dict):
        return {}
    return {
        "description": str(block.get("description") or "").strip(),
        "missionType": str(block.get("missionType") or "").strip(),
        "programStr": str(block.get("programStr") or "").strip(),
        "agenciesStr": str(block.get("agenciesStr") or "").strip(),
    }


def call_gemini_batch(api_key: str, fields: dict, langs: list) -> dict:
    starship_terms = ", ".join(f"{lang}={STARSHIP_TERM[lang]}" for lang in langs)
    starlink_terms = ", ".join(f"{lang}={STARLINK_TERM[lang]}" for lang in langs)
    body = {
        "contents": [{"parts": [{"text": PROMPT.format(
            lang_keys=", ".join(langs),
            starship_terms=starship_terms,
            starlink_terms=starlink_terms,
            program_terms=program_terms_for(langs),
            description=fields["description"],
            missionType=fields["missionType"],
            programStr=fields["programStr"],
            agenciesStr=fields["agenciesStr"],
        )}]}],
        "generationConfig": {
            "temperature": 0.2,
            "responseMimeType": "application/json",
            "maxOutputTokens": 8192,
        },
    }
    payload = json.dumps(body).encode("utf-8")
    global _active_model
    models_to_try = models_in_order()
    last_error = None
    for model in models_to_try:
        for attempt in range(3):
            try:
                data = generate(model, payload, api_key, timeout=60)
                text = (
                    data.get("candidates", [{}])[0]
                    .get("content", {})
                    .get("parts", [{}])[0]
                    .get("text", "")
                )
                parsed = json.loads(strip_json_fences(text))
                if not isinstance(parsed, dict):
                    raise ValueError("Gemini did not return a JSON object")
                out = {}
                for lang in langs:
                    block = normalize_lang_block(parsed.get(lang))
                    if block.get("description"):
                        out[lang] = block
                if not out:
                    raise ValueError("Gemini returned no usable language blocks")
                if model != _active_model:
                    print(f"Using Gemini model {model}")
                    _active_model = model
                return out
            except urllib.error.HTTPError as e:
                detail = ""
                try:
                    detail = e.read().decode("utf-8", errors="replace")[:400]
                except Exception:
                    detail = str(e)
                last_error = RuntimeError(f"HTTP {e.code} {model}: {detail}")
                if e.code in (401, 403):
                    raise GeminiAuthError(f"Gemini rejected the API key (HTTP {e.code}): {detail}")
                if e.code in (404, 400) and attempt == 0:
                    print(f"Model {model} is not available ({e.code}); trying another.", file=sys.stderr)
                    if e.code == 404:
                        drop_model(model)
                    break
                if e.code == 429:
                    if "exceeded your current quota" in detail.lower():
                        quota_used_up(model)
                        break
                    wait = 15 * (attempt + 1)
                    print(f"Warning: Gemini rate-limited; retrying in {wait}s...", file=sys.stderr)
                    time.sleep(wait)
                    continue
                if gemini_outage(last_error):
                    print(f"Model {model} is overloaded ({e.code}); trying another.", file=sys.stderr)
                    break
                if attempt < 2:
                    wait = 8 * (attempt + 1)
                    print(f"Warning: Gemini call failed ({last_error}); retrying in {wait}s...", file=sys.stderr)
                    time.sleep(wait)
                    continue
                break
            except Exception as e:
                last_error = e
                if gemini_outage(e):
                    print(f"Model {model} did not answer in time; trying another.", file=sys.stderr)
                    break
                wait = 8 * (attempt + 1)
                print(f"Warning: Gemini call failed ({e}); retrying in {wait}s...", file=sys.stderr)
                time.sleep(wait)
    gemini_give_up(last_error)


def write_output(data: dict) -> None:
    data["generatedAt"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    tmp = OUTPUT_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(OUTPUT_PATH)


UPCOMING_GATE_MAX_RUNS = 3   # runs in a row the past backlog may wait for upcoming launches (see main())


# Gemini's overload comes and goes within minutes (the Worker, same key: a 503 at 05:07, a translation at 05:08), while
# a run is hours from the next one. So when every model was overloaded, the call is asked again after 2 minutes - at
# most OUTAGE_WAITS times a run, then the run stops (GeminiUnavailableError) as before.
OUTAGE_WAITS = 3
OUTAGE_WAIT_SECONDS = 120
_outage_waits_left = OUTAGE_WAITS


def with_outage_waits(fn):
    def wrapped(*args, **kwargs):
        global _outage_waits_left
        while True:
            try:
                return fn(*args, **kwargs)
            except GeminiUnavailableError:
                if _outage_waits_left <= 0:
                    raise
                _outage_waits_left -= 1
                print(f"Gemini is overloaded on every model - asking again in {OUTAGE_WAIT_SECONDS}s "
                      f"({_outage_waits_left} more waits this run).", file=sys.stderr)
                time.sleep(OUTAGE_WAIT_SECONDS)
    return wrapped


call_gemini_batch = with_outage_waits(call_gemini_batch)
call_gemini_name_batch = with_outage_waits(call_gemini_name_batch)
call_gemini_timeline_batch = with_outage_waits(call_gemini_timeline_batch)
call_gemini_update_batch = with_outage_waits(call_gemini_update_batch)


def main() -> int:
    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if not api_key:
        print("GEMINI_API_KEY is not set - leaving mission-purpose-gemini.json unchanged.")
        return 0

    upcoming = fetch_launches(LL2_UPCOMING_URL)
    store = load_existing()
    set_program_glossary(store.get("programs"))
    entries = store["entries"]
    names_store = store["names"]
    updates_store = store["updates"]
    timeline_store = store["timeline"]
    timeline_events = fetch_timeline_events(upcoming)

    # A brand-new upcoming mission (just entered the top-7 window, or a description LL2 only
    # just published) must be translated before this run spends any quota on the 365-day past
    # backlog - a fresh launch page showing a raw Google Translate fallback (see the "satellite
    # bus" -> literal-vehicle mistranslation this was written for) is far more visible/urgent
    # than an old past launch's card still being untranslated. Checked BEFORE even fetching the
    # previous-launches pages, so a run with upcoming work pending skips that fetch entirely and
    # puts every one of its (rate-limited, ~13s-per-call) requests toward upcoming missions only.
    # But an upcoming item that Gemini can never finish (a language it keeps getting wrong, an answer that is
    # always rejected) would keep that gate shut forever, and the past backlog would never be reached. So after
    # UPCOMING_GATE_MAX_RUNS runs in a row that skipped the backlog, the next run takes it too - upcoming launches
    # still come first in it (launches = upcoming + previous below), so nothing new waits behind the old ones.
    meta = store.get("meta") if isinstance(store.get("meta"), dict) else {}
    store["meta"] = meta
    blocked_runs = meta.get("backlogSkippedRuns") if isinstance(meta.get("backlogSkippedRuns"), int) else 0
    upcoming_pending = (
        upcoming_still_needs_entries(upcoming, entries)
        or upcoming_still_needs_names(upcoming, names_store)
        or upcoming_still_needs_updates(upcoming, updates_store)
        or any(not name_langs_complete(timeline_store.get(e), TIMELINE_LANGS) for e in timeline_events)
    )
    if upcoming_pending and blocked_runs < UPCOMING_GATE_MAX_RUNS:
        meta["backlogSkippedRuns"] = blocked_runs + 1
        print("Upcoming launches still need translation - skipping the past-launch backlog this run.")
        previous = []
    else:
        if upcoming_pending:
            print(f"Upcoming launches still need translation, but the backlog was skipped {blocked_runs} runs in a row - taking it too this run.")
        meta["backlogSkippedRuns"] = 0
        time.sleep(3)
        previous = fetch_previous_launches()
        # then the older ones the patches strip shows (see load_historical_launches) - last, after the rolling year
        known = {l.get("id") for l in previous if isinstance(l, dict)}
        previous += [l for l in load_historical_launches() if l.get("id") not in known]

    launches = upcoming + previous
    if not launches:
        print("No launches fetched - leaving existing translations unchanged.", file=sys.stderr)
        return 0

    # Programs (LL2 launch.program[]): each program's own details, and which programs every launch belongs to - the
    # past launches the site shows come from a list without this field, so the site reads it from here
    # ("missionPrograms"). A program whose English description changed loses its old translations.
    programs_store = store["programs"]
    mission_programs = store["missionPrograms"]
    for launch in launches:
        ids = []
        for prog in launch.get("program") or []:
            if not isinstance(prog, dict) or prog.get("id") is None:
                continue
            pid = str(prog["id"])
            ids.append(pid)
            name = re.sub(r"^\s*SpaceX\s+", "", prog.get("name") or "").strip() or (prog.get("name") or "")
            desc = (prog.get("description") or "").strip()
            entry = programs_store.get(pid) if isinstance(programs_store.get(pid), dict) else {}
            if entry.get("description") != desc or entry.get("name") != name:
                entry = {"t": {}}
            entry.update({
                "name": name, "description": desc,
                "image": prog.get("image_url") or "", "start": (prog.get("start_date") or "")[:10],
            })
            entry.setdefault("t", {})
            programs_store[pid] = entry
        if launch.get("id") and ids:
            mission_programs[launch["id"]] = ids
    store["programs"] = programs_store
    store["missionPrograms"] = mission_programs

    # Hebrew before everything else: the upcoming launches' descriptions that are missing in Hebrew or were translated
    # under a PROMPT a later fix concerns (the SDA launches' "ששוגרה"). 2026-10-14: Gemini answered a few calls in a
    # night run, the names pass below took them, and the run stopped before reaching any description - a wrong Hebrew
    # description on the site stayed for days. The other languages follow in the descriptions pass as before.
    he_seen = set()
    for launch in upcoming:
        fields = extract_fields(launch)
        description = fields["description"]
        if not description or len(description) <= 30 or description.strip() == GENERIC_DESCRIPTION:
            continue
        key = description_hash(description)
        if key in he_seen:
            continue
        he_seen.add(key)
        existing = entries.get(key) if isinstance(entries.get(key), dict) else {}
        if batch_done(existing, ["he"], description, fields):
            continue
        try:
            result = call_gemini_batch(api_key, fields, ["he"])
            if "he" in result:
                merged = dict(existing)
                merged.update(result)
                mark_batch_done(merged, ["he"])
                entries[key] = merged
                print(f"Hebrew first ({_active_model}): {launch.get('name') or key} -> {result['he'].get('description', '')}")
            time.sleep(GEMINI_CALL_PACING_SECONDS)
        except GeminiAuthError as e:
            print(f"Error: {e}", file=sys.stderr)
            store["entries"] = entries
            write_output(store)
            return 1
        except GeminiQuotaExceededError as e:
            print(f"{e} - stopping this run, the next scheduled run will resume once the quota resets.", file=sys.stderr)
            store["entries"] = entries
            write_output(store)
            return 0
        except Exception as e:
            print(f"Warning: skipped Hebrew for {launch.get('name') or key}: {e}", file=sys.stderr)
            time.sleep(GEMINI_CALL_PACING_SECONDS)
    store["entries"] = entries

    # Mission NAMES - runs BEFORE the descriptions pass below, deliberately: a names call
    # batches up to NAME_CHUNK_SIZE names per request, while descriptions cost a request per
    # mission per language batch, so names are the cheapest pass by far and also the most
    # visible one (card titles). Confirmed live: with descriptions first, the free-tier daily
    # quota (20 requests) ran out mid-descriptions and this pass never ran at all - Bandwagon's
    # card title stayed on the Google fallback, leaving "Falcon 9" in English. A separate
    # pass with its own "names" map (see call_gemini_name_batch's own comment for why names
    # can't share the description-keyed entries below). Only names
    # that are new or still missing a language batch get sent; anything already fully
    # translated from a previous run is skipped (name_reused), same reuse philosophy as entries.
    # (names_store was already pulled from `store` above, before the upcoming-vs-past decision.)
    name_translated = 0
    name_reused = 0
    name_failed = 0
    seen_names = set()
    names_to_translate = []
    for launch in launches:
        raw_name = clean_mission_name((launch.get("name") or "").strip())
        if not raw_name or raw_name in seen_names:
            continue
        seen_names.add(raw_name)
        existing_name_entry = names_store.get(name_hash(raw_name))
        if not isinstance(existing_name_entry, dict):
            existing_name_entry = {}
        elif existing_name_entry.get("en") != raw_name:
            existing_name_entry["en"] = raw_name   # see pick_name_examples
        if name_langs_complete(existing_name_entry, list(LANG_NAMES)):
            name_reused += 1
            continue
        names_to_translate.append(raw_name)

    # Chunked well under Gemini's context/output budget - each response has to carry every
    # name x every language in the chunk's batch, and a single oversized call is exactly what
    # call_gemini_batch's own "Gemini returned no usable ... blocks" failure mode guards
    # against for the description prompt above. Confirmed live at 30/chunk with the old
    # name-keyed response format: real responses got truncated mid-string past
    # maxOutputTokens. The array-based format above is far cheaper per name, but kept smaller
    # (15) anyway for headroom - mission names can run long ("Bandwagon 5 (Dedicated
    # Mid-Inclination Rideshare)"), and 8 languages' worth of them still adds up.
    # 5 now: with Gemini overloaded (2026-10-13), the 15-name request was the one that timed out, and as the first
    # request of the run it stopped the whole run before any description was reached; small requests get through.
    NAME_CHUNK_SIZE = 5
    name_chunks = [names_to_translate[i:i + NAME_CHUNK_SIZE] for i in range(0, len(names_to_translate), NAME_CHUNK_SIZE)]

    for chunk in name_chunks:
        merged_by_name = {}
        for n in chunk:
            existing = names_store.get(name_hash(n))
            merged_by_name[n] = dict(existing) if isinstance(existing, dict) else {}
            merged_by_name[n]["en"] = n
        chunk_examples = pick_name_examples(chunk, names_store)

        for batch in LANG_BATCHES:
            names_needing_batch = [n for n in chunk if not name_langs_complete(merged_by_name[n], batch)]
            if not names_needing_batch:
                continue
            try:
                result = call_gemini_name_batch(api_key, names_needing_batch, batch, chunk_examples)
                for lang, name_map in result.items():
                    for n, translated_name in name_map.items():
                        if n in merged_by_name:
                            merged_by_name[n][lang] = translated_name
                # Same pacing floor as the description loop above - see GEMINI_CALL_PACING_SECONDS.
                time.sleep(GEMINI_CALL_PACING_SECONDS)
            except GeminiAuthError as e:
                print(f"Error: {e}", file=sys.stderr)
                for n in chunk:
                    if merged_by_name.get(n):
                        names_store[name_hash(n)] = merged_by_name[n]
                store["names"] = names_store
                write_output(store)
                return 1
            except GeminiQuotaExceededError as e:
                print(f"{e} - stopping this run, the next scheduled run will resume once the quota resets.", file=sys.stderr)
                for n in chunk:
                    if merged_by_name.get(n):
                        names_store[name_hash(n)] = merged_by_name[n]
                store["names"] = names_store
                write_output(store)
                return 0
            except Exception as e:
                print(f"Warning: skipped name-batch languages {','.join(batch)}: {e}", file=sys.stderr)
                time.sleep(GEMINI_CALL_PACING_SECONDS)

        for n in chunk:
            if merged_by_name.get(n):
                names_store[name_hash(n)] = merged_by_name[n]
                if name_langs_complete(merged_by_name[n], list(LANG_NAMES)):
                    name_translated += 1
                else:
                    name_failed += 1
            else:
                name_failed += 1

    store["names"] = names_store
    print(
        f"Names: new={name_translated} reused={name_reused} failed={name_failed} "
        f"total_names={len(names_store)}"
    )

    # Timeline explanations - right after names (cheap, batched, and shown live in the hero at
    # launch time); same chunk / per-language-batch / reuse shape as the names pass.
    timeline_new = 0
    timeline_failed = 0
    # drop stored texts with a stray placeholder (Gemini once wrote "{payload}" into "Payload deploy start"),
    # so those languages are written again below
    for ev, entry in list(timeline_store.items()):
        if isinstance(entry, dict) and "{" not in ev:
            for lang in [l for l, v in entry.items() if isinstance(v, str) and "{" in v]:
                del entry[lang]
    events_to_do =[e for e in timeline_events if not name_langs_complete(timeline_store.get(e), TIMELINE_LANGS)]
    TIMELINE_CHUNK_SIZE = 15
    for chunk in [events_to_do[i:i + TIMELINE_CHUNK_SIZE] for i in range(0, len(events_to_do), TIMELINE_CHUNK_SIZE)]:
        merged_by_event = {e: dict(timeline_store.get(e) or {}) for e in chunk}
        for batch in TIMELINE_LANG_BATCHES:
            needing = [e for e in chunk if not name_langs_complete(merged_by_event[e], batch)]
            if not needing:
                continue
            try:
                result = call_gemini_timeline_batch(api_key, needing, batch)
                for lang, event_map in result.items():
                    for e, text in event_map.items():
                        # a placeholder is only right in the rideshare template itself - otherwise left unwritten,
                        # so the next run asks again
                        if e in merged_by_event and ("{" in e or "{" not in text):
                            merged_by_event[e][lang] = text
                time.sleep(GEMINI_CALL_PACING_SECONDS)
            except (GeminiAuthError, GeminiQuotaExceededError) as e:
                print(f"{e} - stopping this run.", file=sys.stderr)
                for ev in chunk:
                    if merged_by_event.get(ev):
                        timeline_store[ev] = merged_by_event[ev]
                store["timeline"] = timeline_store
                write_output(store)
                return 1 if isinstance(e, GeminiAuthError) else 0
            except Exception as e:
                print(f"Warning: skipped timeline-batch languages {','.join(batch)}: {e}", file=sys.stderr)
                time.sleep(GEMINI_CALL_PACING_SECONDS)
        for e in chunk:
            if merged_by_event.get(e):
                timeline_store[e] = merged_by_event[e]
            if name_langs_complete(merged_by_event.get(e), TIMELINE_LANGS):
                timeline_new += 1
            else:
                timeline_failed += 1
    store["timeline"] = timeline_store
    print(
        f"Timeline: events={len(timeline_events)} new={timeline_new} failed={timeline_failed} "
        f"total_timeline={len(timeline_store)}"
    )

    translated = 0
    reused = 0
    skipped = 0
    failed = 0
    seen_hashes = set()

    for launch in launches:
        fields = extract_fields(launch)
        description = fields["description"]
        if not description or len(description) <= 30 or description.strip() == GENERIC_DESCRIPTION:
            skipped += 1
            continue
        key = description_hash(description)
        if key in seen_hashes:
            continue
        seen_hashes.add(key)

        existing = entries.get(key) if isinstance(entries.get(key), dict) else {}
        # missing, or translated under an older PROMPT that this description's English is affected by (PROMPT_REVISIONS)
        # - the old translation stays until the new one arrives
        missing_batches = [batch for batch in LANG_BATCHES if not batch_done(existing, batch, description, fields)]
        if not missing_batches:
            reused += 1
            continue

        name = launch.get("name") or launch.get("id") or "unknown"
        merged = dict(existing)
        batch_ok = True
        for batch in missing_batches:
            try:
                result = call_gemini_batch(api_key, fields, batch)
                merged.update(result)
                if all(lang in result for lang in batch):
                    mark_batch_done(merged, batch)
                # kept at once - a run stopped by the quota on the next batch used to lose this one (it was written
                # only after every batch)
                entries[key] = merged
                # See GEMINI_CALL_PACING_SECONDS's own comment - this has to stay at or above
                # the account's real per-model RPM ceiling, not just be "conservative".
                time.sleep(GEMINI_CALL_PACING_SECONDS)
            except GeminiAuthError as e:
                print(f"Error: {e}", file=sys.stderr)
                store["entries"] = entries
                write_output(store)
                return 1
            except GeminiQuotaExceededError as e:
                print(f"{e} - stopping this run, the next scheduled run will resume once the quota resets.", file=sys.stderr)
                store["entries"] = entries
                write_output(store)
                return 0
            except Exception as e:
                batch_ok = False
                print(f"Warning: skipped {name} languages {','.join(batch)}: {e}", file=sys.stderr)
                time.sleep(GEMINI_CALL_PACING_SECONDS)

        if not any(langs_complete({lang: merged.get(lang)}, [lang]) for lang in LANG_NAMES):
            failed += 1
            continue

        entries[key] = merged
        if batch_ok and langs_complete(merged, list(LANG_NAMES)):
            translated += 1
            print(f"Translated: {name}")
        else:
            failed += 1
            print(f"Partial: {name}")

    store["entries"] = entries

    # Update-log comments (#modal-preflight-status-tile in index.html) - Starship launches only,
    # generic "Added launch." placeholder already excluded (see extract_update_comments). Same
    # dedup-by-hash / chunk-and-reuse shape as the names pass just above, since both maps are
    # {hash: {lang: string}} - a comment shared verbatim across launches (rare, but e.g. "GO for
    # launch." could repeat) is only ever translated once.
    update_translated = 0
    update_reused = 0
    update_failed = 0
    seen_comments = set()
    comments_to_translate = []
    for launch in launches:
        for comment in extract_update_comments(launch):
            if comment in seen_comments:
                continue
            seen_comments.add(comment)
            existing_update_entry = updates_store.get(name_hash(comment))
            if not isinstance(existing_update_entry, dict):
                existing_update_entry = {}
            if name_langs_complete(existing_update_entry, list(LANG_NAMES)):
                update_reused += 1
                continue
            comments_to_translate.append(comment)

    # Same chunk size reasoning as NAME_CHUNK_SIZE above - keeps each response comfortably under
    # Gemini's output budget across every language in a batch.
    UPDATE_CHUNK_SIZE = 15
    update_chunks = [
        comments_to_translate[i:i + UPDATE_CHUNK_SIZE]
        for i in range(0, len(comments_to_translate), UPDATE_CHUNK_SIZE)
    ]

    for chunk in update_chunks:
        merged_by_comment = {}
        for c in chunk:
            existing = updates_store.get(name_hash(c))
            merged_by_comment[c] = dict(existing) if isinstance(existing, dict) else {}

        for batch in LANG_BATCHES:
            comments_needing_batch = [c for c in chunk if not name_langs_complete(merged_by_comment[c], batch)]
            if not comments_needing_batch:
                continue
            try:
                result = call_gemini_update_batch(api_key, comments_needing_batch, batch)
                for lang, comment_map in result.items():
                    for c, translated_comment in comment_map.items():
                        if c in merged_by_comment:
                            merged_by_comment[c][lang] = translated_comment
                time.sleep(GEMINI_CALL_PACING_SECONDS)
            except GeminiAuthError as e:
                print(f"Error: {e}", file=sys.stderr)
                for c in chunk:
                    if merged_by_comment.get(c):
                        updates_store[name_hash(c)] = merged_by_comment[c]
                store["updates"] = updates_store
                write_output(store)
                return 1
            except GeminiQuotaExceededError as e:
                print(f"{e} - stopping this run, the next scheduled run will resume once the quota resets.", file=sys.stderr)
                for c in chunk:
                    if merged_by_comment.get(c):
                        updates_store[name_hash(c)] = merged_by_comment[c]
                store["updates"] = updates_store
                write_output(store)
                return 0
            except Exception as e:
                print(f"Warning: skipped update-batch languages {','.join(batch)}: {e}", file=sys.stderr)
                time.sleep(GEMINI_CALL_PACING_SECONDS)

        for c in chunk:
            if merged_by_comment.get(c):
                updates_store[name_hash(c)] = merged_by_comment[c]
                if name_langs_complete(merged_by_comment[c], list(LANG_NAMES)):
                    update_translated += 1
                else:
                    update_failed += 1
            else:
                update_failed += 1

    store["updates"] = updates_store
    print(
        f"Updates: new={update_translated} reused={update_reused} failed={update_failed} "
        f"total_updates={len(updates_store)}"
    )

    # Program names + descriptions: a handful of programs, rarely new, so one small batch per language group.
    # Stored per program as "t": {lang: {"name", "description"}}.
    program_ids = [pid for pid, e in programs_store.items()
                   if isinstance(e, dict) and e.get("name")
                   and not all(isinstance(e.get("t", {}).get(lang), dict) for lang in LANG_NAMES)]
    PROGRAM_CHUNK_SIZE = 6
    for i in range(0, len(program_ids), PROGRAM_CHUNK_SIZE):
        chunk = program_ids[i:i + PROGRAM_CHUNK_SIZE]
        for batch in LANG_BATCHES:
            need = [pid for pid in chunk if any(not isinstance(programs_store[pid]["t"].get(lang), dict) for lang in batch)]
            if not need:
                continue
            texts = []
            for pid in need:
                texts += [programs_store[pid]["name"], programs_store[pid]["description"] or "-"]
            try:
                result = call_gemini_update_batch(api_key, texts, batch, PROGRAM_PROMPT)
                for lang, by_text in result.items():
                    for pid in need:
                        e = programs_store[pid]
                        name_t = by_text.get(e["name"])
                        desc_t = by_text.get(e["description"] or "-")
                        if name_t and (desc_t or not e["description"]) and "{" not in name_t + (desc_t or ""):
                            e["t"][lang] = {"name": name_t, "description": desc_t if e["description"] else ""}
                time.sleep(GEMINI_CALL_PACING_SECONDS)
            except GeminiAuthError as e:
                print(f"Error: {e}", file=sys.stderr)
                write_output(store)
                return 1
            except GeminiQuotaExceededError as e:
                print(f"{e} - stopping this run, the next scheduled run will resume once the quota resets.", file=sys.stderr)
                write_output(store)
                return 0
            except Exception as e:
                print(f"Warning: skipped program languages {','.join(batch)}: {e}", file=sys.stderr)
                time.sleep(GEMINI_CALL_PACING_SECONDS)
    store["programs"] = programs_store

    # The hand-written program cards (program-profiles.json): every text translated per language, stored in the
    # same order as the source list ("programProfiles": {id: {"src": hash of the English texts, "t": {lang: [...]}}});
    # an edited card (new hash) is translated again. Runs last - it's the least urgent pass, so it only uses quota
    # the missions themselves didn't need.
    profiles_path = Path(__file__).parent / "program-profiles.json"
    try:
        profiles = json.loads(profiles_path.read_text(encoding="utf-8")).get("profiles") or {}
    except Exception as e:
        print(f"Warning: couldn't read {profiles_path.name}: {e}", file=sys.stderr)
        profiles = {}
    profile_store = store["programProfiles"]
    langs_all = list(LANG_NAMES)
    PROFILE_LANG_BATCHES = [langs_all[i:i + 4] for i in range(0, len(langs_all), 4)]
    profiles_done = 0
    # At most 2 cards a run (8 calls): all 19 in one run used up the day's quota of every Gemini model the key
    # has - the site's news translations (the Cloudflare worker, same key) were left with only the light model.
    PROFILES_PER_RUN = 2
    profiles_worked = 0
    for pid, prof in profiles.items():
        texts = profile_texts(prof)
        if not texts:
            continue
        src = name_hash(json.dumps(texts, ensure_ascii=False))
        entry = profile_store.get(pid) if isinstance(profile_store.get(pid), dict) else {}
        if entry.get("src") != src:
            entry = {"src": src, "t": {}}
        if all(isinstance(entry["t"].get(lang), list) and len(entry["t"][lang]) == len(texts) for lang in langs_all):
            profile_store[pid] = entry
            profiles_done += 1
            continue
        if profiles_worked >= PROFILES_PER_RUN:
            profile_store[pid] = entry
            continue
        profiles_worked += 1
        for batch in PROFILE_LANG_BATCHES:
            need = [lang for lang in batch if not (isinstance(entry["t"].get(lang), list) and len(entry["t"][lang]) == len(texts))]
            if not need:
                continue
            try:
                result = call_gemini_update_batch(api_key, texts, need, PROFILE_PROMPT, 24576)
                for lang, by_text in result.items():
                    arr = [by_text.get(t) for t in texts]
                    if all(isinstance(x, str) and x.strip() and "{" not in x for x in arr):
                        entry["t"][lang] = arr
                profile_store[pid] = entry
                time.sleep(GEMINI_CALL_PACING_SECONDS)
            except GeminiAuthError as e:
                print(f"Error: {e}", file=sys.stderr)
                store["programProfiles"] = profile_store
                write_output(store)
                return 1
            except GeminiQuotaExceededError as e:
                print(f"{e} - stopping this run, the next scheduled run will resume once the quota resets.", file=sys.stderr)
                store["programProfiles"] = profile_store
                write_output(store)
                return 0
            except Exception as e:
                print(f"Warning: skipped program card {pid} languages {','.join(need)}: {e}", file=sys.stderr)
                time.sleep(GEMINI_CALL_PACING_SECONDS)
        profile_store[pid] = entry
        if all(isinstance(entry["t"].get(lang), list) for lang in langs_all):
            profiles_done += 1
    store["programProfiles"] = profile_store
    print(f"Program cards: {profiles_done}/{len(profiles)} fully translated")
    print(f"Programs: total={len(programs_store)} missions_mapped={len(mission_programs)} "
          f"translated_now={sum(1 for pid in program_ids if all(isinstance(programs_store[pid]['t'].get(l), dict) for l in LANG_NAMES))}/{len(program_ids)}")

    if translated == 0 and failed > 0 and not any(entries.values()):
        print(
            f"Error: Gemini produced no translations (new=0 reused={reused} "
            f"skipped={skipped} failed={failed}). Leaving the JSON file unchanged.",
            file=sys.stderr,
        )
        return 1
    write_output(store)
    print(
        f"Done. new={translated} reused={reused} skipped={skipped} failed={failed} "
        f"total_entries={len(entries)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
