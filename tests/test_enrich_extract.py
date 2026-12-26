"""Tier 3 — enrich._extract / _backfill_stances driven by a fake provider.

The LLM is isolated behind the provider's `.call(prompt) -> str` interface, so a
stub returning canned JSON exercises the full read → parse → reshape → write path
against a tmp_path data tree.
"""

from __future__ import annotations

import json

import pytest
import yaml

from pipeline import enrich
from tests.conftest import FakeProvider


def test_prompt_surface_in_sync():
    # If a prompt string changes, its hash changes and this fails — the reminder
    # to bump PROMPT_VERSION + PROMPT_SURFACE_SHA together so ratings are never
    # stamped with a stale version (see enrich.PROMPT_VERSION lineage block).
    assert enrich.prompt_surface_sha() == enrich.PROMPT_SURFACE_SHA, (
        "Prompt surface changed: bump PROMPT_VERSION and set PROMPT_SURFACE_SHA to "
        f"{enrich.prompt_surface_sha()!r}, and add the new hash to "
        "migrate_provenance.PROMPT_LINEAGE."
    )


@pytest.fixture
def data_tree(tmp_path, monkeypatch):
    """Point enrich at a tmp events/enriched tree and return the two roots."""
    events = tmp_path / "events"
    enriched = tmp_path / "enriched"
    events.mkdir()
    enriched.mkdir()
    monkeypatch.setattr(enrich, "EVENTS_DIR", events)
    monkeypatch.setattr(enrich, "ENRICHED_DIR", enriched)
    return events, enriched


def _write_raw(events_dir, rel="german_mfa/2026-06/2026-06-01-aaaaaaaa.yaml", **overrides):
    path = events_dir / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "source_name": "german_mfa",
        "title": "Statement on Ukraine",
        "text": "Germany reaffirmed long-term support for Ukraine and announced further aid.",
        "source_url": "https://example.test/1",
        "source_lang": "en",
        "source_published_at": "2026-06-01T00:00:00Z",
        "date": "2026-06-01",
    }
    data.update(overrides)
    path.write_text(yaml.dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path


def test_extract_writes_enriched_sidecar(data_tree):
    events_dir, enriched_dir = data_tree
    raw = _write_raw(events_dir)
    response = json.dumps(
        {
            "event_type": "statement",
            "participants": ["Foreign Minister"],
            "topics": ["ukraine"],
            "location": "Berlin",
            "position": "Germany reaffirms support for Ukraine.",
            "positions_by_topic": {"ukraine": {"position": "Germany backs long-term aid to Ukraine."}},
        }
    )
    # Second call: stances, rated against the Weimar Triangle's own goals once
    # relevance is known.
    stance_response = json.dumps({"ukraine": {"stance": 2, "evidence": "announced further aid"}})
    provider = FakeProvider([response, stance_response])

    assert enrich._extract(provider, raw) is True

    enriched_path = enriched_dir / raw.relative_to(events_dir)
    assert enriched_path.exists()
    written = yaml.safe_load(enriched_path.read_text(encoding="utf-8"))
    extracted = written["extracted"]
    assert extracted["positions"]["ukraine"] == "Germany backs long-term aid to Ukraine."
    assert extracted["stances"]["weimar"]["ukraine"]["score"] == 2
    assert extracted["stances"]["weimar"]["ukraine"]["evidence"] == "announced further aid"
    # positions_by_topic is reshaped away.
    assert "positions_by_topic" not in extracted
    # Classification is LLM-derived: issue_areas come from topics, and the MFA
    # source country is folded into actors even though the response omitted it.
    assert written["issue_areas"] == ["ukraine"]
    assert written["actors"] == ["DE"]
    assert written["weimar_relevant"] is True
    # Enrichment provenance is stamped: which model, prompt revision, and env.
    # (environment is asserted via the detector so this passes both locally and
    # in GitHub Actions, where GITHUB_ACTIONS flips it to "github_actions".)
    assert written["enriched_by"] == {
        "model_id": "fake-model:test",
        "prompt_version": enrich.PROMPT_VERSION,
        "environment": enrich._environment(),
    }


def test_extract_fails_when_topic_has_no_dict_entry(data_tree):
    events_dir, enriched_dir = data_tree
    raw = _write_raw(events_dir)
    # positions_by_topic maps topic -> plain string instead of the required
    # {position, stance, evidence} dict shape (e.g. an older prompt response).
    response = json.dumps(
        {
            "topics": ["ukraine"],
            "position": "Overall Germany position.",
            "positions_by_topic": {"ukraine": "A plain string position."},
        }
    )
    assert enrich._extract(FakeProvider([response]), raw) is False
    enriched_path = enriched_dir / raw.relative_to(events_dir)
    assert not enriched_path.exists()


def test_extract_fails_when_position_text_empty(data_tree):
    events_dir, enriched_dir = data_tree
    raw = _write_raw(events_dir)
    # Topic listed but its position text is empty — no silent fallback to the
    # overall position sentence; the item is treated as a failed extraction.
    response = json.dumps(
        {
            "topics": ["ukraine"],
            "position": "Overall Germany position sentence.",
            "positions_by_topic": {"ukraine": {"position": "", "stance": 1, "evidence": "support"}},
        }
    )
    assert enrich._extract(FakeProvider([response]), raw) is False
    enriched_path = enriched_dir / raw.relative_to(events_dir)
    assert not enriched_path.exists()


def test_extract_retries_then_gives_up_on_bad_json(data_tree):
    events_dir, _ = data_tree
    raw = _write_raw(events_dir)
    provider = FakeProvider(["not json", "still not json"])
    assert enrich._extract(provider, raw) is False
    # Two attempts consumed (retry loop range(2)).
    assert len(provider.prompts) == 2


def test_extract_retries_on_malformed_actors_then_succeeds(data_tree):
    """gemma4 has been observed to nest actors (e.g. [["FR"]]) instead of
    returning a flat list — that shape should trigger a retry, not a silent
    mis-parse that drops the actor."""
    events_dir, enriched_dir = data_tree
    raw = _write_raw(events_dir, source_name="france_diplomatie")
    bad_response = json.dumps(
        {
            "topics": ["ukraine"],
            "actors": [["FR"]],
            "position": "France reaffirms support for Ukraine.",
            "positions_by_topic": {
                "ukraine": {"position": "France backs Ukraine.", "stance": 1, "evidence": "reaffirmed support"}
            },
        }
    )
    good_response = json.dumps(
        {
            "topics": ["ukraine"],
            "actors": ["FR"],
            "position": "France reaffirms support for Ukraine.",
            "positions_by_topic": {"ukraine": {"position": "France backs Ukraine."}},
        }
    )
    stance_response = json.dumps({"ukraine": {"stance": 1, "evidence": "reaffirmed support"}})
    provider = FakeProvider([bad_response, good_response, stance_response])

    assert enrich._extract(provider, raw) is True
    # Two extraction attempts (the first response was malformed), then one
    # stance call for the single relevant grouping.
    assert len(provider.prompts) == 3

    enriched_path = enriched_dir / raw.relative_to(events_dir)
    written = yaml.safe_load(enriched_path.read_text(encoding="utf-8"))
    assert written["actors"] == ["FR"]
    assert "actors" not in written["extracted"]


def test_extract_gives_up_when_actors_stay_malformed(data_tree):
    events_dir, enriched_dir = data_tree
    raw = _write_raw(events_dir)
    response = json.dumps({"topics": [], "actors": ["FR", []], "position": "Statement."})
    assert enrich._extract(FakeProvider([response, response]), raw) is False
    enriched_path = enriched_dir / raw.relative_to(events_dir)
    assert not enriched_path.exists()


def test_backfill_stances_adds_ratings(data_tree):
    events_dir, enriched_dir = data_tree
    raw = _write_raw(events_dir)
    # An already-enriched YAML file that has positions but no stances yet.
    enriched_path = enriched_dir / raw.relative_to(events_dir)
    enriched_path.parent.mkdir(parents=True, exist_ok=True)
    enriched_path.write_text(
        yaml.dump(
            {
                "actors": ["DE"],
                "issue_areas": ["ukraine"],
                "weimar_relevant": True,
                "extracted": {"topics": ["ukraine"], "position": "x", "positions": {"ukraine": "x"}, "stances": {}},
            },
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    response = json.dumps({"ukraine": {"stance": 1, "evidence": "announced further aid"}})

    assert enrich._backfill_stances(FakeProvider([response]), enriched_path) == "ok"
    updated = yaml.safe_load(enriched_path.read_text(encoding="utf-8"))
    assert updated["extracted"]["stances"]["weimar"]["ukraine"]["score"] == 1


def test_backfill_stances_reports_nothing_to_rate_as_empty_not_error(data_tree):
    """An event the model finds no quotable stance in is the documented outcome
    of prompt version "8" — it must not be counted as a failure, or the daily
    healthcheck alerts forever on events that will never rate."""
    events_dir, enriched_dir = data_tree
    raw = _write_raw(events_dir)
    enriched_path = enriched_dir / raw.relative_to(events_dir)
    enriched_path.parent.mkdir(parents=True, exist_ok=True)
    enriched_path.write_text(
        yaml.dump(
            {
                "actors": ["DE"],
                "issue_areas": ["ukraine"],
                "weimar_relevant": True,
                "extracted": {"topics": ["ukraine"], "position": "x", "positions": {"ukraine": "x"}, "stances": {}},
            },
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    # Prompt "8" asks for omission when there is nothing quotable to rate.
    response = json.dumps({})

    assert enrich._backfill_stances(FakeProvider([response]), enriched_path) == "empty"


def test_backfill_stances_reports_missing_raw_event_as_error(data_tree):
    _events_dir, enriched_dir = data_tree
    enriched_path = enriched_dir / "german_mfa" / "2026-01" / "2026-01-05-deadbeef.yaml"
    enriched_path.parent.mkdir(parents=True, exist_ok=True)
    enriched_path.write_text(
        yaml.dump(
            {
                "actors": ["DE"],
                "issue_areas": ["ukraine"],
                "weimar_relevant": True,
                "extracted": {"topics": ["ukraine"], "position": "x", "positions": {"ukraine": "x"}, "stances": {}},
            },
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    assert enrich._backfill_stances(FakeProvider([]), enriched_path) == "error"


def _write_sidecar(enriched_dir, events_dir, raw, topics, stances=None, **extra):
    path = enriched_dir / raw.relative_to(events_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    sidecar = {
        "actors": ["DE"],
        "issue_areas": topics,
        "weimar_relevant": True,
        "extracted": {
            "topics": topics,
            "position": "x",
            "positions": {t: "x" for t in topics},
            "stances": stances or {},
        },
        **extra,
    }
    path.write_text(yaml.dump(sidecar, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path


def test_declined_topic_is_not_asked_again_until_the_prompt_changes(data_tree, monkeypatch):
    """The daily backfill re-asked every declined event forever, which cost ten
    times what labelling the day's new events did."""
    events_dir, enriched_dir = data_tree
    raw = _write_raw(events_dir)
    path = _write_sidecar(enriched_dir, events_dir, raw, ["ukraine"])
    assert enrich._find_stance_pending() == [path]

    assert enrich._backfill_stances(FakeProvider(["{}"]), path) == "empty"
    assert enrich._find_stance_pending() == []
    # Unrated, not neutral: the refusal is never stored as a rating.
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["extracted"]["stances"] == {}
    # Still reachable by the targeted --reextract --stance-pending repair.
    assert enrich._find_stance_pending_raw() == [raw]

    monkeypatch.setattr(enrich, "PROMPT_VERSION", "next")
    assert enrich._find_stance_pending() == [path]


def test_extract_records_declined_topics_so_backfill_skips_them(data_tree):
    events_dir, _ = data_tree
    raw = _write_raw(events_dir)
    extraction = json.dumps(
        {
            "event_type": "statement",
            "actors": ["DE"],
            "topics": ["ukraine"],
            "position": "x",
            "positions_by_topic": {"ukraine": {"position": "x"}},
        }
    )
    assert enrich._extract(FakeProvider([extraction, "{}"]), raw) is True
    assert enrich._find_stance_pending() == []


def test_unusable_stance_output_stays_pending(data_tree):
    events_dir, enriched_dir = data_tree
    raw = _write_raw(events_dir)
    path = _write_sidecar(enriched_dir, events_dir, raw, ["ukraine"])
    assert enrich._backfill_stances(FakeProvider(["not json", "not json"]), path) == "error"
    assert enrich._find_stance_pending() == [path]


def test_backfill_asks_only_about_unrated_topics(data_tree):
    """A published rating must not be re-rolled because a sibling topic is unrated."""
    events_dir, enriched_dir = data_tree
    raw = _write_raw(events_dir)
    rated = {"weimar": {"ukraine": {"score": 2, "evidence": "original"}}}
    by = {"model_id": "old-model", "prompt_version": "4", "environment": "local"}
    path = _write_sidecar(enriched_dir, events_dir, raw, ["ukraine", "defence"], rated, enriched_by=by)
    # The model volunteers a different ukraine score; it was not asked for one.
    response = json.dumps({"ukraine": {"stance": -1, "evidence": "changed"}})
    assert enrich._backfill_stances(FakeProvider([response]), path) == "empty"
    updated = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert updated["extracted"]["stances"] == rated
    assert updated["enriched_by"] == by
    assert updated["stances_declined"]["topics"] == {"weimar": ["defence"]}
