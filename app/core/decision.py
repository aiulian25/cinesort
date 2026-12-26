"""One answer to "can this file be renamed without a decision from the user?"

A match result has always said whether a name was FOUND (`matched`) and how
alike the names are (`score`). Neither says whether the file may be renamed
unattended, so each consumer worked that out for itself — the watch worker and
the CLI from the score, the page from a different threshold — and a fact that
contradicts the match had nowhere to be recorded at all.

Every result now carries:

  decision      confirmed   one coherent answer; automatic paths may act on it
                review      a suggestion a person has to look at
                unmatched   no viable candidate
  reason_codes  why it is not confirmed, from the fixed vocabulary below

`eligible` is the single gate for unattended paths. A caller's own score floor
can lift exactly one reason — the score being below the app-wide floor —
because that is the one thing a floor is an opinion about. Every other reason
is a fact about the match, and no threshold argues with it.
"""

from typing import Optional

CONFIRMED = "confirmed"
REVIEW = "review"
UNMATCHED = "unmatched"

# Why a suggestion needs a person.
BELOW_FLOOR = "below_floor"                    # scored under the review floor
COMPETING_CANDIDATES = "competing_candidates"  # several records fit; one must be picked
NEEDS_REVIEW = "needs_review"                  # the producer placed it, but not for certain
TRACK_CONFLICT = "track_conflict"              # the file's own id, title, artist or length says another track
TRACK_CLAIMED_TWICE = "track_claimed_twice"    # more than one file was placed on this track
IMPORTED_PLAN = "imported_plan"                # a document proposed it; nobody here has
COMPANION_HELD = "companion_held"              # a subtitle whose video is held
# Why there is nothing to suggest.
NO_CANDIDATE = "no_candidate"                  # the provider answered, with nothing usable
PROVIDER_FAILED = "provider_failed"            # the provider did not answer
CANCELLED = "cancelled"                        # the user stopped the match first
NO_DESTINATION = "no_destination"              # matched, but the template names nothing
EPISODE_MISSING = "episode_missing"            # the show has no episode at that position
SEASON_UNAVAILABLE = "season_unavailable"      # the season it needs could not be loaded
ORDER_UNMAPPED = "order_unmapped"              # the active episode order does not list it
DATE_AMBIGUOUS = "date_ambiguous"              # several episodes fit the file's date
DATE_UNKNOWN = "date_unknown"                  # nothing aired on or beside the file's date
RANGE_INCOMPLETE = "range_incomplete"          # a multi-episode file names an episode that is not there
RANGE_INVALID = "range_invalid"                # a range that is reversed, oversized or not one run
YEAR_CONFLICT = "year_conflict"                # the file's year and the record's name different releases
ID_CONFLICT = "id_conflict"                    # an id in the name is contradicted by the folder, the type or a remembered choice
ID_UNRESOLVED = "id_unresolved"                # an id in the name could not be looked up; the answer is from the title
TITLE_POSITION_CONFLICT = "title_position_conflict"  # the file's episode title is another episode's

REASON_CODES = frozenset({
    BELOW_FLOOR, COMPETING_CANDIDATES, NEEDS_REVIEW, IMPORTED_PLAN, COMPANION_HELD,
    TRACK_CONFLICT, TRACK_CLAIMED_TWICE,
    NO_CANDIDATE, PROVIDER_FAILED, CANCELLED, NO_DESTINATION,
    EPISODE_MISSING, SEASON_UNAVAILABLE, ORDER_UNMAPPED,
    DATE_AMBIGUOUS, DATE_UNKNOWN, RANGE_INCOMPLETE, RANGE_INVALID, YEAR_CONFLICT,
    ID_CONFLICT, ID_UNRESOLVED, TITLE_POSITION_CONFLICT,
})
MAX_REASON_CODES = 4

# Reasons that mean "more than one answer fits", which is a question for a
# person rather than the absence of an answer.
_SEVERAL_FIT = frozenset({COMPETING_CANDIDATES, DATE_AMBIGUOUS})

# The only reason a caller's own (lower) score floor is allowed to overrule.
_LIFTED_BY_A_FLOOR = frozenset({BELOW_FLOOR})


def _bounded(codes) -> list:
    known = [code for code in (codes or []) if code in REASON_CODES]
    return list(dict.fromkeys(known))[:MAX_REASON_CODES]


def decide(result: dict, review_floor: float) -> dict:
    """The decision fields for one result, from what it already says.

    Reason codes the producer set (an outage, a cancel, a prompt) are kept;
    the ones that follow from the result itself are added here.
    """
    codes = _bounded(result.get("reason_codes"))
    if not result.get("matched") or not result.get("new_path"):
        codes = codes or [NO_CANDIDATE]
        decision = REVIEW if _SEVERAL_FIT.intersection(codes) else UNMATCHED
        return {"decision": decision, "reason_codes": codes}

    if result.get("needs_review"):
        codes.append(NEEDS_REVIEW)
    # A record the user picked by id is a decision already made: its honest,
    # often low, name similarity is not a reason to ask again.
    if not result.get("pinned") and (result.get("score") or 0) < review_floor:
        codes.append(BELOW_FLOOR)
    codes = _bounded(codes)
    return {"decision": REVIEW if codes else CONFIRMED, "reason_codes": codes}


# What each reason means, in a sentence a person can act on. The codes are
# for programs; a CLI user, a log reader or an API client was otherwise
# left with "below_floor" — or, for a weak match, with nothing at all.
SENTENCES = {
    BELOW_FLOOR: "The match is too weak to be trusted without a look.",
    COMPETING_CANDIDATES: "Several records fit this file; one has to be chosen.",
    NEEDS_REVIEW: "The file could not be placed for certain.",
    TRACK_CONFLICT: "The file's own tags say it is a different track.",
    TRACK_CLAIMED_TWICE: "Another file was placed on the same track.",
    IMPORTED_PLAN: "An imported plan proposed this name; nobody has confirmed it here.",
    COMPANION_HELD: "Its video is held, so it is held with it.",
    NO_CANDIDATE: "Nothing was found for this file.",
    PROVIDER_FAILED: "The provider did not answer.",
    CANCELLED: "The match was stopped before this file was looked up.",
    NO_DESTINATION: "The template gives this file no name.",
    EPISODE_MISSING: "The show has no episode at that position.",
    SEASON_UNAVAILABLE: "The season this file needs could not be loaded.",
    ORDER_UNMAPPED: "The show's active episode order does not list this position.",
    DATE_AMBIGUOUS: "More than one episode fits the date in the name.",
    DATE_UNKNOWN: "No episode is known to have aired on the date in the name.",
    RANGE_INCOMPLETE: "The file names a run of episodes, and one of them does not exist.",
    RANGE_INVALID: "The run of episodes the file names is not one a file can hold.",
    YEAR_CONFLICT: "The year in the name belongs to a different release.",
    ID_CONFLICT: "An id in the name or folder points at a different record.",
    ID_UNRESOLVED: "An id in the name could not be looked up; this answer is from the title alone.",
    TITLE_POSITION_CONFLICT: "The episode title in the name belongs to another episode.",
}


def explain(codes, score=None, review_floor=None) -> str:
    """The reason codes as sentences, in the order given."""
    sentences = [SENTENCES[code] for code in _bounded(codes)]
    weak = BELOW_FLOOR in (codes or []) and score is not None and review_floor is not None
    if weak:
        sentences[_bounded(codes).index(BELOW_FLOOR)] = (
            f"Confidence {score:.2f} is below the review threshold {review_floor:.2f}.")
    return " ".join(sentences)


def reason_for(result: dict, review_floor: float) -> Optional[str]:
    """Why this result is not confirmed, in plain language — or None when it
    is. The sentence the matcher wrote for this file comes first: it names
    the years, the episode or the provider. The general one stands in where
    the matcher wrote none, which was every weak match."""
    if result.get("decision") == CONFIRMED:
        return None
    specific = result.get("reason")
    codes = result.get("reason_codes") or []
    if not specific:
        return explain(codes, result.get("score"), review_floor) or None
    also_weak = BELOW_FLOOR in codes and len(codes) > 1
    if not also_weak:
        return specific
    return f"{specific} {explain([BELOW_FLOOR], result.get('score'), review_floor)}"


def inherited(companion: dict) -> dict:
    """The decision of a subtitle paired with `companion`: its video's, whole.
    A subtitle carries no evidence of its own."""
    codes = _bounded(companion.get("reason_codes"))
    if companion.get("decision") != CONFIRMED:
        codes = _bounded([COMPANION_HELD, *codes])
    return {"decision": companion.get("decision", UNMATCHED), "reason_codes": codes}


def eligible(result: Optional[dict], floor: float) -> bool:
    """Can this file be renamed without a decision from the user?

    A result with no decision at all — an older payload — is not eligible:
    nothing has said it is safe.
    """
    if not result or result.get("decision") not in (CONFIRMED, REVIEW):
        return False
    if not result.get("matched") or not result.get("new_path"):
        return False
    if set(result.get("reason_codes") or []) - _LIFTED_BY_A_FLOOR:
        return False
    return (result.get("score") or 0) >= floor
