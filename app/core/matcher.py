"""
Similarity matching. Scores a detected file against provider metadata on
several independent metrics — title, season/episode, air date, year — so a
weak signal on one cannot carry a match on its own.
"""

import re
import unicodedata
from datetime import datetime
from difflib import SequenceMatcher
from typing import Optional


def normalize(text: str) -> str:
    """Normalize text for comparison: strips accents, lowercases, collapses
    whitespace and turns punctuation into separators."""
    # Decompose unicode, strip combining marks (accents)
    text = unicodedata.normalize("NFD", text)
    text = "".join(c for c in text if unicodedata.category(c) != "Mn")
    text = text.lower()
    # Normalize separators
    text = re.sub(r'[._\-–—:;!?,\'\"()[\]{}]', ' ', text)
    text = re.sub(r'\s+', ' ', text)
    return text.strip()


def tokenize(text: str) -> list[str]:
    """Split normalized text into word tokens."""
    return normalize(text).split()


def name_similarity(a: str, b: str) -> float:
    """How alike two titles are: a SequenceMatcher ratio over the normalized
    forms, so case, accents and punctuation do not count against a match."""
    a_norm = normalize(a)
    b_norm = normalize(b)
    if not a_norm or not b_norm:
        return 0.0
    return SequenceMatcher(None, a_norm, b_norm).ratio()


def common_sequence_length(a: str, b: str) -> float:
    """The longest run of words the two titles share, as a ratio of the
    shorter one — so "The Office" inside "The Office (US)" scores high."""
    tokens_a = tokenize(a)
    tokens_b = tokenize(b)
    if not tokens_a or not tokens_b:
        return 0.0

    sm = SequenceMatcher(None, tokens_a, tokens_b)
    match = sm.find_longest_match(0, len(tokens_a), 0, len(tokens_b))
    common_len = match.size
    max_len = max(len(tokens_a), len(tokens_b))
    return common_len / max_len if max_len > 0 else 0.0


def substring_match(a: str, b: str) -> float:
    """Whether one title contains the other outright, which a word-by-word
    comparison can miss when one side carries extra tokens."""
    a_norm = normalize(a)
    b_norm = normalize(b)
    if not a_norm or not b_norm:
        return 0.0
    if a_norm in b_norm or b_norm in a_norm:
        shorter = min(len(a_norm), len(b_norm))
        longer = max(len(a_norm), len(b_norm))
        return shorter / longer
    return 0.0


def season_episode_match(
    file_season: Optional[int],
    file_episode: Optional[int],
    meta_season: int,
    meta_episode: int,
) -> float:
    """Season/episode agreement: 1.0 for an exact pair and -1.0 for anything
    else — a wrong position is evidence AGAINST a match, not merely an
    absence of evidence. That includes the right episode number in the wrong
    season: every season has an episode 7, so the number agreeing says
    nothing, and crediting it is what made S02E07 look like S01E07."""
    if file_season is not None and file_episode is not None:
        if file_season == meta_season and file_episode == meta_episode:
            return 1.0
        return -1.0
    if file_episode is not None:
        if file_episode == meta_episode:
            return 0.8
        return -0.5
    return 0.0


def absolute_episode_match(file_absolute: Optional[int], meta_absolute: int) -> float:
    """Absolute episode number matching (common for anime)."""
    if file_absolute is not None:
        if file_absolute == meta_absolute:
            return 0.8  # capped: a partial agreement is not an exact one
        return -0.5
    return 0.0


# Release years a year apart are the same release: a festival premiere, a
# regional date, a provider that lists the other one.
YEAR_TOLERANCE = 1


def _as_year(value) -> Optional[int]:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def years_conflict(file_year, meta_year) -> bool:
    """Do two KNOWN years name different releases?

    A year that is missing or unreadable is missing evidence, never a
    conflict. This is the fact behind `year_match`'s penalty, kept as a fact:
    a weighted penalty can be outvoted by a perfect title — which is how a
    1995 file was renamed to the 1986 film of the same name.
    """
    file_year, meta_year = _as_year(file_year), _as_year(meta_year)
    if file_year is None or meta_year is None:
        return False
    return abs(file_year - meta_year) > YEAR_TOLERANCE


def year_match(file_year: Optional[int], meta_year: Optional[int]) -> float:
    """Year matching with ±1 tolerance.

    Both sides are coerced: providers hand back years as ints, strings
    ("2026") and occasionally junk, and a metric has no business turning a
    type mismatch into a 500 that fails every file in the batch. An
    unparseable year simply carries no signal.
    """
    try:
        file_year = int(file_year) if file_year is not None else None
        meta_year = int(meta_year) if meta_year is not None else None
    except (TypeError, ValueError):
        return 0.0
    if file_year is None or meta_year is None:
        return 0.0
    diff = abs(file_year - meta_year)
    if diff == 0:
        return 1.0
    if diff == 1:
        return 0.8
    return -0.5


# Human-readable labels for each metric, used by the breakdown view.
def _dates_within_one_day(a: str, b: str) -> bool:
    """True when two YYYY-MM-DD dates are at most one calendar day apart.
    datetime arithmetic, so month/year boundaries (2024-01-01 vs 2023-12-31)
    are handled correctly. Malformed input → False, never a crash."""
    try:
        da = datetime.strptime(a, "%Y-%m-%d")
        db = datetime.strptime(b, "%Y-%m-%d")
    except (TypeError, ValueError):
        return False
    return abs((da - db).days) <= 1


METRIC_LABELS = {
    "sxe": "Season/Episode",
    "abs": "Absolute number",
    "name": "Name similarity",
    "seq": "Word sequence",
    "sub": "Substring",
    "year": "Year",
    "date": "Air date",
    # Music-only: MusicBrainz's own 0-100 relevance, blended into the music
    # score in main.py (which builds that score_detail by hand — music
    # doesn't flow through cascade_breakdown).
    "mb": "MusicBrainz relevance",
}

# The metrics that say WHICH show or film a file is. Season/episode, absolute
# number and air date only say where a file sits inside a show — every show
# has an S01E01 — so they can confirm an episode but never vouch for the show.
IDENTITY_METRICS = frozenset({"name", "seq", "sub", "year"})
IDENTITY_GROUP = "identity"
POSITION_GROUP = "position"


def _score_components(
    file_name: str,
    file_season: Optional[int],
    file_episode: Optional[int],
    file_absolute: Optional[int],
    file_year: Optional[int],
    meta_name: str,
    meta_season: int = 0,
    meta_episode: int = 0,
    meta_absolute: int = 0,
    meta_year: Optional[int] = None,
    file_date: Optional[str] = None,
    meta_air_date: Optional[str] = None,
) -> list[tuple[str, float, float]]:
    """Compute the individual (metric, value, weight) tuples that make up a
    cascade score. Shared by cascade_score() and cascade_breakdown() so the
    aggregate and the explanation can never drift apart."""

    file_name = file_name or ""
    meta_name = meta_name or ""
    scores: list[tuple[str, float, float]] = []

    # 1. Season/Episode match (highest weight)
    se = season_episode_match(file_season, file_episode, meta_season, meta_episode)
    if se != 0:
        scores.append(("sxe", se, 3.0))

    # 2. Absolute episode match
    ae = absolute_episode_match(file_absolute, meta_absolute)
    if ae != 0:
        scores.append(("abs", ae, 2.0))

    # 3. Name similarity
    ns = name_similarity(file_name, meta_name)
    scores.append(("name", ns, 2.0))

    # 4. Common sequence
    cs = common_sequence_length(file_name, meta_name)
    scores.append(("seq", cs, 1.5))

    # 5. Substring match
    ss = substring_match(file_name, meta_name)
    scores.append(("sub", ss, 1.0))

    # 6. Year match
    ym = year_match(file_year, meta_year)
    if ym != 0:
        scores.append(("year", ym, 1.0))

    # 7. Air-date match (daily shows: filename date vs. episode air date).
    # Both sides are already normalized to YYYY-MM-DD (detector DATE_PATTERN
    # and the TMDb/TVmaze clients). Exact scores 1.0; ±1 day scores 0.9 —
    # files are stamped with the LOCAL broadcast date, which is routinely one
    # day off the provider's air date across timezones.
    if file_date and meta_air_date:
        if file_date == meta_air_date:
            scores.append(("date", 1.0, 3.0))
        elif _dates_within_one_day(file_date, meta_air_date):
            scores.append(("date", 0.9, 3.0))

    return scores


def _aggregate(scores: list[tuple[str, float, float]]) -> float:
    """Weighted average of metric components, clamped to 0.0–1.0."""
    if not scores:
        return 0.0
    total_weight = sum(w for _, _, w in scores)
    weighted_sum = sum(s * w for _, s, w in scores)
    return max(0.0, min(1.0, weighted_sum / total_weight))


def cascade_score(
    file_name: str,
    file_season: Optional[int],
    file_episode: Optional[int],
    file_absolute: Optional[int],
    file_year: Optional[int],
    meta_name: str,
    meta_season: int = 0,
    meta_episode: int = 0,
    meta_absolute: int = 0,
    meta_year: Optional[int] = None,
) -> float:
    """The headline confidence of cascade_breakdown(), alone."""
    return cascade_breakdown(
        file_name, file_season, file_episode, file_absolute, file_year,
        meta_name, meta_season, meta_episode, meta_absolute, meta_year,
    )["score"]


def _confidence(scores: list[tuple[str, float, float]], compared_name: str) -> dict:
    evidence = _aggregate(scores)
    identity = _aggregate([s for s in scores if s[0] in IDENTITY_METRICS])
    return {
        # Conservative on purpose: strong episode evidence cannot lift a weak
        # title, and a strong title cannot hide a contradicted episode.
        "score": round(min(evidence, identity), 3),
        "identity": round(identity, 3),
        "evidence": round(evidence, 3),
        "compared_name": compared_name,
        "components": [
            {
                "metric": name,
                "label": METRIC_LABELS.get(name, name),
                "value": round(value, 3),
                "weight": weight,
                "group": IDENTITY_GROUP if name in IDENTITY_METRICS else POSITION_GROUP,
            }
            for (name, value, weight) in scores
        ],
    }


def cascade_breakdown(
    file_name: str,
    file_season: Optional[int],
    file_episode: Optional[int],
    file_absolute: Optional[int],
    file_year: Optional[int],
    meta_name: str,
    meta_season: int = 0,
    meta_episode: int = 0,
    meta_absolute: int = 0,
    meta_year: Optional[int] = None,
    file_date: Optional[str] = None,
    meta_air_date: Optional[str] = None,
    meta_original_name: Optional[str] = None,
) -> dict:
    """The one confidence calculation: the headline score and every number the
    UI shows to explain it.

    `identity` is the weighted average of the title metrics, `evidence` that of
    all metrics, and `score` the lower of the two. A file is compared with the
    display title and with the original title, and the comparison that
    identifies it better is the one reported, so a localized filename is
    explained by the title it actually resembles.
    """
    names = [meta_name]
    if meta_original_name and normalize(meta_original_name) != normalize(meta_name or ""):
        names.append(meta_original_name)
    breakdowns = [
        _confidence(_score_components(
            file_name, file_season, file_episode, file_absolute, file_year,
            name, meta_season, meta_episode, meta_absolute, meta_year,
            file_date=file_date, meta_air_date=meta_air_date,
        ), name or "")
        for name in names
    ]
    return max(breakdowns, key=lambda b: b["identity"])


def find_best_match(
    file_name: str,
    file_season: Optional[int],
    file_episode: Optional[int],
    file_absolute: Optional[int],
    file_year: Optional[int],
    candidates: list[dict],
) -> Optional[dict]:
    """Find the best matching candidate from a list of metadata results.
    Each candidate should have: name, season, episode, (absolute, year).
    Returns the best match with score, or None."""

    best = None
    best_score = 0.0

    for candidate in candidates:
        score = cascade_score(
            file_name=file_name,
            file_season=file_season,
            file_episode=file_episode,
            file_absolute=file_absolute,
            file_year=file_year,
            meta_name=candidate.get("name", ""),
            meta_season=candidate.get("season", 0),
            meta_episode=candidate.get("episode", 0),
            meta_absolute=candidate.get("absolute", 0),
            meta_year=candidate.get("year"),
        )
        if score > best_score:
            best_score = score
            best = {**candidate, "_score": round(score, 3)}

    return best
