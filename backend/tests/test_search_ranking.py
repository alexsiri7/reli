"""The search ranking and re-embedding rules on their own, with no database (#1963).

``test_search.py`` proves ``backend.search`` wires these rules to Postgres and the embedding
client; these tests pin the scoring formula, ordering, and re-embedding decisions directly.
"""

import ast
import hashlib
import sys
import uuid

import pytest

from backend.search_ranking import (
    Candidate,
    PendingEmbedding,
    Ranked,
    plan_embeddings,
    rank,
    relevance,
    text_digest,
    truncate_text,
    word_score,
)
from backend.tests.test_architecture import BACKEND

A = uuid.UUID(int=1)
B = uuid.UUID(int=2)
C = uuid.UUID(int=3)
D = uuid.UUID(int=4)

MODEL = "openai/text-embedding-3-small"
MAX_BYTES = 8_000


def test_the_ranking_module_imports_only_the_standard_library():
    tree = ast.parse((BACKEND / "search_ranking.py").read_text())
    non_stdlib: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top not in sys.stdlib_module_names:
                    non_stdlib.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                non_stdlib.append("." * node.level + (node.module or ""))
            elif node.module and node.module.split(".")[0] not in sys.stdlib_module_names:
                non_stdlib.append(node.module)

    assert non_stdlib == []


# --- Word score and relevance ----------------------------------------------


def test_word_score_is_the_share_of_query_lexemes_present():
    assert word_score({"lisbon", "flat"}, {"lisbon", "flat", "trip"}) == 1.0
    assert word_score({"lisbon", "flat"}, {"lisbon", "trip"}) == 0.5
    assert word_score({"lisbon", "flat"}, {"passport"}) == 0.0


def test_word_score_is_zero_when_the_query_has_no_lexemes():
    assert word_score(set(), {"lisbon", "flat"}) == 0.0


def test_relevance_averages_words_and_meaning():
    assert relevance(0.5, 0.9) == pytest.approx(0.7)


def test_relevance_uses_words_alone_when_cosine_is_none():
    assert relevance(0.5, None) == 0.5


def test_relevance_floors_a_negative_cosine_at_zero():
    assert relevance(0.5, -0.8) == 0.25
    assert relevance(0.0, -0.8) == 0.0


# --- Ranking ---------------------------------------------------------------


def test_rank_averages_words_and_meaning():
    candidates = [
        Candidate(A, priority=1.0, title="Both", lexemes={"lisbon", "flat"}, vector=[0.6, 0.8]),
        Candidate(B, priority=1.0, title="Meaning only", lexemes=set(), vector=[1.0, 0.0]),
    ]

    ranked = rank(candidates, query_lexemes={"lisbon", "flat"}, query_vector=[1.0, 0.0], limit=10)

    # A: words=1.0, cosine=0.6 -> mean 0.8. B: words=0.0, cosine=1.0 -> mean 0.5.
    assert ranked == [Ranked(A, 0.8), Ranked(B, 0.5)]


def test_rank_floors_a_negative_cosine_at_zero():
    candidates = [
        Candidate(A, priority=1.0, title="Words save it", lexemes={"lisbon"}, vector=[-1.0, 0.0]),
        Candidate(B, priority=1.0, title="Dropped", lexemes=set(), vector=[-1.0, 0.0]),
    ]

    ranked = rank(candidates, query_lexemes={"lisbon"}, query_vector=[1.0, 0.0], limit=10)

    assert ranked == [Ranked(A, 0.5)]


def test_rank_scores_a_thing_without_a_vector_as_zero_cosine_when_meaning_is_available():
    candidates = [
        Candidate(A, priority=1.0, title="Missing vector", lexemes={"lisbon"}, vector=None),
        Candidate(B, priority=1.0, title="Empty vector", lexemes={"lisbon"}, vector=[]),
    ]

    by_meaning = rank(candidates, query_lexemes={"lisbon"}, query_vector=[1.0, 0.0], limit=10)
    by_words = rank(candidates, query_lexemes={"lisbon"}, query_vector=None, limit=10)

    assert by_meaning == [Ranked(B, 0.5), Ranked(A, 0.5)]
    assert by_words == [Ranked(B, 1.0), Ranked(A, 1.0)]


def test_rank_handles_a_query_with_no_lexemes():
    candidates = [
        Candidate(A, priority=1.0, title="Semantic match", lexemes={"lisbon"}, vector=[0.8, 0.6]),
        Candidate(B, priority=1.0, title="Orthogonal", lexemes={"lisbon"}, vector=[0.0, 1.0]),
    ]

    assert rank(candidates, query_lexemes=set(), query_vector=[1.0, 0.0], limit=10) == [Ranked(A, 0.4)]
    assert rank(candidates, query_lexemes=set(), query_vector=None, limit=10) == []


def test_rank_drops_zero_scores_using_the_unrounded_value():
    candidates = [
        Candidate(A, priority=1.0, title="Zero", lexemes=set(), vector=[0.0, 1.0]),
        # Unrounded score is 0.00001 / 2 = 0.000005 (> 0), which rounds to 0.0 at 4 decimals.
        Candidate(B, priority=1.0, title="Tiny positive", lexemes=set(), vector=[0.00001, 1.0]),
    ]

    ranked = rank(candidates, query_lexemes=set(), query_vector=[1.0, 0.0], limit=10)

    assert ranked == [Ranked(B, 0.0)]


def test_rank_breaks_ties_by_priority_descending_then_title_ascending():
    candidates = [
        Candidate(A, priority=1.0, title="Zeta", lexemes={"lisbon"}),
        Candidate(B, priority=3.0, title="Beta", lexemes={"lisbon"}),
        Candidate(C, priority=3.0, title="Alpha", lexemes={"lisbon"}),
        Candidate(D, priority=2.0, title="Gamma", lexemes={"lisbon"}),
    ]

    ranked = rank(candidates, query_lexemes={"lisbon"}, query_vector=None, limit=10)

    assert [item.thing_id for item in ranked] == [C, B, D, A]


def test_rank_orders_by_the_rounded_score_so_equal_displayed_scores_tie_break():
    candidates = [
        # Unrounded 0.50002 -> rounds to 0.5
        Candidate(A, priority=1.0, title="Lower priority", lexemes=set(), vector=[1.00004, 0.0]),
        # Unrounded 0.50001 -> rounds to 0.5
        Candidate(B, priority=5.0, title="Higher priority", lexemes=set(), vector=[1.00002, 0.0]),
    ]

    ranked = rank(candidates, query_lexemes=set(), query_vector=[1.0, 0.0], limit=10)

    assert ranked == [Ranked(B, 0.5), Ranked(A, 0.5)]


def test_rank_applies_limit_after_ordering():
    candidates = [
        Candidate(A, priority=1.0, title="Low", lexemes={"lisbon"}),
        Candidate(B, priority=2.0, title="High", lexemes={"lisbon", "flat"}),
        Candidate(C, priority=3.0, title="Mid", lexemes={"lisbon"}),
    ]

    ranked = rank(candidates, query_lexemes={"lisbon", "flat"}, query_vector=None, limit=2)

    assert ranked == [Ranked(B, 1.0), Ranked(C, 0.5)]


# --- Re-embedding decision -------------------------------------------------


def test_text_digest_matches_the_stored_sha256_format_and_includes_the_model():
    expected = hashlib.sha256(f"{MODEL}\nLisbon trip".encode()).hexdigest()

    assert text_digest(MODEL, "Lisbon trip") == expected
    assert text_digest("other-model", "Lisbon trip") != expected


def test_truncate_text_caps_utf8_bytes_without_splitting_a_character():
    truncated = truncate_text("😀" * 10, max_bytes=10)

    assert len(truncated.encode()) <= 10
    assert truncated == "😀😀"


def test_plan_embeddings_separates_unchanged_changed_missing_and_blank_texts():
    unchanged_digest = text_digest(MODEL, "Lisbon trip")
    stale_digest = text_digest(MODEL, "Old title")

    plan = plan_embeddings(
        {
            A: "Lisbon trip",
            B: "Porto trip",
            C: "New idea",
            D: "   \n\t ",
        },
        stored_digests={
            A: unchanged_digest,
            B: stale_digest,
            D: stale_digest,
        },
        model=MODEL,
        max_bytes=MAX_BYTES,
    )

    assert plan.reusable == [A]
    assert plan.pending == [
        PendingEmbedding(thing_id=B, digest=text_digest(MODEL, "Porto trip"), text="Porto trip"),
        PendingEmbedding(thing_id=C, digest=text_digest(MODEL, "New idea"), text="New idea"),
    ]


def test_plan_embeddings_re_embeds_when_the_model_changes():
    old_model_digest = text_digest("openai/text-embedding-ada-002", "Lisbon trip")

    plan = plan_embeddings(
        {A: "Lisbon trip"},
        stored_digests={A: old_model_digest},
        model=MODEL,
        max_bytes=MAX_BYTES,
    )

    assert plan.reusable == []
    assert plan.pending == [
        PendingEmbedding(thing_id=A, digest=text_digest(MODEL, "Lisbon trip"), text="Lisbon trip"),
    ]


def test_plan_embeddings_truncates_before_blank_check_and_digest():
    plan = plan_embeddings(
        {
            A: " " * 20 + "after cutoff",
            B: "😀" * 10,
        },
        stored_digests={},
        model=MODEL,
        max_bytes=10,
    )

    assert plan.reusable == []
    assert plan.pending == [
        PendingEmbedding(thing_id=B, digest=text_digest(MODEL, "😀😀"), text="😀😀"),
    ]
