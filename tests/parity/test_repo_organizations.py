"""組織・人材・ワークフローの参照整合性（リポジトリ同梱のファイルだけを見る）。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from studio.assistants import web_search_tool_for

REPO_ROOT = Path(__file__).resolve().parents[2]
ORG_CONFIGS = sorted((REPO_ROOT / "organizations").glob("*/config.json"))
TALENT_FILES = sorted((REPO_ROOT / "talents").glob("*.json"))


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _org_id(path: Path) -> str:
    return path.parent.name


@pytest.mark.parametrize("path", TALENT_FILES, ids=lambda p: p.stem)
def test_talent_validates(path: Path) -> None:
    schema = _load(REPO_ROOT / "schemas" / "talent.schema.json")
    Draft202012Validator(schema).validate(_load(path))


@pytest.mark.parametrize("path", ORG_CONFIGS, ids=_org_id)
def test_org_validates(path: Path) -> None:
    schema = _load(REPO_ROOT / "schemas" / "organization.schema.json")
    Draft202012Validator(schema).validate(_load(path))


@pytest.mark.parametrize("path", ORG_CONFIGS, ids=_org_id)
def test_org_references_resolve(path: Path) -> None:
    config = _load(path)
    talent_ids = config["talent_ids"]
    missing = [i for i in talent_ids if not (REPO_ROOT / "talents" / f"{i}.json").is_file()]
    assert not missing, f"talents/ にない人材: {missing}"

    for workflow, slots in config.get("workflow_bindings", {}).items():
        assert (REPO_ROOT / "workflows" / f"{workflow}.json").is_file(), f"workflows/ にない: {workflow}"
        for slot, ids in slots.items():
            outside = [i for i in ids if i not in talent_ids]
            assert not outside, f"{workflow}.{slot} が talent_ids にない人材を指す: {outside}"

    default = config.get("default_workflow")
    if default:
        assert (REPO_ROOT / "workflows" / f"{default}.json").is_file(), f"default_workflow が workflows/ にない: {default}"


@pytest.mark.parametrize("path", ORG_CONFIGS, ids=_org_id)
def test_model_mapping_example_covers_members(path: Path) -> None:
    example = path.parent / "model_mapping.example.json"
    if not example.is_file():
        pytest.skip("model_mapping.example.json なし")
    assert set(_load(example)) == set(_load(path)["talent_ids"])


@pytest.mark.parametrize("org", ["solo", "broadcast_studio"])
def test_real_model_mapping_example_matches_catalog(org: str) -> None:
    example = _load(REPO_ROOT / "organizations" / org / "model_mapping.example.json")
    schema = _load(REPO_ROOT / "schemas" / "model_mapping.schema.json")
    catalog = _load(REPO_ROOT / "ai_assistants_config.json")
    Draft202012Validator(schema).validate(example)
    for entry in example.values():
        assistant = catalog[entry["assistant"]]
        assert entry["model"] in assistant["models"]
        assert isinstance(entry["web_search"], bool)
        if entry["web_search"]:
            assert web_search_tool_for(entry["assistant"], assistant) is not None


def test_news_follow_up_uses_digest_for_initial_broadcast() -> None:
    digest = _load(REPO_ROOT / "workflows/broadcast_news_digest.json")
    follow_up = _load(REPO_ROOT / "workflows/broadcast_news_follow_up.json")
    Draft202012Validator(_load(REPO_ROOT / "schemas/workflow.schema.json")).validate(follow_up)
    assert follow_up["slots"] == digest["slots"]
    assert follow_up["phases"] == digest["phases"]
    assert _load(REPO_ROOT / "organizations/broadcast_studio/config.json")["workflow_bindings"]["broadcast_news_follow_up"] == (
        _load(REPO_ROOT / "organizations/broadcast_studio/config.json")["workflow_bindings"]["broadcast_news_digest"]
    )


def test_news_follow_up_runs_broadcast_once(studio_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import shutil

    from studio.assistants import MockAssistant, invoke_mock_step
    from studio.engine import SessionEngine
    from studio.loader import load_session_context

    org = studio_root / "organizations/broadcast_studio"
    org.mkdir()
    shutil.copy2(REPO_ROOT / "organizations/broadcast_studio/config.json", org / "config.json")
    config = _load(org / "config.json")
    (org / "model_mapping.json").write_text(
        json.dumps({tid: {"assistant": "mock"} for tid in config["talent_ids"]}),
        encoding="utf-8",
    )
    (studio_root / "workflows").mkdir()
    shutil.copy2(REPO_ROOT / "workflows/broadcast_news_follow_up.json", studio_root / "workflows")
    calls = []

    def capture(*args, **kwargs):
        calls.append(kwargs["user_message"])
        return invoke_mock_step(*args, **kwargs)

    monkeypatch.setattr("studio.engine.invoke_mock_step", capture)
    MockAssistant.reset()
    engine = SessionEngine(load_session_context("broadcast_studio", studio_root, workflow_id="broadcast_news_follow_up"))
    first = list(engine.run_turn("ニュース", stream=False))
    second = list(engine.run_turn("3件目を詳しく", stream=False))
    assert len([e for e in first if e.type == "step_done"]) == 10
    assert [e.payload["talent_id"] for e in second if e.type == "step_done"] == ["gou"]
    assert "MOCK:souta:step8" in calls[-1]
