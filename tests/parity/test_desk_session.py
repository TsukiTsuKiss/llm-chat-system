"""秘書デスクの確認付き Call / Jump。"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from studio.assistants import InvokeResult, invoke_mock_step
from studio.desk_session import DeskSessionEngine
from studio.loader import load_session_context
from studio.session_report import load_session_markdown, read_jsonl

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def desk_root(studio_root: Path) -> Path:
    org = studio_root / "organizations" / "assistant_desk"
    org.mkdir()
    shutil.copy2(REPO_ROOT / "organizations/assistant_desk/config.json", org / "config.json")
    (org / "model_mapping.json").write_text('{"tsumugi":{"assistant":"mock"}}', encoding="utf-8")
    (studio_root / "workflows").mkdir()
    shutil.copy2(REPO_ROOT / "workflows/assistant_route.json", studio_root / "workflows")
    return studio_root


@pytest.fixture
def route_mock(monkeypatch: pytest.MonkeyPatch):
    proposed = {
        "operation": "call", "organization": "solo", "workflow": None,
        "topic": "承認された依頼", "reason": "相談を担当",
    }

    def invoke(talent_id, step_number, **kwargs):
        if talent_id != "tsumugi":
            return invoke_mock_step(talent_id, step_number, **kwargs)
        message = kwargs["user_message"]
        text = json.dumps(proposed, ensure_ascii=False) if "候補（データ）" in message else "結果を整理しました"
        history = kwargs["history"]
        history.add_message(HumanMessage(content=kwargs["history_user_message"]))
        history.add_message(AIMessage(content=text))
        return InvokeResult(text, 0.0, 0, 0, "none", 0.0, False)

    monkeypatch.setattr("studio.engine.invoke_mock_step", invoke)
    return proposed


def _engine(root: Path) -> DeskSessionEngine:
    return DeskSessionEngine(load_session_context("assistant_desk", root, workflow_id="assistant_route"))


def _until_confirmation(generator):
    events = []
    while True:
        event = next(generator)
        events.append(event)
        if event.type == "await_text" and event.payload.get("desk_confirmation"):
            return events, event


def test_call_exit_does_not_restore_voice_stopped_during_child_close(desk_root: Path) -> None:
    from unittest.mock import MagicMock

    from studio.engine import EngineEvent
    from studio.web_ui import WebSession

    session = WebSession(root=desk_root)
    parent, child = MagicMock(), MagicMock()
    session.voice = child
    session.voice_requested = True
    session.voice_enabled = True
    session.voice_stack.append((parent, "assistant_desk", None, None))

    def close_child(*, wait=True):
        if wait:
            session.close_voice()

    child.close.side_effect = close_child
    session.feed_voice(EngineEvent("desk_voice_exit", {}))

    assert session.voice is None
    assert not session.voice_requested
    assert not session.voice_enabled
    assert not session.voice_stack
    parent.close.assert_called_once_with(wait=False)


def test_call_waits_for_approval_then_returns_to_secretary(desk_root: Path, route_mock) -> None:
    engine = _engine(desk_root)
    turn = engine.run_turn("相談", stream=False)
    before, confirmation = _until_confirmation(turn)
    assert "承認された依頼" in confirmation.payload["briefing"]
    assert [e.payload["talent_id"] for e in before if e.type == "step_done"] == ["tsumugi"]
    assert len(list((desk_root / "sessions").glob("*.jsonl"))) == 1

    first = turn.send("承認")
    after = [first, *turn]
    assert [e.payload["talent_id"] for e in after if e.type == "step_done"] == ["solo_bot"]
    assert engine.ctx.org_id == "assistant_desk"
    records = read_jsonl(engine.state.logger.log_path)
    assert next(r for r in records if r["type"] == "secretary_decision")["outcome"] == "approved"
    returned = next(r for r in records if r["type"] == "secretary_return")
    assert returned["status"] == "returned"
    child = read_jsonl(desk_root / "sessions" / f"{returned['child_session_id']}.jsonl")
    assert next(r["text"] for r in child if r["type"] == "user_input") == "承認された依頼"
    assert any(r["type"] == "session_end" for r in child)
    child_result = next(r["text"] for r in child if r["type"] == "step")
    report = load_session_markdown(desk_root, engine.state.logger.session_id)
    assert "CALL | 組織: solo | ワークフロー: 直接送信" in report
    assert "結果: 返却" in report and child_result in report
    from studio.session_resume import load_resumed_session

    messages = load_resumed_session(desk_root, engine.state.logger.session_id).replay_messages
    assert any(child_result in message["content"] for message in messages)
    assert all('"operation"' not in message["content"] for message in messages)


def test_call_result_is_available_to_next_secretary_turn(desk_root: Path, route_mock, monkeypatch) -> None:
    import studio.engine as engine_module

    invoked = engine_module.invoke_mock_step
    inputs = []

    def capture(talent_id, step_number, **kwargs):
        if talent_id == "tsumugi":
            inputs.append(kwargs["user_message"])
        return invoked(talent_id, step_number, **kwargs)

    monkeypatch.setattr(engine_module, "invoke_mock_step", capture)
    engine = _engine(desk_root)
    turn = engine.run_turn("相談", stream=False)
    _until_confirmation(turn)
    list([turn.send("承認"), *turn])
    followup = engine.run_turn("詳しく教えて", stream=False)
    _until_confirmation(followup)
    list([followup.send("取消"), *followup])
    assert "これまでの呼び出し結果" in inputs[-1]
    assert "MOCK:solo_bot" in inputs[-1]
    records = read_jsonl(engine.state.logger.log_path)
    assert not any("呼び出し先からの結果を、利用者の依頼に沿って整理してください" in r.get("text", "")
                   for r in records if r["type"] == "user_input")


def test_secretary_reply_displays_once_without_raw_json(desk_root: Path, route_mock) -> None:
    from studio.web_ui import WebSession, run_user_message

    route_mock.clear()
    route_mock.update({"operation": "reply", "message": "ご相談を伺います。"})
    session = WebSession(root=desk_root)
    list(run_user_message(
        session, "こんにちは", "こんにちは", org_id="assistant_desk", workflow_value="assistant_route",
        stream=False, temperature=0.7,
    ))
    texts = [message["content"] for message in session.renderer.messages]
    assert sum("ご相談を伺います。" in text for text in texts) == 1
    assert not any('"operation"' in text for text in texts)


def test_cancel_and_invalid_change_do_not_execute(desk_root: Path, route_mock) -> None:
    engine = _engine(desk_root)
    turn = engine.run_turn("相談", stream=False)
    _until_confirmation(turn)
    event = turn.send("変更 call unknown -")
    assert event.type == "notice" and "候補" in event.payload["text"]
    assert next(turn).type == "await_text"
    events = [turn.send("取消"), *turn]
    assert not any(e.type == "step_done" for e in events)
    assert len(list((desk_root / "sessions").glob("*.jsonl"))) == 1
    records = read_jsonl(engine.state.logger.log_path)
    assert next(r for r in records if r["type"] == "secretary_decision")["outcome"] == "cancelled"


def _add_alternative_workflow(root: Path) -> None:
    workflow = {
        "name": "別の相談",
        "description": "別の切り口で相談する",
        "slots": {"member": {"description": "担当", "count": "1"}},
        "phases": [{"type": "serial", "steps": [{"slot": "member"}]}],
    }
    (root / "workflows" / "alternative.json").write_text(json.dumps(workflow), encoding="utf-8")


def test_cancel_then_select_alternative_requires_fresh_approval(desk_root: Path, route_mock) -> None:
    _add_alternative_workflow(desk_root)
    engine = _engine(desk_root)
    turn = engine.run_turn("相談", stream=False)
    _until_confirmation(turn)
    notice = turn.send("取消")
    assert "別の案" in notice.payload["text"]
    list(turn)

    retry = engine.run_turn("別の案", stream=False)
    events, confirmation = _until_confirmation(retry)
    options = next(e.payload["text"] for e in events if e.type == "notice" and "別の候補です" in e.payload["text"])
    assert "alternative" in options and "直接送信" not in options
    assert "承認された依頼" in confirmation.payload["briefing"]
    error = retry.send("承認")
    assert "取り消した提案は承認できません" in error.payload["text"]
    assert next(retry).type == "await_text"
    assert retry.send("1").type == "desk_speech"
    assert next(retry).type == "notice"
    confirmation = next(retry)
    assert "alternative" in confirmation.payload["briefing"]
    assert len(list((desk_root / "sessions").glob("*.jsonl"))) == 1
    list([retry.send("承認"), *retry])
    records = read_jsonl(engine.state.logger.log_path)
    handoff = next(r for r in records if r["type"] == "secretary_handoff")
    assert handoff["workflow"] == "alternative"
    child = read_jsonl(desk_root / "sessions" / f"{handoff['child_session_id']}.jsonl")
    assert next(r["text"] for r in child if r["type"] == "user_input") == "承認された依頼"


def test_confirmation_can_list_and_choose_candidates(desk_root: Path, route_mock) -> None:
    _add_alternative_workflow(desk_root)
    engine = _engine(desk_root)
    turn = engine.run_turn("相談", stream=False)
    _until_confirmation(turn)
    listing = turn.send("候補")
    assert "alternative" in listing.payload["text"]
    assert "別の切り口" in listing.payload["text"]
    assert next(turn).type == "await_text"
    assert turn.send("選択 2 jump | 修正した依頼").type == "desk_speech"
    assert next(turn).type == "notice"
    confirmation = next(turn)
    assert "jump" in confirmation.payload["briefing"] and "修正した依頼" in confirmation.payload["briefing"]
    assert len(list((desk_root / "sessions").glob("*.jsonl"))) == 1
    list([turn.send("取消"), *turn])


def test_invalid_or_unavailable_candidate_cannot_execute(desk_root: Path, route_mock) -> None:
    _add_alternative_workflow(desk_root)
    engine = _engine(desk_root)
    turn = engine.run_turn("相談", stream=False)
    _until_confirmation(turn)
    assert "一覧にある番号" in turn.send("1").payload["text"]
    assert next(turn).type == "await_text"
    assert "alternative" in turn.send("候補").payload["text"]
    assert next(turn).type == "await_text"
    assert "一覧にある番号" in turn.send("選択 999").payload["text"]
    assert next(turn).type == "await_text"
    (desk_root / "workflows" / "alternative.json").unlink()
    assert "候補" in turn.send("選択 2").payload["text"]
    assert next(turn).type == "await_text"
    list([turn.send("取消"), *turn])
    assert len(list((desk_root / "sessions").glob("*.jsonl"))) == 1
    events = list(engine.run_turn("別の案", stream=False))
    assert any("別の利用可能な候補がありません" in e.payload.get("text", "") for e in events)


def test_changed_request_only_transfers_confirmed_topic(desk_root: Path, route_mock) -> None:
    engine = _engine(desk_root)
    turn = engine.run_turn("相談", stream=False, attachment_context="ATTACHMENT_PRIVATE")
    _, confirmation = _until_confirmation(turn)
    assert "添付ファイル・ユーザーコンテキスト・RAG は渡しません" in confirmation.payload["briefing"]
    list_event = turn.send("変更 call solo - | 修正した依頼")
    assert list_event.type == "desk_speech"
    assert next(turn).type == "notice"
    updated = next(turn)
    assert updated.type == "await_text" and "修正した依頼" in updated.payload["briefing"]
    assert len(list((desk_root / "sessions").glob("*.jsonl"))) == 1
    list_event = turn.send("承認")
    list(turn)
    records = read_jsonl(engine.state.logger.log_path)
    assert next(r for r in records if r["type"] == "secretary_decision")["outcome"] == "changed"
    handoff = next(r for r in records if r["type"] == "secretary_handoff")
    child_path = desk_root / "sessions" / f"{handoff['child_session_id']}.jsonl"
    child = read_jsonl(child_path)
    assert next(r["text"] for r in child if r["type"] == "user_input") == "修正した依頼"
    assert next(r for r in child if r["type"] == "session_meta")["generation"]["user_context"] is False
    assert "ATTACHMENT_PRIVATE" not in child_path.read_text(encoding="utf-8")
    assert next(r for r in child if r["type"] == "secretary_arrival")["source_session_id"] == engine.state.logger.session_id


def test_jump_keeps_destination_for_next_message(desk_root: Path, route_mock) -> None:
    route_mock["operation"] = "jump"
    engine = _engine(desk_root)
    turn = engine.run_turn("相談", stream=False)
    _until_confirmation(turn)
    after = [turn.send("承認"), *turn]
    assert any(e.type == "desk_jump" for e in after)
    assert engine.ctx.org_id == "solo"
    assert [e.payload["talent_id"] for e in after if e.type == "step_done"] == ["solo_bot"]
    next_turn = list(engine.run_turn("続きの質問", stream=False))
    assert [e.payload["talent_id"] for e in next_turn if e.type == "step_done"] == ["solo_bot"]


def test_jump_blocked_by_quota_keeps_secretary(desk_root: Path, route_mock, monkeypatch: pytest.MonkeyPatch) -> None:
    from studio.quota import QuotaCheck

    route_mock["operation"] = "jump"
    monkeypatch.setattr(
        "studio.desk_session.checks_for_session",
        lambda *args: [QuotaCheck("mock", 1, 1, 0, 1, 0, True, "利用枠不足")],
    )
    engine = _engine(desk_root)
    turn = engine.run_turn("相談", stream=False)
    _until_confirmation(turn)
    events = [turn.send("承認"), *turn]
    assert any(e.type == "notice" and "利用枠不足" in e.payload["text"] for e in events)
    assert not any(e.type == "desk_jump" for e in events)
    assert engine.ctx.org_id == "assistant_desk"
    assert len(list((desk_root / "sessions").glob("*.jsonl"))) == 1


def test_invalid_model_output_never_executes(desk_root: Path, route_mock) -> None:
    route_mock["organization"] = "unknown"
    engine = _engine(desk_root)
    events = list(engine.run_turn("相談", stream=False))
    assert not any(e.type == "await_text" for e in events)
    assert any(e.type == "notice" and "実行していません" in e.payload["text"] for e in events)
    assert len(list((desk_root / "sessions").glob("*.jsonl"))) == 1


def test_call_failure_does_not_claim_success(desk_root: Path, route_mock, monkeypatch: pytest.MonkeyPatch) -> None:
    import studio.engine as engine_module

    original = engine_module.invoke_mock_step

    def failing(talent_id, step_number, **kwargs):
        if talent_id == "solo_bot":
            raise RuntimeError("destination unavailable")
        return original(talent_id, step_number, **kwargs)

    monkeypatch.setattr(engine_module, "invoke_mock_step", failing)
    engine = _engine(desk_root)
    turn = engine.run_turn("相談", stream=False)
    _until_confirmation(turn)
    events = [turn.send("承認"), *turn]
    assert any(e.type == "step_error" for e in events)
    assert not any(e.type == "step_done" and e.payload["talent_id"] == "tsumugi" for e in events)
    records = read_jsonl(engine.state.logger.log_path)
    assert next(r for r in records if r["type"] == "secretary_return")["status"] == "error"


def test_web_confirmation_and_jump_continue_in_destination(desk_root: Path, route_mock) -> None:
    from studio.web_ui import WebSession, resume_after_reply, run_user_message

    route_mock["operation"] = "jump"
    session = WebSession(root=desk_root)
    kwargs = {
        "org_id": "assistant_desk", "workflow_value": "assistant_route",
        "stream": False, "temperature": 0.7,
    }
    list(run_user_message(session, "相談", "相談", **kwargs))
    assert session.pending is not None
    assert session.pending.event.payload["desk_confirmation"]
    list(resume_after_reply(session, "承認"))
    assert session.engine.ctx.org_id == "solo"
    list(run_user_message(session, "続き", "続き", **kwargs))
    assert session.engine.ctx.org_id == "solo"
    assert any("MOCK:solo_bot" in message["content"] for message in session.renderer.messages)


@pytest.mark.parametrize("operation", ["call", "jump"])
def test_web_participants_include_approved_destination(desk_root: Path, route_mock, operation: str) -> None:
    from studio.web_ui import WebSession, resume_after_reply, run_user_message

    (desk_root / "organizations/solo/voice_mapping.json").write_text(
        '{"solo_bot":{"speaker":2,"label":"四国めたん"}}', encoding="utf-8"
    )
    route_mock["operation"] = operation
    session = WebSession(root=desk_root)
    kwargs = {"org_id": "assistant_desk", "workflow_value": "assistant_route", "stream": False, "temperature": 0.7}
    list(run_user_message(session, "相談", "相談", **kwargs))
    initial = session.participants_update()
    assert "tsumugi" in initial and "solo_bot" not in initial
    list(resume_after_reply(session, "承認"))
    participants = session.participants_update()
    assert "tsumugi" in participants and "solo_bot" in participants
    assert "VOICEVOX: 四国めたん" in participants
    assert "呼び出し先" in participants
    list(run_user_message(session, "続き", "続き", **kwargs))
    if operation == "call":
        list(resume_after_reply(session, "承認"))
    assert len(session.called_participants) == 1
    session.reset_chat()
    assert not session.called_participants


def test_cancelled_proposal_does_not_add_participants(desk_root: Path, route_mock) -> None:
    from studio.web_ui import WebSession, resume_after_reply, run_user_message

    session = WebSession(root=desk_root)
    list(run_user_message(
        session, "相談", "相談", org_id="assistant_desk", workflow_value="assistant_route",
        stream=False, temperature=0.7,
    ))
    list(resume_after_reply(session, "取消"))
    assert not session.called_participants


def test_repeated_call_preserves_previous_voice_credit(desk_root: Path, route_mock) -> None:
    from studio.web_ui import WebSession, resume_after_reply, run_user_message

    mapping = desk_root / "organizations/solo/voice_mapping.json"
    mapping.write_text('{"solo_bot":{"speaker":2,"label":"四国めたん"}}', encoding="utf-8")
    session = WebSession(root=desk_root)
    kwargs = {"org_id": "assistant_desk", "workflow_value": "assistant_route", "stream": False, "temperature": 0.7}
    list(run_user_message(session, "相談", "相談", **kwargs))
    list(resume_after_reply(session, "承認"))
    mapping.write_text('{"solo_bot":{"speaker":3,"label":"ずんだもん"}}', encoding="utf-8")
    list(run_user_message(session, "別の相談", "別の相談", **kwargs))
    list(resume_after_reply(session, "承認"))
    participants = session.participants_update()
    assert "VOICEVOX: 四国めたん" in participants
    assert "VOICEVOX: ずんだもん" in participants


def test_resume_restores_recorded_call_credits(desk_root: Path, route_mock) -> None:
    from studio.session_resume import load_resumed_session
    from studio.web_ui import WebSession, resume_after_reply, run_user_message

    mapping = desk_root / "organizations/solo/voice_mapping.json"
    mapping.write_text('{"solo_bot":{"speaker":2,"label":"四国めたん"}}', encoding="utf-8")
    session = WebSession(root=desk_root)
    list(run_user_message(
        session, "相談", "相談", org_id="assistant_desk", workflow_value="assistant_route",
        stream=False, temperature=0.7,
    ))
    list(resume_after_reply(session, "承認"))
    parent_id = session.engine.state.logger.session_id
    session.close_engine()
    mapping.write_text('{"solo_bot":{"speaker":3,"label":"ずんだもん"}}', encoding="utf-8")
    resumed = load_resumed_session(desk_root, parent_id)
    restored = WebSession(root=desk_root)
    ctx = load_session_context("assistant_desk", desk_root, workflow_id="assistant_route")
    restored.resume_branch(resumed, ctx, stream=False, temperature=0.7)
    participants = restored.participants_update()
    assert "solo_bot" in participants
    assert "VOICEVOX: 四国めたん" in participants
    assert "VOICEVOX: ずんだもん" not in participants


def test_resume_recovers_unlabeled_engine_credit_from_audio(desk_root: Path, route_mock) -> None:
    from studio.session_resume import load_resumed_session
    from studio.web_ui import WebSession, resume_after_reply, run_user_message

    (desk_root / "organizations/solo/voice_mapping.json").write_text(
        '{"solo_bot":{"speaker":2}}', encoding="utf-8"
    )
    session = WebSession(root=desk_root)
    list(run_user_message(
        session, "相談", "相談", org_id="assistant_desk", workflow_value="assistant_route",
        stream=False, temperature=0.7,
    ))
    list(resume_after_reply(session, "承認"))
    parent_id = session.engine.state.logger.session_id
    records = read_jsonl(session.engine.state.logger.log_path)
    child_id = next(item["child_session_id"] for item in records if item["type"] == "secretary_handoff")
    audio = desk_root / "sessions" / "audio" / child_id
    audio.mkdir(parents=True)
    (audio / "timeline.jsonl").write_text(
        '{"kind":"utterance_text","talent_id":"solo_bot"}\n', encoding="utf-8"
    )
    session.close_engine()
    restored = WebSession(root=desk_root)
    restored.resume_branch(
        load_resumed_session(desk_root, parent_id),
        load_session_context("assistant_desk", desk_root, workflow_id="assistant_route"),
        stream=False, temperature=0.7,
    )
    assert "VOICEVOX</span>" in restored.participants_update()


@pytest.mark.parametrize("operation", ["call", "jump"])
def test_web_voice_uses_separate_session_timelines(desk_root: Path, route_mock, monkeypatch, operation: str) -> None:
    from types import SimpleNamespace

    from studio import voice, web_ui
    from tests.parity.test_voice_bench import make_wav

    (desk_root / "organizations/solo/voice_mapping.json").write_text(
        '{"solo_bot":{"speaker":2}}', encoding="utf-8"
    )
    spoken = []
    monkeypatch.setattr(voice, "synthesize", lambda text, entry, *_args: spoken.append((text, entry["speaker"])) or make_wav())
    monkeypatch.setattr(web_ui, "engine_available", lambda _url: True)
    monkeypatch.setattr(web_ui, "engine_monitor", lambda _urls: SimpleNamespace(
        start=lambda: None, set_busy=lambda *_args: None,
        mark_off=lambda *_args: None, is_alive=lambda *_args: True,
    ))
    route_mock["operation"] = operation
    session = web_ui.WebSession(root=desk_root)
    kwargs = {"org_id": "assistant_desk", "workflow_value": "assistant_route", "stream": False, "temperature": 0.7}
    try:
        list(web_ui.run_user_message(session, "相談", "相談", voice=True, **kwargs))
        parent_id = session.engine.state.logger.session_id
        assert session.voice is not None
        list(web_ui.resume_after_reply(session, "承認"))
        records = read_jsonl(desk_root / "sessions" / f"{parent_id}.jsonl")
        child_id = next(r["child_session_id"] for r in records if r["type"] == "secretary_handoff")
        if operation == "jump":
            list(web_ui.run_user_message(session, "続き", "続き", voice=True, **kwargs))
        assert session.voice is not None
        session.voice.drain()
        assert (desk_root / "sessions/audio" / parent_id / "01_tsumugi.wav").exists()
        assert (desk_root / "sessions/audio" / child_id / "01_solo_bot.wav").exists()
        if operation == "jump":
            assert (desk_root / "sessions/audio" / child_id / "02_solo_bot.wav").exists()
        assert any(speaker == 8 for _, speaker in spoken)
        assert any(speaker == 2 for _, speaker in spoken)
        assert all('"operation"' not in text for text, _ in spoken)
        assert session.relay is not None
        while session.relay.next_if_idle() is not None:
            session.relay.started()
            session.relay.finished()
        parent_audio = read_jsonl(desk_root / "sessions/audio" / parent_id / "timeline.jsonl")
        child_audio = read_jsonl(desk_root / "sessions/audio" / child_id / "timeline.jsonl")
        assert all("solo_bot" not in r.get("file", "") for r in parent_audio)
        assert all("tsumugi" not in r.get("file", "") for r in child_audio)
        assert any(r["kind"] == "play_start" for r in parent_audio)
        assert any(r["kind"] == "play_start" for r in child_audio)
        if operation == "call":
            from fastapi import FastAPI
            from fastapi.testclient import TestClient
            from playwright.sync_api import sync_playwright
            from studio.voice_regen import regenerate_audio
            from studio.voice_timeline import (
                mount_timeline_route, replay_audio_file, replay_data, replay_iframe_html,
            )
            from studio.terminal_replay import load_replay

            data = replay_data(desk_root, parent_id)
            child_file = f"{child_id}::01_solo_bot.wav"
            assert any(e.get("file") == child_file and e.get("talent_id") == "solo_bot"
                       for e in data["events"] if e["kind"] == "utterance_text")
            assert any(p["file"] == child_file for p in data["playback"]["plays"])
            assert replay_audio_file(desk_root / "sessions/audio" / parent_id, child_file).is_file()
            assert not (desk_root / "sessions/audio" / parent_id / "02_tsumugi.wav").exists()
            app = FastAPI()
            mount_timeline_route(app, desk_root)
            client = TestClient(app)
            live = client.get(f"/studio/audio/{parent_id}/timeline.jsonl")
            assert child_file in live.text
            snapshot = client.get(f"/studio/audio/{parent_id}/playback.json").json()
            assert any(p["file"] == child_file for p in snapshot["playback"]["plays"])
            assert child_id in snapshot["audio_bases"]
            terminal = load_replay(desk_root, parent_id)
            assert any(play.file == child_file for play in terminal.plays)
            assert any("MOCK:solo_bot" in text.text for text in terminal.texts)
            executable = Path("/usr/bin/chromium")
            if executable.is_file():
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True, executable_path=str(executable))
                    try:
                        page = browser.new_page()
                        page.set_content(replay_iframe_html(desk_root, parent_id))
                        frame = page.locator("iframe").element_handle().content_frame()
                        assert frame is not None
                        assert frame.evaluate("f => DATA.playback.plays.some(p => p.file === f)", child_file)
                        assert frame.evaluate("f => audioUrl(f)", child_file).endswith(f"/{child_id}/01_solo_bot.wav")
                        assert frame.evaluate("f => talentOf(f)", child_file) == "solo_bot"
                        assert frame.evaluate(
                            "es => buildModel(es).lanes[0].bars.some(b => b.label === short(DATA.names.solo_bot))",
                            [json.loads(line) for line in live.text.splitlines()],
                        )
                    finally:
                        browser.close()
            monkeypatch.setattr(voice, "engine_available", lambda _url: True)
            spoken.clear()
            result = regenerate_audio(desk_root, parent_id, urls=["http://voice.test"], force=True)
            assert child_file in result.created
            assert any(speaker == 2 for _, speaker in spoken)
    finally:
        session.close_voice()


@pytest.mark.parametrize("operation", ["call", "jump"])
def test_terminal_session_supports_confirmation(desk_root: Path, route_mock, operation: str) -> None:
    from MultiRoleStudioCLI import build_parser
    from studio.terminal_ui import TerminalSession

    route_mock["operation"] = operation
    args = build_parser().parse_args(["--root", str(desk_root), "--org", "assistant_desk", "--workflow", "assistant_route"])
    args.stream = False
    ctx = load_session_context("assistant_desk", desk_root, workflow_id="assistant_route")
    session = TerminalSession(ctx, args)
    session.worker.start()
    session.requests.put("相談")
    events = []
    try:
        while True:
            event = session.events.get(timeout=10)
            events.append(event)
            if event.type == "await_text" and event.payload.get("desk_confirmation"):
                session.replies.put("承認")
            if event.type == "ui_turn_done":
                break
        assert any(e.type == "step_done" and e.payload["talent_id"] == "solo_bot" for e in events)
        assert session.engine.ctx.org_id == ("solo" if operation == "jump" else "assistant_desk")
    finally:
        session.stop()
        session.worker.join(timeout=10)
    assert not session.worker.is_alive()


@pytest.mark.parametrize("operation", ["call", "jump"])
def test_terminal_voice_tracks_each_session(desk_root: Path, route_mock, monkeypatch, operation: str) -> None:
    import MultiRoleStudio
    from MultiRoleStudioCLI import build_parser
    from studio import voice
    from studio.terminal_ui import TerminalSession
    from tests.parity.test_voice_bench import make_wav

    (desk_root / "organizations/solo/voice_mapping.json").write_text(
        '{"solo_bot":{"speaker":2}}', encoding="utf-8"
    )
    spoken = []
    monkeypatch.setattr(voice, "synthesize", lambda text, entry, *_args: spoken.append((text, entry["speaker"])) or make_wav())
    monkeypatch.setattr(MultiRoleStudio, "create_voice_reader", lambda _args, ctx: voice.VoiceReader(
        ctx.root, voice.load_voice_mapping(ctx.root, ctx.org_id), play=False,
    ))
    route_mock["operation"] = operation
    args = build_parser().parse_args([
        "--root", str(desk_root), "--org", "assistant_desk", "--workflow", "assistant_route", "--voice",
    ])
    args.stream = False
    session = TerminalSession(load_session_context("assistant_desk", desk_root, workflow_id="assistant_route"), args)
    session.worker.start()
    session.requests.put("相談")
    parent_id = None
    try:
        while True:
            event = session.events.get(timeout=10)
            if isinstance(event, voice.VoiceProgress):
                continue
            if event.type == "session_start" and parent_id is None:
                parent_id = event.payload["session_id"]
            if event.type == "await_text" and event.payload.get("desk_confirmation"):
                session.replies.put("承認")
            if event.type == "ui_error":
                pytest.fail(event.payload["text"])
            if event.type == "ui_turn_done":
                break
    finally:
        session.stop()
        session.worker.join(timeout=10)
    assert not session.worker.is_alive()
    assert parent_id is not None
    parent_records = read_jsonl(desk_root / "sessions" / f"{parent_id}.jsonl")
    child_id = next(r["child_session_id"] for r in parent_records if r["type"] == "secretary_handoff")
    assert (desk_root / "sessions/audio" / parent_id / "01_tsumugi.wav").exists()
    assert (desk_root / "sessions/audio" / child_id / "01_solo_bot.wav").exists()
    assert {speaker for _, speaker in spoken} == {2, 8}
    assert all('"operation"' not in text for text, _ in spoken)


def test_plain_cli_reads_call_and_returns(desk_root: Path, route_mock, monkeypatch) -> None:
    import MultiRoleStudio
    from studio import voice
    from tests.parity.test_voice_bench import make_wav

    (desk_root / "organizations/solo/voice_mapping.json").write_text(
        '{"solo_bot":{"speaker":2}}', encoding="utf-8"
    )
    spoken = []
    monkeypatch.setattr(voice, "synthesize", lambda text, entry, *_args: spoken.append(entry["speaker"]) or make_wav())
    monkeypatch.setattr(MultiRoleStudio, "create_voice_reader", lambda _args, ctx: voice.VoiceReader(
        ctx.root, voice.load_voice_mapping(ctx.root, ctx.org_id), play=False,
    ))
    replies = iter(["相談", "承認", "q"])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(replies))
    assert MultiRoleStudio.main([
        "--root", str(desk_root), "--org", "assistant_desk", "--workflow", "assistant_route",
        "--voice", "--stream", "off",
    ]) == 0
    assert spoken.count(8) >= 2
    assert 2 in spoken


def test_desk_speech_is_displayed_in_terminal_and_cli(capsys) -> None:
    from MultiRoleStudio import print_event
    from studio.engine import EngineEvent
    from studio.terminal_ui import TerminalModel

    model = TerminalModel()
    model.apply(EngineEvent("step_start", {"talent_id": "tsumugi", "display_name": "つむぎ"}))
    model.apply(EngineEvent("step_done", {
        "talent_id": "tsumugi", "text": '{"operation":"call"}', "desk_raw_response": True,
    }))
    model.apply(EngineEvent("ui_voice_queued", {"talent_id": "tsumugi", "file": "01_tsumugi.wav"}))
    speech = EngineEvent("desk_speech", {
        "talent_id": "tsumugi", "display_name": "つむぎ", "text": "ご提案します。",
    })
    model.apply(speech)
    assert [message.text for message in model.messages] == ["ご提案します。"]
    assert model.voice_messages["01_tsumugi.wav"].text == "ご提案します。"
    print_event(speech, use_stream=False)
    assert "ご提案します。" in capsys.readouterr().out


def test_batch_mode_rejects_unconfirmed_routing(desk_root: Path) -> None:
    from MultiRoleStudio import validate_batch_mode
    from studio.validation import StudioValidationError

    ctx = load_session_context("assistant_desk", desk_root, workflow_id="assistant_route")
    with pytest.raises(StudioValidationError, match="確認"):
        validate_batch_mode(ctx, "相談")


def test_web_browser_shows_spoken_proposal_before_approval(desk_root: Path, route_mock, monkeypatch) -> None:
    import socket
    import threading
    from types import SimpleNamespace

    import MultiRoleStudioWeb as web
    from playwright.sync_api import sync_playwright
    from studio import voice, web_ui
    from tests.parity.test_voice_bench import make_wav

    executable = Path("/usr/bin/chromium")
    if not executable.is_file():
        pytest.skip("システム Chromium がありません")
    synthesized = threading.Event()
    speeches = []
    original_handle = voice.VoiceReader.handle

    def handle(reader, event, tag=None):
        if event.type == "desk_speech":
            speeches.append(event.payload["text"])
        return original_handle(reader, event, tag)

    def synthesize(*_args):
        synthesized.set()
        return make_wav()

    monkeypatch.setattr(voice.VoiceReader, "handle", handle)
    monkeypatch.setattr(voice, "synthesize", synthesize)
    monkeypatch.setattr(web_ui, "engine_available", lambda _url: True)
    monkeypatch.setattr(web_ui, "engine_monitor", lambda _urls: SimpleNamespace(
        start=lambda: None, set_busy=lambda *_args: None,
        mark_off=lambda *_args: None, is_alive=lambda *_args: True,
    ))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    demo = web.build_ui(desk_root, cli_org="assistant_desk", cli_workflow="assistant_route")
    try:
        demo.launch(server_name="127.0.0.1", server_port=port, prevent_thread_lock=True, quiet=True)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=str(executable))
            try:
                page = browser.new_page()
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.locator("#studio-voice-cb input").check()
                page.get_by_label("メッセージ", exact=True).fill("相談")
                page.get_by_role("button", name="送信", exact=True).click()
                page.wait_for_function(
                    "() => document.body.innerText.includes('この依頼内容だけを渡します')", timeout=30000,
                )
                assert synthesized.wait(10)
                assert len(speeches) == 1
                assert speeches[0] in page.locator("#studio-chatbot").inner_text()
                assert '"operation"' not in page.locator("#studio-chatbot").inner_text()
                session_logs = list((desk_root / "sessions").glob("*.jsonl"))
                assert len(session_logs) == 1
                timeline = read_jsonl(desk_root / "sessions" / "audio" / session_logs[0].stem / "timeline.jsonl")
                assert next(event["text"] for event in timeline if event["kind"] == "utterance_text") == speeches[0]

                page.get_by_label("メッセージ", exact=True).fill("変更 call solo - | 修正した依頼")
                page.get_by_role("button", name="送信", exact=True).click()
                page.wait_for_function(
                    "() => document.body.innerText.includes('変更後は、soloの直接送信')", timeout=30000,
                )
                assert len(speeches) == 2
                assert speeches[1] in page.locator("#studio-chatbot").inner_text()
                assert len(list((desk_root / "sessions").glob("*.jsonl"))) == 1
            finally:
                browser.close()
    finally:
        demo.close()


def test_web_live_timeline_stays_visible_while_call_voice_connects(desk_root: Path, route_mock, monkeypatch) -> None:
    import socket
    import threading
    from types import SimpleNamespace

    import MultiRoleStudioWeb as web
    from playwright.sync_api import sync_playwright
    from studio import voice, web_ui
    from tests.parity.test_voice_bench import make_wav

    executable = Path("/usr/bin/chromium")
    if not executable.is_file():
        pytest.skip("システム Chromium がありません")
    (desk_root / "organizations/solo/voice_mapping.json").write_text(
        '{"solo_bot":{"speaker":2}}', encoding="utf-8"
    )
    shutil.copytree(desk_root / "organizations/solo", desk_root / "organizations/other")
    _add_alternative_workflow(desk_root)
    entered = [threading.Event(), threading.Event()]
    release = [threading.Event(), threading.Event()]
    checks = 0

    def available(_url):
        nonlocal checks
        checks += 1
        if checks in (2, 3):
            index = checks - 2
            entered[index].set()
            assert release[index].wait(30)
        return True

    monkeypatch.setattr(voice, "synthesize", lambda *_args: make_wav())
    monkeypatch.setattr(web_ui, "engine_available", available)
    monkeypatch.setattr(web_ui, "engine_monitor", lambda _urls: SimpleNamespace(
        start=lambda: None, set_busy=lambda *_args: None,
        mark_off=lambda *_args: None, is_alive=lambda *_args: True,
    ))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    demo = web.build_ui(
        desk_root, cli_org="assistant_desk", cli_workflow="assistant_route",
        voicevox_url="http://voice.test:50021",
    )
    try:
        demo.launch(server_name="127.0.0.1", server_port=port, prevent_thread_lock=True, quiet=True)
        web.mount_timeline_route(demo.app, desk_root)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=str(executable))
            try:
                page = browser.new_page()
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.locator("#studio-voice-cb input").check()
                box = page.get_by_label("メッセージ", exact=True)
                send = page.get_by_role("button", name="送信", exact=True)
                box.fill("相談")
                send.click()
                page.wait_for_function(
                    "() => document.body.innerText.includes('この依頼内容だけを渡します')", timeout=30000,
                )
                chart = page.locator("#studio-live-timing iframe")
                chart.wait_for(state="visible", timeout=10000)
                frame = chart.element_handle().content_frame()
                assert frame is not None
                frame.evaluate("window.callTimelineMarker = 1")
                box.fill("承認")
                send.click()
                assert entered[0].wait(10)
                page.wait_for_timeout(2500)
                assert chart.is_visible()
                assert frame.evaluate("window.callTimelineMarker") == 1
                release[0].set()
                page.wait_for_function(
                    "() => document.body.innerText.includes('呼び出し先から秘書へ戻りました')", timeout=30000,
                )
                assert chart.is_visible()
                frame.wait_for_function(
                    "() => events.some(e => e.call_session_id && e.kind === 'step_start')", timeout=15000,
                )

                route_mock["organization"] = "other"
                route_mock["workflow"] = "alternative"
                box.fill("別の相談")
                send.click()
                page.wait_for_function(
                    "() => document.body.innerText.includes('提案: call / other / alternative')", timeout=30000,
                )
                box.fill("承認")
                send.click()
                assert entered[1].wait(10)
                page.wait_for_timeout(2500)
                assert chart.is_visible()
                assert frame.evaluate("window.callTimelineMarker") == 1
                release[1].set()
                frame.wait_for_function(
                    "() => new Set(events.filter(e => e.call_session_id && e.kind === 'step_start')"
                    ".map(e => e.call_session_id)).size === 2",
                    timeout=30000,
                )
                assert chart.is_visible()
                assert frame.evaluate("window.callTimelineMarker") == 1
            finally:
                for event in release:
                    event.set()
                browser.close()
    finally:
        for event in release:
            event.set()
        demo.close()


def test_web_browser_can_change_and_approve_call(desk_root: Path, route_mock) -> None:
    import socket

    from playwright.sync_api import sync_playwright
    import MultiRoleStudioWeb as web

    executable = Path("/usr/bin/chromium")
    if not executable.is_file():
        pytest.skip("システム Chromium がありません")
    (desk_root / "organizations/solo/voice_mapping.json").write_text(
        '{"solo_bot":{"speaker":2,"label":"四国めたん"}}', encoding="utf-8"
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    demo = web.build_ui(desk_root, cli_org="assistant_desk", cli_workflow="assistant_route")
    try:
        demo.launch(server_name="127.0.0.1", server_port=port, prevent_thread_lock=True, quiet=True)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=str(executable))
            try:
                page = browser.new_page()
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                box = page.get_by_label("メッセージ", exact=True)
                box.wait_for(timeout=15000)
                participants = page.locator("#studio-participants")
                box.fill("相談")
                page.get_by_role("button", name="送信", exact=True).click()
                page.wait_for_function(
                    "() => document.body.innerText.includes('この依頼内容だけを渡します')",
                    timeout=30000,
                )
                box.fill("変更 call solo - | 修正した依頼")
                page.get_by_role("button", name="送信", exact=True).click()
                page.wait_for_function(
                    "() => document.body.innerText.includes('改めて承認') && "
                    "document.body.innerText.includes('修正した依頼')",
                    timeout=30000,
                )
                assert "MOCK:solo_bot" not in page.locator("body").inner_text()
                assert "solo_bot" not in participants.inner_text()
                box.fill("承認")
                page.get_by_role("button", name="送信", exact=True).click()
                page.wait_for_function(
                    "() => document.body.innerText.includes('呼び出し先から秘書へ戻りました')",
                    timeout=30000,
                )
                assert '"operation"' not in page.locator("body").inner_text()
                assert "MOCK:solo_bot" in page.locator("body").inner_text()
                page.wait_for_function(
                    "() => document.querySelector('#studio-participants').innerText.includes('solo_bot')",
                    timeout=10000,
                )
                assert "tsumugi" in participants.inner_text()
                page.locator("#studio-voice-cb input").check()
                assert participants.get_by_text("VOICEVOX: 四国めたん", exact=True).is_visible()
                page.get_by_role("button", name="新規チャット", exact=True).click()
                page.wait_for_function(
                    "() => !document.querySelector('#studio-participants').innerText.includes('solo_bot')",
                    timeout=10000,
                )
            finally:
                browser.close()
    finally:
        demo.close()


def test_web_browser_can_choose_alternative_after_cancellation(desk_root: Path, route_mock) -> None:
    import socket

    import MultiRoleStudioWeb as web
    from playwright.sync_api import sync_playwright

    executable = Path("/usr/bin/chromium")
    if not executable.is_file():
        pytest.skip("システム Chromium がありません")
    _add_alternative_workflow(desk_root)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    demo = web.build_ui(desk_root, cli_org="assistant_desk", cli_workflow="assistant_route")
    try:
        demo.launch(server_name="127.0.0.1", server_port=port, prevent_thread_lock=True, quiet=True)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=str(executable))
            try:
                page = browser.new_page()
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                box = page.get_by_label("メッセージ", exact=True)
                send = page.get_by_role("button", name="送信", exact=True)
                box.fill("相談")
                send.click()
                page.wait_for_function(
                    "() => document.body.innerText.includes('この依頼内容だけを渡します')", timeout=30000,
                )
                box.fill("取消")
                send.click()
                page.wait_for_function(
                    "() => document.body.innerText.includes('「別の案」で他の候補を選べます')", timeout=30000,
                )
                box.fill("別の案")
                send.click()
                page.wait_for_function(
                    "() => document.body.innerText.includes('別の切り口で相談する')", timeout=30000,
                )
                assert "MOCK:solo_bot" not in page.locator("body").inner_text()
                box.fill("1")
                send.click()
                page.wait_for_function(
                    "() => document.body.innerText.includes('変更内容を確認し、改めて承認してください')",
                    timeout=30000,
                )
                assert "MOCK:solo_bot" not in page.locator("body").inner_text()
                box.fill("承認")
                send.click()
                page.wait_for_function(
                    "() => document.body.innerText.includes('呼び出し先から秘書へ戻りました')", timeout=30000,
                )
                assert "MOCK:solo_bot" in page.locator("body").inner_text()
            finally:
                browser.close()
    finally:
        demo.close()
