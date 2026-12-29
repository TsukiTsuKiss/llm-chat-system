"""Phase 2 workflow and parallel execution parity tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from studio.assistants import MockAssistant, invoke_mock_step
from studio.engine import SessionEngine, collect_events
from studio.loader import load_session_context
from studio.prompts import format_prior_responses
from studio.validation import StudioValidationError


@pytest.fixture
def trio_root(studio_root: Path) -> Path:
    for name in ("workflows", "organizations/trio", "talents"):
        src = Path(__file__).resolve().parents[2] / name
        dest = studio_root / name
        if src.is_dir():
            dest.parent.mkdir(parents=True, exist_ok=True)
            if not dest.exists():
                import shutil

                shutil.copytree(src, dest)
            else:
                for p in src.glob("*.json"):
                    import shutil

                    shutil.copy2(p, dest / p.name)

    mapping = {
        "alpha": {"assistant": "mock"},
        "beta": {"assistant": "mock"},
        "gamma": {"assistant": "mock"},
    }
    (studio_root / "organizations" / "trio" / "model_mapping.json").write_text(
        json.dumps(mapping, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return studio_root


def test_discussion_serial_three_steps(trio_root: Path) -> None:
    MockAssistant.reset()
    ctx = load_session_context("trio", trio_root, workflow_id="discussion")
    engine = SessionEngine(ctx)
    events = collect_events(engine, "議題テスト", stream=False)

    step_dones = [e for e in events if e.type == "step_done"]
    assert len(step_dones) == 3
    assert step_dones[0].payload["text"] == "MOCK:alpha:step1"
    assert step_dones[1].payload["text"] == "MOCK:beta:step2"
    assert step_dones[2].payload["text"] == "MOCK:gamma:step3"

    types = [e.type for e in events]
    assert types.count("phase_start") == 1


def test_step_start_display_name_shows_slot_only_in_workflow(trio_root: Path) -> None:
    MockAssistant.reset()
    ctx = load_session_context("trio", trio_root, workflow_id="discussion")
    events = collect_events(SessionEngine(ctx), "議題", stream=False)
    slot = next(iter(ctx.slot_bindings))
    for e in (e for e in events if e.type == "step_start"):
        name = ctx.talents[e.payload["talent_id"]]["name"]
        assert e.payload["display_name"] == f"{name}（{slot}）"

    MockAssistant.reset()
    direct = collect_events(SessionEngine(load_session_context("trio", trio_root)), "議題", stream=False)
    for e in (e for e in direct if e.type == "step_start"):
        assert e.payload["display_name"] == ctx.talents[e.payload["talent_id"]]["name"]


def test_direct_send_each_talent_speaks_once(trio_root: Path) -> None:
    MockAssistant.reset()
    ctx = load_session_context("trio", trio_root)
    events = collect_events(SessionEngine(ctx), "直接送信", stream=False)

    speakers = [e.payload["talent_id"] for e in events if e.type == "step_done"]
    assert speakers == ["alpha", "beta", "gamma"]


def test_roster_lists_cast_in_workflow_but_not_in_direct_send(trio_root: Path) -> None:
    class _State:
        user_context_enabled = False
        user_context_text = None
        user_context_rag_enabled = False
        user_context_rag_text = None

    ctx = load_session_context("trio", trio_root, workflow_id="discussion")
    engine = SessionEngine(ctx)
    prompt = engine._build_system_prompt(ctx.talents["alpha"], "alpha", _State())
    assert "【出演者】" in prompt
    for tid in ("alpha", "beta", "gamma"):
        assert ctx.talents[tid]["name"] in prompt.split("【出演者】")[1]

    direct = SessionEngine(load_session_context("trio", trio_root))
    assert "【出演者】" not in direct._build_system_prompt(ctx.talents["alpha"], "alpha", _State())


def test_role_directives_by_slot_and_talent_apply_once() -> None:
    from studio.prompts import build_system_prompt

    talent = {"name": "x", "system_prompt": "s"}
    org = {"role_directives": {"director": ["SLOT-D"], "midori": ["TALENT-M"], "implementer": ["IMPL"]}}

    p = build_system_prompt(talent, org, "o", "midori", slots=["director"])
    assert "- SLOT-D" in p and "- TALENT-M" in p

    same_key = build_system_prompt(talent, org, "o", "implementer", slots=["implementer"])
    assert same_key.count("- IMPL") == 1

    swapped = build_system_prompt(talent, org, "o", "other", slots=["director"])
    assert "- SLOT-D" in swapped and "TALENT-M" not in swapped

    assert "【個別指示】" not in build_system_prompt(talent, org, "o", "other", slots=[])


def test_validate_role_directives_accepts_slot_names() -> None:
    from studio.loader import validate_role_directives
    from studio.validation import ValidationReport

    org = {
        "talent_ids": ["a"],
        "workflow_bindings": {"wf": {"director": ["a"]}},
        "role_directives": {"director": ["x"], "a": ["y"], "ghost": ["z"]},
    }
    report = ValidationReport()
    validate_role_directives("o", org, report)
    assert [e.code for e in report.errors] == ["E206"]
    assert "ghost" in report.errors[0].message


def test_format_prior_responses_uses_speaker_labels() -> None:
    block = format_prior_responses([("ひなた", "意見A"), ("かえで", "意見B")])
    assert "ひなた:" in block
    assert "かえで:" in block
    assert "hinata:" not in block


def test_serial_prior_uses_display_name_not_talent_id(
    trio_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[str] = []
    from studio.assistants import invoke_mock_step as orig_mock

    def capture_mock(*args, **kwargs):
        captured.append(kwargs.get("user_message", ""))
        return orig_mock(*args, **kwargs)

    monkeypatch.setattr("studio.engine.invoke_mock_step", capture_mock)
    MockAssistant.reset()
    ctx = load_session_context("trio", trio_root, workflow_id="discussion")
    collect_events(SessionEngine(ctx), "議題", stream=False)

    assert len(captured) >= 2
    prior_section = captured[1].split("--- 前の発言 ---", 1)[1]
    assert prior_section.lstrip().startswith("Alpha:")


def test_discussion_sourced_participants_then_checker(trio_root: Path) -> None:
    MockAssistant.reset()
    ctx = load_session_context("trio", trio_root, workflow_id="discussion_sourced")
    events = collect_events(SessionEngine(ctx), "出典テスト", stream=False)

    step_dones = [e for e in events if e.type == "step_done"]
    assert len(step_dones) == 9
    assert [s.payload["talent_id"] for s in step_dones[:3]] == ["alpha", "gamma", "beta"]

    loop_checks = [e for e in events if e.type == "loop_check"]
    assert len(loop_checks) == 3
    assert all(e.payload["result"] == "continue" for e in loop_checks)

    checker_start = [
        e for e in events if e.type == "step_start" and e.payload.get("talent_id") == "beta"
    ][0]
    assert "ソース" in checker_start.payload.get("action", "")


def test_quiz_serial_parallel_serial(trio_root: Path) -> None:
    MockAssistant.reset()
    ctx = load_session_context("trio", trio_root, workflow_id="quiz")
    events = collect_events(engine := SessionEngine(ctx), "クイズ", stream=False)

    phase_types = [e.payload.get("phase_type") for e in events if e.type == "phase_start"]
    assert phase_types == ["serial", "parallel", "serial"]

    step_dones = [e for e in events if e.type == "step_done"]
    assert len(step_dones) == 4
    assert step_dones[0].payload["talent_id"] == "alpha"
    parallel_ids = {step_dones[1].payload["talent_id"], step_dones[2].payload["talent_id"]}
    assert parallel_ids == {"beta", "gamma"}
    assert step_dones[3].payload["talent_id"] == "alpha"

    parallel_steps = [e for e in events if e.type == "step_done" and e.payload["talent_id"] in parallel_ids]
    for step in parallel_steps:
        assert step.payload["stream"] is False


def test_quiz_parallel_receives_turn_prior(
    trio_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[tuple[str, str]] = []

    def recording_invoke(talent_id: str, step_number: int, **kwargs: object) -> object:
        captured.append((talent_id, str(kwargs.get("user_message", ""))))
        return invoke_mock_step(talent_id, step_number, **kwargs)

    monkeypatch.setattr("studio.engine.invoke_mock_step", recording_invoke)

    MockAssistant.reset()
    ctx = load_session_context("trio", trio_root, workflow_id="quiz")
    collect_events(SessionEngine(ctx), "クイズ", stream=False)

    parallel_msgs = [msg for tid, msg in captured if tid in {"beta", "gamma"}]
    assert len(parallel_msgs) == 2
    for msg in parallel_msgs:
        assert "Alpha: MOCK:alpha:step1" in msg
        assert "問題に回答する" in msg


def test_parallel_failure_keeps_other_responses(
    trio_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def flaky_invoke(talent_id: str, step_number: int, **kwargs: object) -> object:
        if talent_id == "beta":
            raise RuntimeError("Error response 429: Rate limit exceeded")
        return invoke_mock_step(talent_id, step_number, **kwargs)

    monkeypatch.setattr("studio.engine.invoke_mock_step", flaky_invoke)

    MockAssistant.reset()
    ctx = load_session_context("trio", trio_root, workflow_id="quiz")
    events = collect_events(engine := SessionEngine(ctx), "クイズ", stream=False)

    errors = [e for e in events if e.type == "step_error"]
    assert [(e.payload["talent_id"], e.payload["error"].split(":")[0]) for e in errors] == [("beta", "RuntimeError")]
    done_ids = [e.payload["talent_id"] for e in events if e.type == "step_done"]
    assert "gamma" in done_ids and "beta" not in done_ids
    assert done_ids[-1] == "alpha"

    lines = [json.loads(line) for line in engine.state.logger.log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(row["type"] == "step_error" and row["talent_id"] == "beta" for row in lines)


def _follow_up_engine(root: Path) -> SessionEngine:
    ctx = load_session_context("trio", root, workflow_id="discussion")
    ctx.workflow["phases"] = [
        {"type": "serial", "steps": [
            {"slot": "reporter", "action": "取材"},
            {"slot": "commentator", "action": "放送"},
        ]}
    ]
    ctx.workflow["follow_up_phases"] = [
        {"type": "serial", "steps": [{"slot": "commentator", "action": "質問に答える"}]}
    ]
    ctx.slot_bindings = {"reporter": ["alpha"], "commentator": ["beta"]}
    ctx.model_mapping["beta"]["web_search"] = True
    return SessionEngine(ctx)


def test_follow_up_context_history_and_branch(trio_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from studio.session_resume import load_resumed_session
    from studio.web_ui import WebSession

    calls = []

    def capture(*args, **kwargs):
        calls.append(kwargs)
        return invoke_mock_step(*args, **kwargs)

    monkeypatch.setattr("studio.engine.invoke_mock_step", capture)
    MockAssistant.reset()
    engine = _follow_up_engine(trio_root)
    first = list(engine.run_turn("ニュース", stream=False))
    second = list(engine.run_turn("3件目は？", stream=False))
    third = list(engine.run_turn("その理由は？", stream=False, web_search=True))
    assert [len([e for e in events if e.type == "step_done"]) for events in (first, second, third)] == [2, 1, 1]
    for call in calls[2:]:
        assert "MOCK:alpha:step1" in call["user_message"]
        assert "MOCK:beta:step2" in call["user_message"]
        assert "MOCK:alpha:step1" not in call["history_user_message"]
    assert "ウェブ検索を利用できません" in calls[2]["user_message"]
    assert "ウェブ検索を利用できません" not in calls[3]["user_message"]

    history_before = list(engine.state.histories.for_talent("beta").get_messages())
    engine.finish()
    resumed = load_resumed_session(trio_root, engine.state.logger.session_id)
    assert resumed.follow_up_ready
    assert resumed.follow_up_context == engine.state.follow_up_context
    assert resumed.histories.for_talent("beta").get_messages() == history_before

    web = WebSession(root=trio_root)
    web.resume_branch(resumed, engine.ctx, stream=False, temperature=0.7)
    branch = list(web.engine.run_turn("別の質問", stream=False))
    assert [e.payload["talent_id"] for e in branch if e.type == "step_done"] == ["beta"]
    assert "MOCK:alpha:step1" in calls[-1]["user_message"]
    web.engine.finish()
    resumed_again = load_resumed_session(trio_root, web.engine.state.logger.session_id)
    assert resumed_again.follow_up_context == resumed.follow_up_context
    assert resumed_again.histories.for_talent("beta").get_messages() == web.engine.state.histories.for_talent("beta").get_messages()


def test_follow_up_waits_for_successful_initial_turn(trio_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    failed = False

    def flaky(talent_id, step_number, **kwargs):
        nonlocal failed
        if talent_id == "beta" and not failed:
            failed = True
            raise RuntimeError("initial failure")
        return invoke_mock_step(talent_id, step_number, **kwargs)

    monkeypatch.setattr("studio.engine.invoke_mock_step", flaky)
    engine = _follow_up_engine(trio_root)
    first = list(engine.run_turn("ニュース", stream=False))
    assert any(e.type == "step_error" for e in first)
    assert any(e.type == "notice" and "やり直します" in e.payload["text"] for e in first)
    assert not engine.state.follow_up_ready
    second = list(engine.run_turn("再試行", stream=False))
    assert [e.payload["talent_id"] for e in second if e.type == "step_done"] == ["alpha", "beta"]
    assert engine.state.follow_up_ready
    third = list(engine.run_turn("質問", stream=False))
    assert [e.payload["talent_id"] for e in third if e.type == "step_done"] == ["beta"]


def test_interrupted_initial_turn_is_not_resumed_as_follow_up(trio_root: Path) -> None:
    from studio.session_resume import load_resumed_session
    from studio.web_ui import WebSession

    engine = _follow_up_engine(trio_root)
    turn = engine.run_turn("ニュース", stream=False)
    for event in turn:
        if event.type == "step_done":
            break
    turn.close()
    engine.finish()
    resumed = load_resumed_session(trio_root, engine.state.logger.session_id)
    assert not resumed.follow_up_ready
    web = WebSession(root=trio_root)
    web.resume_branch(resumed, engine.ctx, stream=False, temperature=0.7)
    events = list(web.engine.run_turn("最初から", stream=False))
    assert [e.payload["talent_id"] for e in events if e.type == "step_done"] == ["alpha", "beta"]
    assert web.engine.state.follow_up_ready


def test_workflow_without_follow_up_still_repeats(trio_root: Path) -> None:
    ctx = load_session_context("trio", trio_root, workflow_id="discussion")
    engine = SessionEngine(ctx)
    first = list(engine.run_turn("first", stream=False))
    second = list(engine.run_turn("second", stream=False))
    assert [len([e for e in turn if e.type == "step_done"]) for turn in (first, second)] == [3, 3]


def test_follow_up_quota_uses_actual_phases(trio_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from studio.quota import QuotaCheck, expected_hits

    estimates = []

    def checks(root, assistants, workflow, bindings, mapping):
        estimates.append(expected_hits(workflow, bindings, mapping, "mock"))
        blocked = len(estimates) in (1, 3)
        return [QuotaCheck("mock", 0, 10, 0, estimates[-1], 10, blocked, "blocked" if blocked else "")]

    monkeypatch.setattr("studio.engine.checks_for_session", checks)
    engine = _follow_up_engine(trio_root)
    assert not any(e.type == "step_done" for e in engine.run_turn("blocked", stream=False))
    assert not engine.state.follow_up_ready
    list(engine.run_turn("ニュース", stream=False))
    context = list(engine.state.follow_up_context)
    assert not any(e.type == "step_done" for e in engine.run_turn("blocked question", stream=False))
    assert engine.state.follow_up_ready and engine.state.follow_up_context == context
    list(engine.run_turn("質問", stream=False))
    assert estimates == [2, 2, 1, 1]


def test_follow_up_respects_search_toggle_and_mapping(trio_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def fake_llm(**kwargs):
        calls.append((kwargs["web_search"], kwargs["user_message"]))
        return invoke_mock_step(
            "beta", len(calls), stream=kwargs["stream"], history=kwargs["history"],
            user_message=kwargs["user_message"], history_user_message=kwargs["history_user_message"],
            on_chunk=kwargs["on_chunk"],
        )

    monkeypatch.setattr("studio.engine.invoke_llm_step", fake_llm)
    engine = _follow_up_engine(trio_root)
    engine.ctx.model_mapping["beta"]["assistant"] = "Example"
    engine.ctx.assistants["Example"] = {}
    list(engine.run_turn("ニュース", stream=False))
    list(engine.run_turn("検索オフ", stream=False))
    list(engine.run_turn("検索オン", stream=False, web_search=True))
    engine.ctx.model_mapping["beta"]["web_search"] = False
    list(engine.run_turn("担当者の検索オフ", stream=False, web_search=True))
    assert [enabled for enabled, _ in calls] == [False, False, True, False]
    assert "ウェブ検索を利用できません" in calls[1][1]
    assert "ウェブ検索を利用できません" not in calls[2][1]
    assert "ウェブ検索を利用できません" in calls[3][1]


def test_follow_up_structure_is_validated(trio_root: Path) -> None:
    from studio.loader import load_workflow
    from studio.validation import ValidationReport

    workflow = {
        "name": "follow-up",
        "slots": {"worker": {"description": "worker", "count": "1"}},
        "phases": [{"type": "serial", "steps": [{"slot": "worker"}]}],
        "follow_up_phases": [{"type": "loop", "phases": [
            {"type": "serial", "steps": [{"slot": "missing"}]}
        ]}],
    }
    (trio_root / "workflows" / "invalid_follow_up.json").write_text(json.dumps(workflow), encoding="utf-8")
    report = ValidationReport()
    load_workflow("invalid_follow_up", trio_root, report)
    assert {error.code for error in report.errors} >= {"E301", "E303"}
    workflow["follow_up_phases"] = 42
    (trio_root / "workflows" / "invalid_follow_up.json").write_text(json.dumps(workflow), encoding="utf-8")
    report = ValidationReport()
    load_workflow("invalid_follow_up", trio_root, report)
    assert not report.ok


def test_quiz_binding_missing_reports_e301(trio_root: Path) -> None:
    config_path = trio_root / "organizations" / "trio" / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["workflow_bindings"] = {}
    config_path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(StudioValidationError) as exc:
        load_session_context("trio", trio_root, workflow_id="quiz")
    assert any(e.code == "E301" for e in exc.value.errors)


def test_org_mission_in_prompt(trio_root: Path) -> None:
    from studio.prompts import build_system_prompt

    ctx = load_session_context("trio", trio_root, workflow_id="discussion")
    prompt = build_system_prompt(ctx.talents["alpha"], ctx.org, ctx.org_id, "alpha")
    assert "【ミッション】" in prompt
    assert "多様な視点" in prompt
