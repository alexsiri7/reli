"""search_things (#1948): what is sent to the embedding service, and when, and what the answer says.

The acceptance scenarios live in ``test_second_brain.py``; these hold the owner's constraints on the
embedding call — saving never reaches it, a Thing is embedded once and again only when its text
changes, Reli's own records are sent only when a search asks for them — and the words fallback.
"""

import asyncio
import logging
import uuid

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from backend import embeddings
from backend.db_models import BRIEFING_TAG
from backend.mcp_server import archive_thing, create_thing, reli_mcp, search_things, update_thing


def _titles(found):
    return [item["thing"]["title"] for item in found["result"]]


def _sent(fake_embedder):
    return [text for batch in fake_embedder.calls for text in batch]


def test_a_thing_is_embedded_once_and_again_only_when_its_text_changes(tools, fake_embedder):
    thing = create_thing(actor="claude_interactive", title="Lisbon trip")
    search_things(query="Lisbon")
    fake_embedder.calls.clear()

    search_things(query="Lisbon")
    update_thing(actor="claude_interactive", thing_id=uuid.UUID(thing["id"]), priority=3.0)
    search_things(query="Lisbon")

    assert _sent(fake_embedder) == ["Lisbon", "Lisbon"]

    fake_embedder.calls.clear()
    update_thing(actor="claude_interactive", thing_id=uuid.UUID(thing["id"]), title="Porto trip")
    found = search_things(query="Porto")

    assert _sent(fake_embedder) == ["Porto", "Porto trip"]
    assert _titles(found) == ["Porto trip"]


def test_a_reused_embedding_still_scores_a_meaning_only_match(tools, fake_embedder):
    create_thing(actor="claude_interactive", title="creatures learn")
    first = search_things(query="characters adapt")
    fake_embedder.calls.clear()

    second = search_things(query="characters adapt")

    assert _sent(fake_embedder) == ["characters adapt"]
    assert _titles(second) == ["creatures learn"]
    assert second["by_meaning"] is True
    assert second["result"][0]["score"] == first["result"][0]["score"]


def test_existing_things_are_embedded_in_batches_once(tools, fake_embedder, monkeypatch):
    monkeypatch.setattr(embeddings, "BATCH_SIZE", 2)
    for title in ("Lisbon trip", "Lisbon flat", "Lisbon tiles"):
        create_thing(actor="claude_interactive", title=title)

    search_things(query="Lisbon")

    assert [len(batch) for batch in fake_embedder.calls] == [1, 2, 1]
    assert sorted(_sent(fake_embedder)[1:]) == ["Lisbon flat", "Lisbon tiles", "Lisbon trip"]

    fake_embedder.calls.clear()
    found = search_things(query="Lisbon")

    assert fake_embedder.calls == [["Lisbon"]]
    assert found["by_meaning"] is True


def test_a_failure_part_way_keeps_the_batches_already_embedded(tools, fake_embedder, monkeypatch):
    monkeypatch.setattr(embeddings, "BATCH_SIZE", 2)
    titles = {"Lisbon trip", "Lisbon flat", "Lisbon tiles"}
    for title in titles:
        create_thing(actor="claude_interactive", title=title)

    def down_after_the_first_batch(texts):
        if len(fake_embedder.calls) == 2:
            raise embeddings.EmbeddingUnavailable("down")
        return fake_embedder(texts)

    monkeypatch.setattr(embeddings, "embed", down_after_the_first_batch)
    partial = search_things(query="Lisbon")
    assert partial["by_meaning"] is False
    assert set(_titles(partial)) == titles
    first_batch = set(fake_embedder.calls[1])

    monkeypatch.setattr(embeddings, "embed", fake_embedder)
    fake_embedder.calls.clear()
    found = search_things(query="Lisbon")

    assert found["by_meaning"] is True
    assert fake_embedder.calls[0] == ["Lisbon"]
    assert set(_sent(fake_embedder)[1:]) == titles - first_batch


def test_a_long_text_is_cut_to_what_the_model_accepts_in_any_script(tools, fake_embedder):
    create_thing(actor="claude_interactive", title="Lisbon trip", description="😀" * 5_000)
    create_thing(actor="claude_interactive", title="서울 여행", description="여행 계획 " * 3_000)

    assert search_things(query="Lisbon")["by_meaning"] is True
    # 8191 tokens is the model's limit, and no token is shorter than a byte.
    assert all(len(text.encode()) <= 8191 for text in _sent(fake_embedder))


def test_saving_never_calls_the_embedding_service(tools, fake_embedder):
    thing = create_thing(actor="claude_interactive", title="Lisbon trip", notes={"plan": "fly out on Friday"})
    update_thing(actor="claude_interactive", thing_id=uuid.UUID(thing["id"]), description="the long weekend")

    assert fake_embedder.calls == []


def test_without_the_embedding_service_the_search_answers_by_words_and_says_so(tools, fake_embedder):
    fake_embedder.available = False
    create_thing(actor="claude_interactive", title="Lisbon trip")
    create_thing(actor="claude_interactive", title="renew passport")

    found = search_things(query="Lisbon")

    assert _titles(found) == ["Lisbon trip"]
    assert found["by_meaning"] is False

    fake_embedder.available = True
    found = search_things(query="Lisbon")

    assert found["by_meaning"] is True
    assert "Lisbon trip" in _sent(fake_embedder)


def test_reli_own_records_are_sent_only_when_their_tags_are_asked_for(tools, fake_embedder):
    create_thing(
        actor="claude_scheduled",
        title="Briefing for Tuesday",
        description="The Lisbon trip needs its flights booked this week.",
        tags=[BRIEFING_TAG],
    )
    create_thing(actor="claude_interactive", title="Lisbon trip")

    search_things(query="Lisbon")

    assert not any("Briefing" in text for text in _sent(fake_embedder))
    assert _titles(search_things(query="Lisbon", tags=[BRIEFING_TAG])) == ["Briefing for Tuesday"]


def test_an_archived_thing_is_found_only_when_asked_for(tools):
    thing = create_thing(actor="claude_interactive", title="Lisbon trip")
    archive_thing(actor="claude_interactive", thing_id=uuid.UUID(thing["id"]))

    assert _titles(search_things(query="Lisbon")) == []
    assert _titles(search_things(query="Lisbon", active=None)) == ["Lisbon trip"]


def test_the_most_relevant_comes_first_with_a_score_between_zero_and_one(tools):
    create_thing(actor="claude_interactive", title="Book the Lisbon flat")
    create_thing(actor="claude_interactive", title="Lisbon trip")
    create_thing(actor="claude_interactive", title="renew passport")

    found = search_things(query="Lisbon flat")

    assert _titles(found) == ["Book the Lisbon flat", "Lisbon trip"]
    assert all(0 < item["score"] <= 1 for item in found["result"])


def test_the_limit_is_bounded_at_fifty(tools):
    with pytest.raises(ToolError):
        asyncio.run(reli_mcp.call_tool("search_things", {"query": "Lisbon", "limit": 51}))


def test_a_blank_query_is_refused(tools):
    with pytest.raises(ToolError):
        asyncio.run(reli_mcp.call_tool("search_things", {"query": "   "}))


def _refuse_containing(monkeypatch, fake_embedder, word: str) -> list[list[str]]:
    sent: list[list[str]] = []

    def embed_or_refuse(texts):
        sent.append(list(texts))
        if any(word in text for text in texts):
            raise embeddings.EmbeddingRefused("HTTP 400")
        return fake_embedder(texts)

    monkeypatch.setattr(embeddings, "embed", embed_or_refuse)
    return sent


def test_a_refused_text_costs_only_its_own_thing_its_meaning(tools, fake_embedder, monkeypatch, caplog):
    monkeypatch.setattr(embeddings, "BATCH_SIZE", 3)
    good_titles = [f"creatures learn {i}" for i in range(5)]
    create_thing(actor="claude_interactive", title=good_titles[0])
    bad = create_thing(actor="claude_interactive", title="forbidden flat")
    for title in good_titles[1:]:
        create_thing(actor="claude_interactive", title=title)

    sent = _refuse_containing(monkeypatch, fake_embedder, "forbidden")
    with caplog.at_level(logging.DEBUG):
        found = search_things(query="characters adapt")

    assert found["by_meaning"] is True
    assert found["words_only"] == 1
    assert set(_titles(found)) == set(good_titles)
    assert bad["id"] in caplog.text
    assert "forbidden flat" not in caplog.text

    sent.clear()
    by_word = search_things(query="flat")

    assert sent == [["flat"]]
    assert by_word["by_meaning"] is True
    assert by_word["words_only"] == 1
    assert _titles(by_word) == ["forbidden flat"]

    update_thing(actor="claude_interactive", thing_id=uuid.UUID(bad["id"]), title="Lisbon flat")
    after_edit = search_things(query="flat")

    assert after_edit["by_meaning"] is True
    assert after_edit["words_only"] == 0
    assert _titles(after_edit) == ["Lisbon flat"]


def test_when_every_text_in_scope_is_refused_the_answer_is_by_words(tools, fake_embedder, monkeypatch):
    create_thing(actor="claude_interactive", title="forbidden flat")
    sent = _refuse_containing(monkeypatch, fake_embedder, "forbidden")

    first = search_things(query="flat")

    assert first["by_meaning"] is False
    assert first["words_only"] == 1
    assert _titles(first) == ["forbidden flat"]
    assert first["result"][0]["score"] == 1.0

    sent.clear()
    second = search_things(query="flat")

    assert sent == []
    assert second["by_meaning"] is False
    assert second["words_only"] == 1
    assert _titles(second) == ["forbidden flat"]


def test_a_refused_query_falls_back_to_words_without_embedding_things(tools, fake_embedder, monkeypatch):
    create_thing(actor="claude_interactive", title="Lisbon trip")
    sent = _refuse_containing(monkeypatch, fake_embedder, "blocked")

    found = search_things(query="Lisbon blocked")

    assert sent == [["Lisbon blocked"]]
    assert found["by_meaning"] is False
    assert found["words_only"] == 1
    assert _titles(found) == ["Lisbon trip"]
