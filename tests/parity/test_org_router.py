"""秘書の振り分け候補と提案の検証。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from studio.org_router import (
    Destination,
    RoutingDecision,
    RoutingProposal,
    RoutingProposalError,
    destination_catalog,
    make_decision,
    parse_proposal,
    parse_response,
    record_decision,
    routing_prompt,
)


@pytest.fixture
def destinations() -> tuple[Destination, ...]:
    return (
        Destination("solo", "ソロ", "相談", None, "直接送信", ""),
        Destination("studio", "放送", "報道", "news", "ニュース", "ニュース番組"),
    )


def _proposal(**changes: object) -> str:
    value = {
        "operation": "call",
        "organization": "studio",
        "workflow": "news",
        "topic": "ニュースの背景",
        "reason": "報道を担当しているため",
    }
    value.update(changes)
    return json.dumps(value, ensure_ascii=False)


def test_catalog_excludes_unavailable_and_self(studio_root: Path) -> None:
    workflows = studio_root / "workflows"
    workflows.mkdir()
    good = {
        "name": "相談",
        "slots": {"member": {"description": "担当", "count": "1"}},
        "phases": [{"type": "serial", "steps": [{"slot": "member"}]}],
    }
    bad = {**good, "slots": {
        "first": {"description": "担当", "count": "1"},
        "second": {"description": "担当", "count": "1"},
    }}
    (workflows / "good.json").write_text(json.dumps(good), encoding="utf-8")
    (workflows / "bad.json").write_text(json.dumps(bad), encoding="utf-8")
    (workflows / "assistant_route.json").write_text(json.dumps(good), encoding="utf-8")
    broken = studio_root / "organizations" / "broken"
    broken.mkdir()
    (broken / "config.json").write_text('{"talent_ids": ["missing"]}', encoding="utf-8")

    catalog = destination_catalog(studio_root, secretary_org="secretary")
    assert {(d.organization, d.workflow) for d in catalog.destinations} == {
        ("solo", None), ("solo", "good"),
    }
    assert any("broken" in text for text in catalog.unavailable)
    excluded = destination_catalog(studio_root, secretary_org="solo")
    assert all(d.organization != "solo" for d in excluded.destinations)


def test_catalog_reports_unavailable_assistants(studio_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("studio.org_router.is_assistant_available", lambda name, cfg: False)
    monkeypatch.setattr("studio.org_router.unavailable_reason", lambda name, cfg: "利用不可")
    catalog = destination_catalog(studio_root, secretary_org="secretary")
    assert not catalog.destinations
    assert any("solo" in reason and "利用不可" in reason for reason in catalog.unavailable)


def test_proposal_selects_an_exact_catalog_destination(destinations: tuple[Destination, ...]) -> None:
    proposal = parse_proposal(_proposal(operation="jump"), destinations)
    assert (proposal.operation, proposal.organization, proposal.workflow) == ("jump", "studio", "news")
    assert proposal.topic == "ニュースの背景"
    direct = parse_proposal(_proposal(organization="solo", workflow=None), destinations)
    assert direct.workflow is None


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "{}",
        _proposal(operation="execute"),
        _proposal(organization="unknown"),
        _proposal(workflow="unknown"),
        _proposal(topic=" "),
        _proposal(reason=""),
        _proposal(extra="unexpected"),
    ],
)
def test_invalid_proposal_is_rejected(raw: str, destinations: tuple[Destination, ...]) -> None:
    with pytest.raises(RoutingProposalError):
        parse_proposal(raw, destinations)


def test_secretary_can_reply_or_request_clarification(destinations: tuple[Destination, ...]) -> None:
    reply = parse_response('{"operation":"clarify","message":"対象を教えてください"}', destinations)
    assert reply.operation == "clarify"
    assert reply.message == "対象を教えてください"
    with pytest.raises(RoutingProposalError):
        parse_response('{"operation":"reply","message":""}', destinations)


def test_routing_prompt_lists_only_available_destinations(destinations: tuple[Destination, ...]) -> None:
    from studio.org_router import DestinationCatalog

    text = routing_prompt("相談があります", DestinationCatalog(destinations, ("利用不可",)))
    assert '"organization": "solo"' in text
    assert '"workflow": "news"' in text
    assert "利用不可" not in text
    assert "相談があります" in text
    with pytest.raises(ValueError, match="空"):
        routing_prompt(" ", DestinationCatalog(destinations, ()))


def test_approval_edits_and_cancellation_are_recorded(
    studio_root: Path, destinations: tuple[Destination, ...]
) -> None:
    from studio.logging import SessionLogger
    from studio.session_report import read_jsonl

    proposal = parse_proposal(_proposal(), destinations)
    changed = RoutingProposal("jump", "solo", None, "確認した依頼", "利用者の選択")
    assert make_decision(proposal, proposal, destinations).outcome == "approved"
    assert make_decision(proposal, changed, destinations).outcome == "changed"
    assert make_decision(proposal, None, destinations).outcome == "cancelled"
    invalid = RoutingProposal("jump", "unknown", None, "依頼", "変更")
    with pytest.raises(RoutingProposalError):
        make_decision(proposal, invalid, destinations)

    logger = SessionLogger.create(studio_root, "solo", None, {}, {}, {})
    decision = make_decision(proposal, changed, destinations)
    with pytest.raises(RuntimeError, match="セッション開始前"):
        record_decision(logger, "proposal-1", proposal, decision)
    logger.start()
    with pytest.raises(ValueError, match="一致しません"):
        record_decision(logger, "proposal-1", proposal, RoutingDecision("approved", changed))
    record_decision(logger, "proposal-1", proposal, decision)
    record = read_jsonl(logger.log_path)[-1]
    assert record == {
        "type": "secretary_decision",
        "proposal_id": "proposal-1",
        "outcome": "changed",
        "proposed": {"operation": "call", "organization": "studio", "workflow": "news"},
        "selected": {"operation": "jump", "organization": "solo", "workflow": None},
    }
