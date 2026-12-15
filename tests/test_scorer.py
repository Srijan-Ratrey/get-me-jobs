"""Fit scoring, including the three judgement calls that shape the output.

A score you cannot decompose is a score you cannot tune, so the reconciliation
test (components sum to total) matters as much as the boundary cases.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from jobhunter.config import Profile
from jobhunter.matching.scorer import (
    UNKNOWN_MUST_HAVE_CREDIT,
    W_LOCATION,
    W_MUST_HAVE,
    W_NICE_TO_HAVE,
    W_SENIORITY,
    W_TITLE,
    audit_rules,
    matches_location,
    min_years_required,
    required_language,
    requires_clearance,
    score_job,
    stated_level,
)
from jobhunter.models import Job


def make_job(**kw) -> Job:
    defaults = {
        "title": "Data Scientist",
        "canonical_title": "data scientist",
        "location": "Bengaluru",
        "remote": False,
        "description": "We use Python and machine learning.",
        "url": "https://x/1",
        "source": "test",
        "seniority": None,
    }
    return Job(**{**defaults, **kw})


JUNIOR = Profile(
    titles=["Data Scientist", "Machine Learning Engineer", "AI Engineer"],
    must_have_keywords=["python"],
    nice_to_have_keywords=["pytorch", "llm", "nlp", "sql", "docker", "gcp", "rag", "faiss"],
    exclude_keywords=["senior", "staff", "principal", "lead", "manager"],
    locations=["Bengaluru", "India", "Remote"],
    seniority=["junior", "intern"],
    max_years_experience=2,
)


def test_weights_sum_to_one_hundred():
    assert W_TITLE + W_MUST_HAVE + W_NICE_TO_HAVE + W_LOCATION + W_SENIORITY == 100


def test_components_always_reconcile_with_the_total():
    for job in (
        make_job(),
        make_job(title="Senior Data Scientist"),
        make_job(description="8+ years required"),
        make_job(location="Berlin", description="No python here"),
    ):
        score = score_job(job, JUNIOR)
        assert sum(score.components.values()) == score.total
        assert score.as_fit_reasons()["total"] == score.total


def test_perfect_match_scores_at_the_top():
    job = make_job(
        title="Data Scientist",
        seniority="junior",
        description="Python, machine learning, pytorch, llm, nlp, sql, docker, gcp, rag, faiss",
    )
    assert score_job(job, JUNIOR).total == 100


def test_empty_profile_gives_full_credit_without_dividing_by_zero():
    score = score_job(make_job(), Profile())
    assert score.total == 100
    assert score.disqualified is None


# Filler carrying no profile keyword, used to push a description past
# UNINFORMATIVE_DESCRIPTION_CHARS. A must-have absent from a stub is scored as
# unknown, so any test asserting a *confident* zero has to supply text long
# enough for the absence to mean something.
_FILLER = (
    "Our team believes that thoughtful people doing careful work together build "
    "better products than any individual could alone. We care about craft, about "
    "explaining our reasoning, and about leaving things better than we found them. "
) * 8


def judgeable(body: str) -> str:
    """`body` padded until the scorer will draw a negative inference from it."""
    return f"{body}\n\n{_FILLER}"


# --------------------------------------------------------------------------- #
# Decision 1: exclude_keywords match the TITLE only
# --------------------------------------------------------------------------- #


def test_excluded_title_is_a_hard_zero():
    score = score_job(make_job(title="Senior Data Scientist"), JUNIOR)
    assert score.total == 0
    assert score.disqualified == "exclude_keyword:senior"
    assert all(v == 0 for v in score.components.values())


def test_exclude_keywords_are_not_matched_against_the_description():
    """A junior posting mentioning senior colleagues must survive.

    This is the difference between a usable shortlist and an empty one: plenty of
    genuinely junior ads say "you'll work alongside senior engineers".
    """
    job = make_job(
        title="Data Scientist",
        description="Python and machine learning. You will pair with senior engineers "
        "and report to the engineering manager.",
    )
    score = score_job(job, JUNIOR)
    assert score.disqualified is None
    assert score.total > 0


def test_exclude_matching_is_whole_word():
    """ "lead" must not match "leadership", "sr" must not match "srinagar"."""
    profile = Profile(titles=["Engineer"], exclude_keywords=["lead", "sr"])
    assert score_job(make_job(title="Leadership Engineer"), profile).disqualified is None
    assert score_job(make_job(title="Lead Engineer"), profile).disqualified is not None


def test_exclude_keywords_may_be_multi_word_phrases():
    """A role noun disqualifies; the same word as a domain must not.

    The shortlist collects jobs whose title never matched but which coast to ~59
    on must-haves and location alone -- "AI Sales Engineer", "Product Operations
    Analyst". Excluding the bare words would be worse than the disease: "Data
    Scientist - Regional Sales" and "Data Scientist, Marketing Analytics" are
    real matches that say "sales" and "marketing" as the *domain* they work on.
    So the exclusion is the whole role noun, and the phrase boundary is what
    separates the two cases.
    """
    profile = Profile(
        titles=["Data Scientist", "AI Engineer"],
        exclude_keywords=["sales engineer", "operations analyst"],
    )
    assert score_job(make_job(title="AI Sales Engineer"), profile).disqualified == (
        "exclude_keyword:sales engineer"
    )
    assert score_job(make_job(title="Product Operations Analyst"), profile).disqualified == (
        "exclude_keyword:operations analyst"
    )
    # The same words as a domain, attached to a role we do want.
    assert (
        score_job(
            make_job(title="Data Scientist 2 - Digital Banking, Regional Sales"), profile
        ).disqualified
        is None
    )
    assert (
        score_job(make_job(title="Data Scientist, Operations Research"), profile).disqualified
        is None
    )


# --------------------------------------------------------------------------- #
# Decision 2: years of experience is a gate, read as the minimum stated
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "text,expected",
    [
        ("5+ years of experience", 5),
        ("3-5 years", 3),
        ("3–5 years", 3),  # en dash
        ("3—5 years", 3),  # em dash
        ("2 to 4 years", 2),
        ("at least 2 yrs", 2),
        ("4+ YOE", 4),
        ("0–3 years welcome", None),  # explicitly open to freshers
        ("founded in 2019 and grew 10x", None),
        ("no numbers here", None),
        ("", None),
        (None, None),
        # An age requirement is not an experience requirement. Across 20k open
        # postings these are the two biggest spikes in the whole distribution:
        # 1,124 matches at 18 and 312 at 21, every one of them spurious.
        ("You must be at least 18 years of age", None),
        ("Must be 21 years or older", None),
        ("18 years old or above", None),
        ("Must be 18 years of age. 3+ years of experience.", 3),
        # Past 20 the figure is the company's history, not the reader's.
        ("Building on more than 30 years of investing experience", None),
        ("10+ years of experience", 10),
    ],
)
def test_min_years_required(text, expected):
    assert min_years_required(text) == expected


# --------------------------------------------------------------------------- #
# A lower band gated behind a postgraduate degree is a different candidate's
# route, not a cheaper version of this one.
# --------------------------------------------------------------------------- #

G2_QUALIFICATIONS = (
    "4-6 years of experience with a bachelor's degree in a quantitative field "
    "(math, data science, economics, etc.) or a master's degree or PhD with "
    "2-4 years of relevant experience."
)


def test_a_masters_gated_band_does_not_set_the_floor():
    """The posting that made this a bug: it scored 90 for a bachelor's holder."""
    assert min_years_required(G2_QUALIFICATIONS) == 4


def test_the_gated_band_is_used_when_it_is_the_only_one():
    """ "Master's preferred. 3+ years." is one requirement with a note attached.

    Setting every figure aside here would leave the gate blind rather than
    lenient, which is the worse of the two failures.
    """
    assert min_years_required("Master's degree preferred. 3+ years experience.") == 3
    assert min_years_required("Masters/PhD in a quantitative discipline w/ 1 year") == 1


def test_company_history_does_not_outrank_a_gated_requirement():
    """Point72: 'more than 30 years' is the firm's age, and 1 year is the ask."""
    text = (
        "Building on more than 30 years of investing experience. "
        "Masters/PhD in a quantitative discipline w/ 1 year of experience."
    )
    assert min_years_required(text) == 1


def test_a_qualifier_after_the_figure_does_not_gate_it():
    """Looking forward would find 'master' for both figures and discard the lot."""
    assert min_years_required("5 years with a bachelor's, or a master's with 2 years") == 5


def test_the_years_gate_rejects_a_posting_only_open_to_postgraduates():
    job = make_job(title="Data Scientist", description=G2_QUALIFICATIONS)
    score = score_job(job, JUNIOR)
    assert score.total == 0
    assert score.disqualified == "years_required:4"


def test_years_gate_uses_the_smallest_figure_mentioned():
    """Postings bundle several roles' requirements; the max would over-reject."""
    job = make_job(description="Python. Junior track: 1+ years. Senior track: 8+ years.")
    assert score_job(job, JUNIOR).disqualified is None


def test_too_many_years_is_a_hard_zero_even_with_a_neutral_title():
    job = make_job(title="Data Scientist", description="Python. We need 8+ years of experience.")
    score = score_job(job, JUNIOR)
    assert score.total == 0
    assert score.disqualified == "years_required:8"


def test_years_at_the_cap_is_accepted():
    job = make_job(description="Python and ML, 2+ years of experience")
    assert score_job(job, JUNIOR).disqualified is None


def test_the_sources_years_count_when_the_description_states_none():
    """FreeHire sends 1,000 characters of the JD, and its own reading of the rest."""
    job = make_job(title="Data Scientist", description="Python and ML.", min_years=5)
    assert score_job(job, JUNIOR).disqualified == "years_required:5"


def test_a_level_the_source_read_from_the_full_posting_is_excluded_like_the_title():
    """FreeHire rates a plainly titled "Data Scientist" senior from the JD it saw whole."""
    assert score_job(make_job(seniority="senior"), JUNIOR).disqualified == "seniority:senior"
    assert score_job(make_job(seniority="junior"), JUNIOR).disqualified is None
    # The level came from the title's own word, which the title rule already judged.
    staffing = make_job(title="Staffing Data Analyst", seniority="staff")
    assert score_job(staffing, JUNIOR).disqualified is None


def test_a_level_guessed_from_part_of_a_title_word_is_not_a_second_verdict():
    """ "Fellowship" holds "fellow" and "Managerial" holds "manager": substring guesses."""
    for title, level in (
        ("Machine Learning Fellowship", "staff"),
        ("Managerial Data Analyst", "lead"),
    ):
        job = make_job(title=title, seniority=level)
        assert score_job(job, JUNIOR).disqualified is None, title


def test_a_figure_in_the_description_beats_the_sources():
    job = make_job(description="Python and ML, 1+ years of experience", min_years=5)
    assert score_job(job, JUNIOR).disqualified is None


# --------------------------------------------------------------------------- #
# Decision 3: an unmarked title gets partial seniority credit
# --------------------------------------------------------------------------- #


def test_unmarked_seniority_gets_partial_not_zero():
    score = score_job(make_job(seniority=None), JUNIOR)
    assert 0 < score.components["seniority"] < W_SENIORITY


def test_wanted_seniority_gets_full_credit():
    assert score_job(make_job(seniority="junior"), JUNIOR).components["seniority"] == W_SENIORITY


def test_unwanted_seniority_gets_zero():
    # "mid" is not in the profile's wanted levels, but is not an excluded title.
    assert score_job(make_job(seniority="mid"), JUNIOR).components["seniority"] == 0


# --------------------------------------------------------------------------- #
# Location aliasing
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "location",
    ["Bengaluru", "Bangalore", "Hybrid in Bangalore, India", "BLR", "Bangalore, Karnataka"],
)
def test_bengaluru_and_bangalore_are_the_same_city(location):
    """ATS boards use both spellings, sometimes in one response."""
    assert score_job(make_job(location=location), JUNIOR).components["location"] == W_LOCATION


def test_unwanted_location_scores_zero():
    assert (
        score_job(make_job(location="Buenos Aires, Argentina"), JUNIOR).components["location"] == 0
    )


def test_remote_makes_location_moot_only_when_it_is_not_region_locked():
    """Remote is not a free pass.

    This test used to assert that any remote posting earned the full location
    weight. It does not: a remote role anchored to Argentina or the US is remote
    *within that region*, and scoring it 10/10 floated unreachable roles above
    reachable ones. Only a remote posting naming no other region qualifies.
    """
    anchored = make_job(location="Buenos Aires, Argentina", remote=True)
    assert score_job(anchored, JUNIOR).components["location"] == 0

    unanchored = make_job(location="Remote", remote=True)
    assert score_job(unanchored, JUNIOR).components["location"] == W_LOCATION


def test_remote_only_profile_rejects_onsite():
    profile = Profile(titles=["Data Scientist"], remote_only=True)
    assert score_job(make_job(remote=False), profile).components["location"] == 0
    assert score_job(make_job(remote=True), profile).components["location"] == W_LOCATION


# --------------------------------------------------------------------------- #
# Keyword matching
# --------------------------------------------------------------------------- #


def test_keywords_match_whole_words_only():
    """ "gan" must not match "organization", nor "lora" match "exploration"."""
    profile = Profile(
        titles=["Data Scientist"], must_have_keywords=[], nice_to_have_keywords=["gan", "lora"]
    )
    job = make_job(description="Our organization values exploration.")
    assert score_job(job, profile).components["nice_to_have"] == 0

    job = make_job(description="We train GANs with LoRA adapters.")
    assert score_job(job, profile).components["nice_to_have"] > 0


def test_missing_must_have_is_not_a_hard_zero():
    """Only exclude_keywords hard-zero; a missing must-have costs its component."""
    job = make_job(description=judgeable("We use R and Julia."))
    score = score_job(job, JUNIOR)
    assert score.components["must_have"] == 0
    assert score.total > 0
    assert score.disqualified is None


def test_partial_title_overlap_earns_partial_credit():
    score = score_job(make_job(title="Data Science Associate"), JUNIOR)
    assert 0 < score.components["title"] < W_TITLE


def test_unrelated_title_earns_nothing():
    score = score_job(make_job(title="Account Executive"), JUNIOR)
    assert score.components["title"] == 0


# --------------------------------------------------------------------------- #
# Location filtering (separate from location scoring)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "location,remote,expected",
    [
        # Wanted place, named.
        ("Bengaluru", False, True),
        ("Bangalore, Karnataka", False, True),
        ("Hybrid in Bangalore, India", False, True),
        ("Remote - India", True, True),
        # Genuinely open to anyone.
        ("Remote (Anywhere)", True, True),
        ("Worldwide", True, True),
        (None, True, True),
        ("Remote", True, True),
        # Remote, but tied to somewhere else: not reachable from Bengaluru.
        ("USA | Remote", True, False),
        ("Remote - EU", True, False),
        ("United Kingdom", True, False),
        ("Remote, United States", True, False),
        # Plainly elsewhere.
        ("San Francisco, California", False, False),
        ("Buenos Aires, Argentina", False, False),
        ("Berkeley, California, United States", False, False),
    ],
)
def test_matches_location(location, remote, expected):
    """A remote job is not automatically reachable: "USA | Remote" is US-remote."""
    from jobhunter.matching.scorer import matches_location

    assert matches_location(location, remote, ["Bengaluru", "India"]) is expected


def test_matches_location_with_no_preference_accepts_everything():
    from jobhunter.matching.scorer import matches_location

    assert matches_location("San Francisco", False, []) is True


# --------------------------------------------------------------------------- #
# "Remote" in the wanted list is a modality, not a place
# --------------------------------------------------------------------------- #

# The real profile.yaml list. Every case above passes ["Bengaluru", "India"] —
# a list that omits "Remote" — which is exactly why this bug survived the suite:
# adding "Remote" put the bare word into the alias set, so the substring test
# matched "USA | Remote" and 397 unreachable postings entered the shortlist.
WANTED_WITH_REMOTE = ["Bengaluru", "India", "Remote"]


@pytest.mark.parametrize(
    "location,remote,expected",
    [
        # Reachable.
        ("Bengaluru", False, True),
        ("Bangalore, Karnataka", False, True),
        ("Remote - India", True, True),
        ("Remote", True, True),
        ("Remote (Anywhere)", True, True),
        (None, True, True),
        # Region-locked remote: listing "Remote" must not make these reachable.
        ("USA | Remote", True, False),
        ("Remote - California", True, False),
        ("Remote-Friendly, United States; San Francisco, CA", True, False),
        ("Remote - EU", True, False),
        ("Remote, United States", True, False),
        ("Remote - United Kingdom", True, False),
        # The remote flag is set on plenty of onsite US postings in practice.
        ("San Francisco, CA", True, False),
    ],
)
def test_listing_remote_does_not_make_every_remote_job_reachable(location, remote, expected):
    from jobhunter.matching.scorer import matches_location

    assert matches_location(location, remote, WANTED_WITH_REMOTE) is expected


@pytest.mark.parametrize("location", ["Indianapolis, Indiana", "Indiana, United States"])
def test_india_does_not_match_indiana(location):
    """Substring aliasing filed US postings under an India-only shortlist."""
    from jobhunter.matching.scorer import matches_location

    assert matches_location(location, False, WANTED_WITH_REMOTE) is False


def test_scoring_and_filtering_agree_on_location():
    """The two used to run separate checks and disagree.

    Scoring awarded the full 10 for any posting mentioning "remote", so US-only
    roles outranked reachable Bengaluru ones. Whatever the filter rejects must
    not be collecting location points.
    """
    from jobhunter.matching.scorer import matches_location

    profile = Profile(titles=["Data Scientist"], locations=WANTED_WITH_REMOTE)
    for location, remote in [
        ("USA | Remote", True),
        ("Remote - California", True),
        ("Bengaluru", False),
        ("Remote", True),
    ]:
        job = make_job(location=location, remote=remote)
        reachable = matches_location(location, remote, WANTED_WITH_REMOTE)
        awarded = score_job(job, profile).components["location"] == W_LOCATION
        assert awarded is reachable, f"{location!r}: scored {awarded}, filtered {reachable}"


# --------------------------------------------------------------------------- #
# must-have alternatives
# --------------------------------------------------------------------------- #


def test_must_have_is_satisfied_by_any_pipe_separated_alternative():
    """One unwritten word must not forfeit the whole must-have weight.

    71% of otherwise-qualifying postings scored 0/25 because the description
    never typed "python", including ML roles whose text was all PyTorch.
    """
    profile = Profile(titles=["Data Scientist"], must_have_keywords=["python|pytorch|pandas"])

    job = make_job(description="We train models in PyTorch on a large cluster.")
    score = score_job(job, profile)
    assert score.components["must_have"] == W_MUST_HAVE
    # The reason must name what actually matched, not the group.
    assert any("pytorch" in r for r in score.reasons)
    assert not any("'python'" in r for r in score.reasons)

    absent = make_job(description=judgeable("We work in Rust and Go."))
    assert score_job(absent, profile).components["must_have"] == 0


def test_must_have_without_alternatives_is_unchanged():
    """No pipe means exactly the old behaviour."""
    profile = Profile(titles=["Data Scientist"], must_have_keywords=["python"])
    assert (
        score_job(make_job(description="Python here"), profile).components["must_have"]
        == W_MUST_HAVE
    )
    assert (
        score_job(make_job(description=judgeable("PyTorch only")), profile).components["must_have"]
        == 0
    )


def test_must_have_alternatives_still_match_whole_words():
    profile = Profile(titles=["Data Scientist"], must_have_keywords=["python|numpy"])
    assert (
        score_job(make_job(description=judgeable("pythonic numpyish")), profile).components[
            "must_have"
        ]
        == 0
    )


def test_a_stub_description_makes_the_must_have_unknown_not_absent():
    """Absence of evidence is not evidence of absence.

    Small Indian employers post four-line ads, and scoring those 0/25 asserted
    the opposite of the base rate: among descriptions long enough to judge, 78%
    state a must-have, while descriptions under 1k chars state one 6-11% of the
    time. The 25-point penalty landed hardest on exactly the postings this
    profile wants -- "Junior ML Engineer (Computer Vision)" and "Machine
    Learning Engineer Intern", both Bangalore, both stranded in the low 60s
    beneath 400 rows that merely had wordier ads.
    """
    profile = Profile(titles=["ML Engineer"], must_have_keywords=["python|pytorch"])
    stub = make_job(title="Junior ML Engineer", description="Work on computer vision.")
    score = score_job(stub, profile)

    assert score.components["must_have"] == round(W_MUST_HAVE * UNKNOWN_MUST_HAVE_CREDIT)
    # The reason must not claim the skill is missing -- it must say we cannot tell.
    assert any("unknown" in r for r in score.reasons)
    assert not any("missing" in r for r in score.reasons)
    assert score.total == sum(score.components.values())


def test_a_long_description_without_the_must_have_still_scores_zero():
    """The stub rule must not become a blanket amnesty.

    A posting that spells out its stack at length and never mentions Python has
    told us something, and that has to keep costing the component -- otherwise
    the rule stops discriminating at all.
    """
    profile = Profile(titles=["ML Engineer"], must_have_keywords=["python|pytorch"])
    verbose = make_job(description=judgeable("We are a Scala and Spark shop."))
    score = score_job(verbose, profile)
    assert score.components["must_have"] == 0
    assert any("missing" in r for r in score.reasons)


def test_a_stub_that_does_state_the_must_have_gets_full_credit():
    """Evidence always beats the unknown default."""
    profile = Profile(titles=["ML Engineer"], must_have_keywords=["python|pytorch"])
    score = score_job(make_job(description="PyTorch."), profile)
    assert score.components["must_have"] == W_MUST_HAVE
    assert any("pytorch" in r for r in score.reasons)


def test_partial_must_have_credit_is_proportional_across_groups():
    profile = Profile(
        titles=["Data Scientist"], must_have_keywords=["python|pytorch", "sql|bigquery"]
    )
    job = make_job(description="We use pandas and pytorch daily.")
    assert score_job(job, profile).components["must_have"] == round(W_MUST_HAVE / 2)


REPO_ROOT = Path(__file__).resolve().parent.parent

# The versioned file is profile.example.yaml; profile.yaml is what `init` copies
# out of it and the user then edits, and it is gitignored. Checking only the
# latter meant this test passed on the author's machine and failed on every
# clean checkout with FileNotFoundError -- CI had been red since 2026-09-01 for
# that reason alone. Check the shipped file always, and the local one too when
# it happens to exist, since that is the one that actually scores the jobs.
_PROFILES = [
    "profile.example.yaml",
    pytest.param(
        "profile.yaml",
        marks=pytest.mark.skipif(
            not (REPO_ROOT / "profile.yaml").is_file(),
            reason="profile.yaml is gitignored and absent on a clean checkout",
        ),
    ),
]


@pytest.mark.parametrize("filename", _PROFILES)
def test_a_shipped_profile_still_scores_a_perfect_job_at_one_hundred(filename):
    """Guards both profiles against a typo in the pipe group."""
    from jobhunter.config import load_profile

    profile = load_profile(REPO_ROOT / filename)
    job = make_job(
        title="Machine Learning Engineer",
        location="Bengaluru",
        seniority="junior",
        description=(
            "Python, machine learning, deep learning, pytorch, llm, nlp, sql, docker, "
            "rag, embeddings, statistics, mlops"
        ),
    )
    assert score_job(job, profile).total == 100


# --------------------------------------------------------------------------- #
# Remote roles tied to a region in prose, not in the location field
# --------------------------------------------------------------------------- #

WANTED = ["Bengaluru", "India", "Remote"]


@pytest.mark.parametrize(
    "description",
    [
        "Location Remote (U.S. preferred)",  # Fetch
        "This position can be based anywhere in the US.",  # OpenSesame
        "Eligibility: U.S. citizenship required.",  # RapidFort
        "you are authorized to work in the U.S. after an offer",  # Talkiatry
        "Eligible to work in Germany.",  # Orcrist
        "The role is based in Spain. Way of Working: Remote / Hybrid",  # Clarity AI
        "Remote workforce primarily (U.S. based only)",  # GuidePoint
        "Paris / Hybrid / Remote (Europe)",  # Twin
    ],
)
def test_a_remote_role_restricted_in_the_description_is_not_reachable(description):
    assert matches_location("Remote", True, WANTED) is True
    assert matches_location("Remote", True, WANTED, description) is False


@pytest.mark.parametrize(
    "description",
    [
        "Fully remote. Remote within the US or India.",  # a wanted place follows
        "Questions? Email us only after applying.",  # lower-case "us" is not a country
        "We hire across 30 countries, fully remote.",
    ],
)
def test_an_open_remote_role_is_still_reachable(description):
    assert matches_location("Remote", True, WANTED, description) is True


def test_anywhere_in_a_region_is_tied_to_that_region():
    assert matches_location("Anywhere in Latin America", True, WANTED) is False
    assert matches_location("Global (Remote)", True, WANTED) is True


def test_a_keyword_matches_across_a_line_break():
    """html_to_text puts inline tags on their own lines: "<b>machine</b> learning"."""
    from jobhunter.matching.scorer import _contains_word

    assert _contains_word("We use\nmachine\nlearning daily", "machine learning")
    assert not _contains_word("machine-learning", "machine learning")


# --------------------------------------------------------------------------- #
# Language and clearance gates. Sentences are verbatim from open postings.
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Fluent in German and English, with the credibility to engage", "german"),
        ("Full professional proficiency in Japanese is mandatory", "japanese"),
        ("- Native Kannada with strong professional English proficiency", "kannada"),
        ("Coding Specialist (Fluent in Hindi) - Freelance AI Trainer Project", "hindi"),
        # A choice among languages, none of them spoken.
        (
            "- Fluent in written and spoken English and either German, French, Spanish or Italian",
            "german",
        ),
        # Softened: a preference, not a requirement.
        ("Outstanding English skills, knowledge of Spanish is a plus (not required)", None),
        ("Native English and (Bonus) Fluency in French, German, Spanish or Italian", None),
        # The name as an adjective, with no fluency word beside it.
        ("Experience selling to German automotive manufacturers is required", None),
        ("You will own our expansion into the Japanese market", None),
        ("Fluent English required", None),
        # Found in review: an audience, a verb, and a weak cue a comma away.
        ("Experience selling into Spanish-speaking markets", None),
        ("Polish written specs before they go to review", None),
        ("Strong written and verbal communication, experience with the Japanese market", None),
        (None, None),
    ],
)
def test_required_language(text, expected):
    assert required_language(text, ["English"]) == expected


def test_a_spoken_language_satisfies_the_requirement():
    assert (
        required_language(
            "- Native Kannada with strong professional English", ["English", "Kannada"]
        )
        is None
    )
    # Case-insensitive on the profile side too.
    assert required_language("Fluent in Hindi", ["hindi"]) is None


def test_language_gate_is_off_until_languages_are_set():
    job = make_job(description="Fluent in German and English is required.")
    assert score_job(job, JUNIOR).disqualified is None
    gated = JUNIOR.model_copy(update={"languages": ["English"]})
    assert score_job(job, gated).disqualified == "language:german"
    assert score_job(job, gated).total == 0


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Active TS/SCI security clearance.", True),
        ("Clearance Level: Secret, Must Have Clearance to Start", True),
        (
            "MUST possess Active TS/SCI clearance (Poly preferred) is required prior to starting.",
            True,
        ),
        ("Ability to obtain and maintain a US Top Secret clearance", True),
        # Softened.
        ("Government security clearance (preferred)", False),
        ("Existing Secret/TS clearance or eligibility is a significant plus.", False),
        # Not the security sense.
        ("documentation, customs clearance, Incoterms application", False),
        ("Understand creepage and clearance definitions for PCB layout", False),
        # Saying it is unnecessary.
        ("Security clearance is not required for this role.", False),
        ("No security clearance required.", False),
        ("Clearance Level: None", False),
        (None, False),
    ],
)
def test_requires_clearance(text, expected):
    assert requires_clearance(text) is expected


def test_clearance_gate_and_its_opt_out():
    job = make_job(description="Requires an active Secret clearance.")
    assert score_job(job, JUNIOR).disqualified == "clearance"
    eligible = JUNIOR.model_copy(update={"eligible_for_clearance": True})
    assert score_job(job, eligible).disqualified is None


def test_score_without_gates_ignores_every_hard_rule():
    job = make_job(
        title="Senior Data Scientist", description="Python. 8+ years. Active TS/SCI clearance."
    )
    assert score_job(job, JUNIOR).total == 0
    assert score_job(job, JUNIOR, gates=False).total > 0


def test_audit_charges_each_zero_to_the_rule_that_decided_it():
    from jobhunter.models import Company

    acme = Company(name="Acme")
    jobs = [
        make_job(title="Senior Data Scientist", company=acme),  # good fit, zeroed by "senior"
        make_job(title="Senior Account Executive", description="Quota.", company=acme),  # poor fit
        make_job(title="Data Scientist", description="Python, 6+ years.", company=acme),
        make_job(title="Data Scientist", company=acme),  # passes every rule
    ]
    audits = {a.rule: a for a in audit_rules(jobs, JUNIOR)}

    assert set(audits) == {"exclude_keyword:senior", "years_required:6"}
    senior = audits["exclude_keyword:senior"]
    assert senior.zeroed == 2 and senior.would_pass == 1
    assert senior.examples[0][1:] == ("Senior Data Scientist", "Acme")
    assert audits["years_required:6"].would_pass == 1


# --------------------------------------------------------------------------- #
# An overall requirement is not lowered by a skill carved out of it.
# Sentences are verbatim from open postings that passed a 2-year cap.
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "text,expected",
    [
        (
            "Experience Range: 4–6 years of professional software engineering experience, "
            "including at least 2 years specifically focused on applied AI in production systems",
            4,
        ),
        (
            "Profile Description: 8+ years of software engineering experience. 2 years of hands-on "
            "experience in developing agentic applications",
            8,
        ),
        ("Overall IT Exp: 6.5+years MLE, GenAI, Data Science Exp: 2+ Yrs", 7),
        # The same posting as stored: each label on the line above its value.
        ("Overall IT Exp:\n6.5+years\nMLE, GenAI, Data Science Exp:\n2+ Yrs", 7),
        (
            "Requirements 4–7 years of experience in AI/ML engineering, including at least 2 years "
            "of hands-on LLM deployment",
            4,
        ),
        # Fiserv's "Data Scientist - Specialist": the second carve-out follows "and".
        (
            "5-7 years in data science or ML engineering, including 3+ years deploying "
            "production ML and 2+ years in fraud detection",
            5,
        ),
        # A carve-out list long enough to outrun the 140-character clause.
        (
            "Experience Range: 6 to 8 years of experience developing modern software "
            "applications, including at least 5 years building and optimizing machine learning "
            "pipelines with Java, Python, or Scala, and 4 years working with distributed systems",
            6,
        ),
        # "including" in an unrelated sentence carves nothing out.
        ("Familiarity with tools including Python and SQL. 1+ years of experience", 1),
        # Unchanged where nothing is carved out.
        ("2+ years of relevant experience, including 1 year in NLP", 2),
        ("0 to 2 years of relevant experience, including internships", None),
        ("1.5+ years of professional software development experience", 2),
        # Years offered instead of a degree are not the requirement for a graduate.
        (
            "Bachelor's degree in technology, mathematics or a STEM discipline or 5+ years of "
            "professional experience in software engineering. 2+ years with Python",
            2,
        ),
    ],
)
def test_a_skill_figure_does_not_lower_the_overall_requirement(text, expected):
    assert min_years_required(text) == expected


@pytest.mark.parametrize(
    "text,expected",
    [
        (
            "... code reviews. Assistant Vice President Expectations To advise and influence",
            "assistant vice president",
        ),
        ("Seniority level: Mid-Senior level", "mid-senior level"),
        ("Corporate Title: AVP", "avp"),
        ("Seniority level: Entry level", "entry level"),
        ("Analyst Expectations To meet the needs of stakeholders", None),
        ("We value people at every level.", None),
    ],
)
def test_stated_level(text, expected):
    assert stated_level(text) == expected


def test_a_level_stated_in_the_description_is_a_hard_zero_when_the_profile_excludes_it():
    profile = JUNIOR.model_copy(update={"exclude_keywords": ["senior", "vice president", "avp"]})
    barclays = make_job(
        title="Gen AI Engineer", description="Python. Assistant Vice President Expectations."
    )
    assert score_job(barclays, profile).disqualified == "stated_level:vice president"
    entry = make_job(title="Data Scientist", description="Python. Seniority level: Entry level")
    assert score_job(entry, profile).disqualified is None
