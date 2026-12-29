"""Phase 4a Web UI event rendering parity tests."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from studio.assistants import MockAssistant
from studio.engine import EngineEvent, SessionEngine, collect_events
from studio.loader import load_session_context, workflow_web_search_default
from studio.rag_ui import build_rag_ui_state
from studio.web_ui import (
    ChatEventRenderer,
    FILE_ONLY_DEFAULT,
    IDLE_STATUS,
    WebSession,
    handle_chat_submit,
    initial_workflow_for_org,
    last_rag_injection_preview,
    list_organizations,
    list_workflows,
    resolve_user_input_with_attachments,
    workflow_available_for_org,
    workflow_dropdown_choices,
    workflow_dropdown_choices_for_org,
    resolve_workflow_value_for_org,
)


def test_list_organizations_and_workflows(studio_root: Path) -> None:
    orgs = list_organizations(studio_root)
    assert "solo" in orgs
    wfs = list_workflows(studio_root)
    assert isinstance(wfs, list)
    choices = workflow_dropdown_choices(studio_root)
    assert choices[0][1] == ""


def _copy_nokuru_tree(studio_root: Path) -> None:
    repo = Path(__file__).resolve().parents[2]
    import json
    import shutil

    for name in (
        "workflows",
        "organizations/nokuru",
        "talents/hinata.json",
        "talents/satsuki.json",
        "talents/kaede.json",
        "talents/yuki.json",
    ):
        src = repo / name
        if src.is_file():
            dest = studio_root / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
        elif src.is_dir():
            dest = studio_root / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            if not dest.exists():
                shutil.copytree(src, dest)
            else:
                for path in src.glob("*.json"):
                    shutil.copy2(path, dest / path.name)

    mapping = {
        "hinata": {"assistant": "mock"},
        "satsuki": {"assistant": "mock"},
        "kaede": {"assistant": "mock"},
        "yuki": {"assistant": "mock"},
    }
    (studio_root / "organizations" / "nokuru" / "model_mapping.json").write_text(
        json.dumps(mapping, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def test_workflow_dropdown_choices_for_org_hides_unbound(studio_root: Path) -> None:
    _copy_nokuru_tree(studio_root)
    config_path = studio_root / "organizations" / "nokuru" / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config.get("workflow_bindings", {}).pop("quiz", None)
    config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")

    choices = workflow_dropdown_choices_for_org(studio_root, "nokuru")
    values = {value for _, value in choices}
    assert "quiz" not in values
    assert "meeting" in values
    assert resolve_workflow_value_for_org(studio_root, "nokuru", "quiz") == "meeting"
    assert workflow_available_for_org(studio_root, "nokuru", "quiz") is False
    assert workflow_available_for_org(studio_root, "nokuru", "meeting") is True
    assert workflow_available_for_org(studio_root, "nokuru", "discussion") is True


def test_initial_workflow_prefers_request_then_org_default(studio_root: Path) -> None:
    _copy_nokuru_tree(studio_root)
    assert initial_workflow_for_org(studio_root, "nokuru") == "meeting"
    assert initial_workflow_for_org(studio_root, "nokuru", "quiz") == "quiz"
    assert initial_workflow_for_org(studio_root, "nokuru", "no_such_workflow") == "meeting"
    assert initial_workflow_for_org(studio_root, "solo") == ""


def test_org_change_handles_workflow_from_previous_choices(studio_root: Path, monkeypatch) -> None:
    import asyncio

    from gradio.state_holder import SessionState
    import MultiRoleStudioWeb as web

    _copy_nokuru_tree(studio_root)

    class Monitor:
        def start(self):
            pass

        def states(self):
            return []

    monkeypatch.setattr(web, "engine_monitor", lambda _urls: Monitor())
    demo = web.build_ui(studio_root, cli_org="solo", voicevox_url_from_config=True)
    try:
        initial_session = next(
            block.value
            for block in demo.blocks.values()
            if isinstance(getattr(block, "value", None), WebSession)
        )
        assert initial_session.voicevox_url_from_config is True

        callback = next(fn for fn in demo.fns.values() if fn.name == "on_org_change" and len(fn.inputs) == 2)
        state = SessionState(demo)
        result = asyncio.run(demo.process_api(callback, ["solo", "meeting"], state=state))
        update = result["data"][0]
        assert update["value"] == ""
        assert "meeting" not in [value for _, value in update["choices"]]

        change = next(fn for fn in demo.fns.values() if fn.name == "on_wf_change")
        result = asyncio.run(demo.process_api(change, ["solo", "meeting", None, None, None], state=state))
        assert result["data"][0]["value"] == ""
        assert "ワークフロー未設定" in result["data"][4]

        result = asyncio.run(demo.process_api(change, ["solo", "../missing", None, None, None], state=state))
        assert result["data"][0]["value"] == ""
        assert "存在しません" in result["data"][4]

        result = asyncio.run(demo.process_api(callback, ["nokuru", "meeting"], state=state))
        assert result["data"][0]["value"] == "meeting"

        active = WebSession(root=studio_root)
        active.ensure_engine("solo", "", False, 0.7)
        active.called_participants.append("呼び出し先クレジット")
        result = change.fn("solo", "", "", "", active)
        assert "呼び出し先クレジット" in result[1]

        submit = next(fn for fn in demo.fns.values() if fn.name == "on_submit")
        session = WebSession(root=studio_root)
        result = next(submit.fn(
            session, "message", "solo", "meeting", False, 0.7,
            False, False, None, False, False, False, False,
        ))
        assert "選び直してください" in result[2]
        assert session.engine is None

        image = studio_root / "sky.png"
        image.write_bytes(b"image")
        monkeypatch.setattr("studio.web_ui.describe_images", lambda *_args: "星が見えます。")
        updates = list(submit.fn(
            WebSession(root=studio_root), "何ですか？", "solo", "", False, 0.7,
            False, False, [str(image)], False, False, False, False, "solo_bot",
        ))
        assert updates[0][2] == "画像を観察中…"
        assert "value" not in updates[0][4]
        assert updates[1][4]["value"] == ""
        assert any("星が見えます。" in m["content"] for m in updates[-1][0])
    finally:
        demo.close()


def test_workflow_dropdown_nokuru_quiz_available(studio_root: Path) -> None:
    _copy_nokuru_tree(studio_root)
    assert workflow_available_for_org(studio_root, "nokuru", "quiz") is True
    choices = workflow_dropdown_choices_for_org(studio_root, "nokuru")
    quiz_labels = [label for label, value in choices if value == "quiz"]
    assert quiz_labels == ["quiz"]


def test_stargazing_plan_defaults_web_search_on(studio_root: Path) -> None:
    workflows = studio_root / "workflows"
    workflows.mkdir()
    repo_workflows = Path(__file__).resolve().parents[2] / "workflows"
    (workflows / "stargazing_plan.json").write_text(
        (repo_workflows / "stargazing_plan.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (workflows / "discussion.json").write_text(
        (repo_workflows / "discussion.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    assert workflow_web_search_default(studio_root, "stargazing_plan") is True
    assert workflow_web_search_default(studio_root, "discussion") is False
    assert workflow_web_search_default(studio_root, None) is False


def test_renderer_step_done_includes_display_name() -> None:
    renderer = ChatEventRenderer()
    renderer.apply(
        EngineEvent(
            "step_start",
            {"talent_id": "solo_bot", "display_name": "ソロBot", "action": "reply"},
        )
    )
    renderer.apply(
        EngineEvent(
            "step_done",
            {
                "talent_id": "solo_bot",
                "display_name": "ソロBot",
                "assistant": "mock",
                "text": "hello",
                "elapsed": 0.0,
                "tokens": {"in": 0, "out": 0, "source": "none"},
                "cost": 0.0,
            },
        )
    )
    assert len(renderer.messages) == 1
    assert "ソロBot" in renderer.messages[0]["content"]
    assert "hello" in renderer.messages[0]["content"]


def test_renderer_puts_notice_before_active_bubble() -> None:
    renderer = ChatEventRenderer()
    renderer.apply(
        EngineEvent("step_start", {"talent_id": "solo_bot", "display_name": "ソロBot"})
    )
    renderer.apply(EngineEvent("notice", {"text": "ウェブ検索はこのプロバイダのメニューにない"}))
    renderer.apply(
        EngineEvent(
            "step_done",
            {
                "talent_id": "solo_bot",
                "display_name": "ソロBot",
                "text": "本日のニュースは…",
                "elapsed": 0.0,
                "tokens": {"in": 0, "out": 0, "source": "none"},
                "cost": 0.0,
            },
        )
    )
    assert "メニューにない" in renderer.messages[0]["content"]
    assert "本日のニュース" in renderer.messages[1]["content"]


def test_process_events_throttles_chunk_updates(studio_root: Path) -> None:
    from studio.web_ui import process_events

    def events():
        yield EngineEvent("step_start", {"talent_id": "a", "display_name": "A"})
        for _ in range(300):
            yield EngineEvent("chunk", {"talent_id": "a", "text": "x"})
        yield EngineEvent("step_done", {"talent_id": "a", "display_name": "A", "text": "x" * 300})

    session = WebSession(root=studio_root)
    updates = list(process_events(session, events()))

    assert len(updates) < 20
    assert updates[-1][1] == IDLE_STATUS
    assert any("x" * 300 in m["content"] for m in updates[-1][0])


def test_process_events_shows_receiving_before_response_completes(studio_root: Path) -> None:
    from studio.web_ui import process_events

    engine = SessionEngine(load_session_context("solo", studio_root))
    forwarded: list[str] = []
    engine.on_stream_chunk = lambda _talent, text: forwarded.append(text)
    original_callback = engine.on_stream_chunk
    release = threading.Event()

    def events():
        yield EngineEvent("step_start", {"talent_id": "a", "display_name": "A"})
        assert engine.on_stream_chunk is not None
        engine.on_stream_chunk("a", "partial")
        assert release.wait(5)
        yield EngineEvent("step_done", {"talent_id": "a", "display_name": "A", "text": "finished"})

    session = WebSession(root=studio_root, engine=engine, stream=True)
    updates = process_events(session, events())
    try:
        waiting = next(updates)
        assert "回答を待っています" in waiting[0][-1]["content"]
        assert "回答を待っています" in waiting[1]
        receiving = next(updates)
        assert "回答を受信中" in receiving[0][-1]["content"]
        assert "回答を受信中" in receiving[1]
        assert "partial" not in receiving[0][-1]["content"]
        release.set()
        remaining = list(updates)
    finally:
        release.set()
        updates.close()
    assert forwarded == ["partial"]
    assert engine.on_stream_chunk is original_callback
    assert "finished" in remaining[-1][0][-1]["content"]
    assert remaining[-1][1] == IDLE_STATUS


def test_process_events_does_not_claim_receiving_without_stream(studio_root: Path) -> None:
    from studio.web_ui import process_events

    engine = SessionEngine(load_session_context("solo", studio_root))
    session = WebSession(root=studio_root, engine=engine, stream=False)
    events = iter([
        EngineEvent("phase_start", {"phase_type": "parallel"}),
        EngineEvent("step_start", {"talent_id": "a", "display_name": "A"}),
        EngineEvent("step_done", {"talent_id": "a", "display_name": "A", "text": "finished"}),
    ])
    updates = list(process_events(session, events))
    assert "並列の回答を待っています" in updates[0][1]
    assert "回答を待っています" in updates[1][1]
    assert all("受信中" not in update[1] for update in updates)


def test_streaming_mock_reports_receiving_before_step_finishes(
    studio_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import studio.engine as engine_module

    original_invoke = engine_module.invoke_mock_step
    release = threading.Event()

    def delayed_invoke(*args, **kwargs):
        result = original_invoke(*args, **kwargs)
        assert release.wait(5)
        return result

    monkeypatch.setattr(engine_module, "invoke_mock_step", delayed_invoke)
    MockAssistant.reset()
    session = WebSession(root=studio_root)
    updates = handle_chat_submit(
        session, "hello", org_id="solo", workflow_value="", stream=True, temperature=0.7,
    )
    try:
        receiving = next(update for update in updates if "回答を受信中" in update[1])
        assert "回答を受信中" in receiving[0][-1]["content"]
        release.set()
        remaining = list(updates)
    finally:
        release.set()
        updates.close()
    assert remaining[-1][1] == IDLE_STATUS
    assert "回答を受信中" not in remaining[-1][0][-1]["content"]


def test_renderer_replaces_waiting_status_after_error() -> None:
    renderer = ChatEventRenderer()
    renderer.apply(EngineEvent("step_start", {"talent_id": "a", "display_name": "A"}))
    renderer.apply(EngineEvent("receiving", {"display_name": "A"}))
    renderer.apply(EngineEvent("step_error", {"talent_id": "a", "error": "failed"}))
    assert any("回答を取得できませんでした" in message["content"] for message in renderer.messages)
    assert all("回答を受信中" not in message["content"] for message in renderer.messages)


def test_renderer_streaming_chunks() -> None:
    renderer = ChatEventRenderer()
    renderer.apply(
        EngineEvent("step_start", {"talent_id": "a", "display_name": "A", "action": "x"})
    )
    renderer.apply(EngineEvent("chunk", {"talent_id": "a", "text": "hel"}))
    renderer.apply(EngineEvent("chunk", {"talent_id": "a", "text": "lo"}))
    renderer.apply(
        EngineEvent(
            "step_done",
            {
                "talent_id": "a",
                "display_name": "A",
                "assistant": "mock",
                "text": "hello",
                "elapsed": 0.1,
                "tokens": {"in": 1, "out": 2, "source": "none"},
                "cost": 0.0,
            },
        )
    )
    assert "hello" in renderer.messages[0]["content"]


def test_web_session_direct_chat_mock(studio_root: Path) -> None:
    MockAssistant.reset()
    session = WebSession(root=studio_root)
    updates = list(
        handle_chat_submit(
            session,
            "こんにちは",
            org_id="solo",
            workflow_value="",
            stream=False,
            temperature=0.7,
        )
    )
    assert updates
    messages, status, show_choice, _placeholder, clear_upload = updates[-1]
    assert any(m["role"] == "user" and "こんにちは" in m["content"] for m in messages)
    assert any(m["role"] == "assistant" for m in messages)
    assert show_choice is False
    assert status == IDLE_STATUS
    assert status != "実行中…"
    assert clear_upload is False
    assert session.engine is not None


def test_web_session_workflow_discussion(studio_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workflows_src = Path(__file__).resolve().parents[2] / "workflows"
    if workflows_src.is_dir():
        dest = studio_root / "workflows"
        dest.mkdir(exist_ok=True)
        for wf in workflows_src.glob("*.json"):
            (dest / wf.name).write_text(wf.read_text(encoding="utf-8"), encoding="utf-8")

    trio_src = Path(__file__).resolve().parents[2] / "organizations" / "trio"
    if trio_src.is_dir():
        import shutil

        shutil.copytree(trio_src, studio_root / "organizations" / "trio", dirs_exist_ok=True)
        talents_src = Path(__file__).resolve().parents[2] / "talents"
        for name in ("alpha.json", "beta.json", "gamma.json"):
            src = talents_src / name
            if src.exists():
                shutil.copy2(src, studio_root / "talents" / name)

    mapping = {
        "alpha": {"assistant": "mock"},
        "beta": {"assistant": "mock"},
        "gamma": {"assistant": "mock"},
    }
    (studio_root / "organizations" / "trio" / "model_mapping.json").write_text(
        __import__("json").dumps(mapping, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    MockAssistant.reset()
    session = WebSession(root=studio_root)
    updates = list(
        handle_chat_submit(
            session,
            "テスト議題",
            org_id="trio",
            workflow_value="discussion",
            stream=False,
            temperature=0.7,
        )
    )
    assert updates
    messages = updates[-1][0]
    assistant_msgs = [m for m in messages if m["role"] == "assistant"]
    assert len(assistant_msgs) >= 1


def test_collect_events_via_engine_matches_renderer(studio_root: Path) -> None:
    MockAssistant.reset()
    ctx = load_session_context("solo", studio_root)
    engine = SessionEngine(ctx)
    events = collect_events(engine, "ping", stream=False)
    renderer = ChatEventRenderer()
    renderer.add_user("ping")
    for event in events:
        renderer.apply(event)
    assert any("ping" in m["content"] for m in renderer.messages if m["role"] == "user")


def test_resolve_user_input_files_only(studio_root: Path) -> None:
    sample = studio_root / "sample.txt"
    sample.write_text("hello attachment", encoding="utf-8")
    prompt, display, context, names = resolve_user_input_with_attachments(
        "",
        [str(sample)],
        {},
    )
    assert prompt == FILE_ONLY_DEFAULT
    assert FILE_ONLY_DEFAULT in display
    assert "sample.txt" in display
    assert "hello attachment" in context
    assert names == ["sample.txt"]


def test_resolve_user_input_rejects_missing_file(studio_root: Path) -> None:
    from studio.validation import StudioValidationError

    with pytest.raises(StudioValidationError):
        resolve_user_input_with_attachments(
            "hi",
            [str(studio_root / "missing.txt")],
            {},
        )


def test_build_rag_ui_state_reflects_config(studio_root: Path) -> None:
    import json

    studio_root.joinpath("studio_config.json").write_text(
        json.dumps({"user_context": {"rag": {"enabled": True}}}),
        encoding="utf-8",
    )
    state = build_rag_ui_state(studio_root)
    assert state.available
    assert state.default_rag is True
    assert "プレビュー" in state.corpus_preview or state.corpus_preview == ""

    studio_root.joinpath("studio_config.json").write_text(
        json.dumps({"user_context": {"rag": {"enabled": False}}}),
        encoding="utf-8",
    )
    state = build_rag_ui_state(studio_root)
    assert not state.available
    assert state.default_rag is False
    assert "enabled" in state.panel_md
    import json

    uc_dir = studio_root / "user_context"
    corpus = uc_dir / "corpus"
    corpus.mkdir(parents=True, exist_ok=True)
    (uc_dir / "my_context.md").write_text("ctx\n", encoding="utf-8")
    (corpus / "notes.md").write_text("## rag\n\nloader parity keyword\n", encoding="utf-8")
    studio_root.joinpath("studio_config.json").write_text(
        json.dumps(
            {
                "user_context": {
                    "enabled": True,
                    "rag": {"enabled": True, "top_k": 3},
                }
            }
        ),
        encoding="utf-8",
    )

    from studio.user_context_rag import reindex_corpus

    config = json.loads((studio_root / "studio_config.json").read_text(encoding="utf-8"))
    reindex_corpus(studio_root, config)

    MockAssistant.reset()
    session = WebSession(root=studio_root)
    list(
        handle_chat_submit(
            session,
            "loader parity",
            org_id="solo",
            workflow_value="",
            stream=False,
            temperature=0.7,
            user_context=True,
            user_context_rag=True,
        )
    )
    assert session.engine is not None
    assert session.engine.state is not None
    assert session.engine.state.user_context_rag_enabled
    assert session.engine.state.last_context_chunks
    preview = last_rag_injection_preview(session)
    assert "loader" in preview or "parity" in preview


def test_web_session_user_context_rag_off(studio_root: Path) -> None:
    import json

    uc_dir = studio_root / "user_context"
    corpus = uc_dir / "corpus"
    corpus.mkdir(parents=True, exist_ok=True)
    (corpus / "notes.md").write_text("## rag\n\nkeyword\n", encoding="utf-8")
    studio_root.joinpath("studio_config.json").write_text(
        json.dumps({"user_context": {"enabled": True, "rag": {"enabled": True}}}),
        encoding="utf-8",
    )

    from studio.user_context_rag import reindex_corpus

    config = json.loads((studio_root / "studio_config.json").read_text(encoding="utf-8"))
    reindex_corpus(studio_root, config)

    MockAssistant.reset()
    session = WebSession(root=studio_root)
    list(
        handle_chat_submit(
            session,
            "keyword",
            org_id="solo",
            workflow_value="",
            stream=False,
            temperature=0.7,
            user_context=True,
            user_context_rag=False,
        )
    )
    assert session.engine is not None
    assert session.engine.state is not None
    assert not session.engine.state.last_context_chunks
    MockAssistant.reset()
    sample = studio_root / "note.md"
    sample.write_text("# Title\nbody", encoding="utf-8")
    session = WebSession(root=studio_root)
    updates = list(
        handle_chat_submit(
            session,
            "",
            org_id="solo",
            workflow_value="",
            stream=False,
            temperature=0.7,
            files=[str(sample)],
            upload_limits={},
        )
    )
    assert updates
    first = updates[0]
    assert first[4] is True
    messages = updates[-1][0]
    assert any(
        m["role"] == "user"
        and FILE_ONLY_DEFAULT in m["content"]
        and "note.md" in m["content"]
        for m in messages
    )


def test_image_observer_sends_image_to_selected_model(studio_root: Path, tmp_path: Path, monkeypatch) -> None:
    import base64
    from types import SimpleNamespace

    from PIL import Image
    from studio.image_input import describe_images

    path = tmp_path / "sky.png"
    Image.new("RGB", (2, 2), "blue").save(path)
    ctx = load_session_context("solo", studio_root)
    ctx.model_mapping["solo_bot"] = {"assistant": "vision", "model": "vision-model"}
    ctx.assistants["vision"] = {"class": "Vision"}
    calls = []

    class FakeModel:
        def invoke(self, messages):
            calls.append(messages)
            return SimpleNamespace(content="星が見えます。")

    monkeypatch.setattr("studio.image_input.build_llm", lambda *args: FakeModel())
    assert describe_images(ctx, "solo_bot", [path], "何ですか？") == "星が見えます。"
    blocks = calls[0][0].content
    assert "何ですか？" in blocks[0]["text"]
    prefix, data = blocks[1]["image_url"]["url"].split(",", 1)
    assert prefix == "data:image/png;base64"
    assert base64.b64decode(data) == path.read_bytes()


def test_image_submission_shares_description_and_logs_no_image(studio_root: Path, tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "sky.png"
    path.write_bytes(b"image is supplied to observer")
    monkeypatch.setattr("studio.web_ui.describe_images", lambda *_args: "星が見えます。")
    session = WebSession(root=studio_root)
    updates = list(handle_chat_submit(
        session, "何ですか？", org_id="solo", workflow_value="", stream=False, temperature=0.7,
        files=[str(path)], image_observer="solo_bot",
    ))
    assert updates[0][1] == "画像を観察中…"
    assert any("星が見えます。" in message["content"] for message in updates[-1][0])
    assert session.engine is not None and session.engine.state is not None
    assert session.engine.state.logger is not None
    log = (studio_root / "sessions" / f"{session.engine.state.logger.session_id}.jsonl").read_text(encoding="utf-8")
    assert "星が見えます。" in log
    assert "image is supplied to observer" not in log
    history = session.engine.state.histories.for_talent("solo_bot").get_messages()
    assert any("星が見えます。" in str(message.content) for message in history)


def test_image_description_reaches_all_meeting_participants(studio_root: Path, tmp_path: Path, monkeypatch) -> None:
    _copy_nokuru_tree(studio_root)
    path = tmp_path / "sky.png"
    path.write_bytes(b"image")
    monkeypatch.setattr("studio.web_ui.describe_images", lambda *_args: "星が見えます。")
    session = WebSession(root=studio_root)
    list(handle_chat_submit(
        session, "何ですか？", org_id="nokuru", workflow_value="", stream=False, temperature=0.7,
        files=[str(path)], image_observer="hinata",
    ))
    assert session.engine is not None and session.engine.state is not None
    for talent_id in ("hinata", "satsuki", "kaede", "yuki"):
        history = session.engine.state.histories.for_talent(talent_id).get_messages()
        assert any("星が見えます。" in str(message.content) for message in history)


def test_image_submission_rejects_missing_observer_or_invalid_image(studio_root: Path, tmp_path: Path) -> None:
    path = tmp_path / "bad.png"
    path.write_bytes(b"not an image")
    session = WebSession(root=studio_root)
    updates = list(handle_chat_submit(
        session, "質問", org_id="solo", workflow_value="", stream=False, temperature=0.7, files=[str(path)],
    ))
    assert "観察役を選んで" in updates[-1][1]
    assert session.engine is None

    from studio.image_input import ImageInputError, read_image
    with pytest.raises(ImageInputError, match="画像を読み込めません"):
        read_image(path)

    updates = list(handle_chat_submit(
        session, "質問", org_id="solo", workflow_value="", stream=False, temperature=0.7,
        files=[str(path), str(path)], upload_limits={"max_files": 1}, image_observer="solo_bot",
    ))
    assert "上限" in updates[-1][1]
    assert session.engine is None


def test_image_observer_rejects_mock_participant(studio_root: Path, tmp_path: Path) -> None:
    from studio.image_input import ImageInputError, describe_images

    ctx = load_session_context("solo", studio_root)
    with pytest.raises(ImageInputError, match="AI 参加者を選んで"):
        describe_images(ctx, "solo_bot", [tmp_path / "sky.png"], "質問")


@pytest.mark.parametrize("model", ["openai/gpt-oss-120b", "openai/gpt-oss-20b"])
def test_groq_text_only_models_cannot_be_image_observers(studio_root: Path, tmp_path: Path, model: str) -> None:
    from studio.image_input import ImageInputError, describe_images, image_observer_choices

    ctx = load_session_context("solo", studio_root)
    ctx.model_mapping["solo_bot"] = {"assistant": "Groq", "model": model}
    ctx.assistants["Groq"] = {"module": "langchain_groq", "class": "ChatGroq"}
    assert image_observer_choices(ctx) == []
    with pytest.raises(ImageInputError, match="画像入力に対応していません"):
        describe_images(ctx, "solo_bot", [tmp_path / "sky.png"], "質問")


def test_groq_image_model_remains_available_as_observer(studio_root: Path) -> None:
    from studio.image_input import image_observer_choices

    ctx = load_session_context("solo", studio_root)
    ctx.model_mapping["solo_bot"] = {"assistant": "Groq", "model": "qwen/qwen3.8-27b"}
    ctx.assistants["Groq"] = {"module": "langchain_groq", "class": "ChatGroq"}
    assert [value for _, value in image_observer_choices(ctx)] == ["solo_bot"]


def test_image_observer_failure_does_not_run_meeting(studio_root: Path, tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "sky.png"
    path.write_bytes(b"image")

    def fail(*_args):
        raise RuntimeError("secret image payload")

    monkeypatch.setattr("studio.web_ui.describe_images", fail)
    session = WebSession(root=studio_root)
    updates = list(handle_chat_submit(
        session, "質問", org_id="solo", workflow_value="", stream=False, temperature=0.7,
        files=[str(path)], image_observer="solo_bot",
    ))
    assert "画像の観察に失敗" in updates[-1][1]
    assert "secret image payload" not in updates[-1][1]
    assert session.engine is None


def test_capture_hides_selects_attaches_then_restores(monkeypatch) -> None:
    import io
    import subprocess

    from PIL import Image
    from studio import local_capture

    marker = "MRS-CAPTURE-" + "a" * 32
    title = f"{marker} - Browser"
    output = io.BytesIO()
    Image.new("RGB", (4, 3), "red").save(output, "PNG")
    events = []
    cancelled = False

    def run(command, **_kwargs):
        events.append(command[:])
        if command[:3] == ["wlrctl", "toplevel", "list"]:
            return subprocess.CompletedProcess(command, 0, f"browser: {title}\n", "")
        if command[0] == "wlrctl":
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[0] == "slurp":
            return subprocess.CompletedProcess(
                command, int(cancelled), "" if cancelled else "-4,5 4x3\n",
                "selection cancelled\n" if cancelled else "",
            )
        assert command == ["grim", "-g", "-4,5 4x3", "-"]
        return subprocess.CompletedProcess(command, 0, output.getvalue(), b"")

    monkeypatch.setattr(local_capture.subprocess, "run", run)
    with local_capture.capture_local_region(marker) as data:
        assert data == output.getvalue()
        events.append(["attach"])
    actions = [item[2] if item[0] == "wlrctl" else item[0] for item in events]
    assert actions == ["list", "find", "minimize", "find", "slurp", "grim", "attach", "focus", "find"]

    events.clear()
    cancelled = True
    with pytest.raises(local_capture.CaptureCancelled):
        with local_capture.capture_local_region(marker):
            pytest.fail("キャンセル後に添付しない")
    assert [item[2] if item[0] == "wlrctl" else item[0] for item in events][-3:] == ["slurp", "focus", "find"]

    events.clear()
    cancelled = False
    with pytest.raises(OSError, match="cache"):
        with local_capture.capture_local_region(marker):
            raise OSError("cache")
    assert [item[2] if item[0] == "wlrctl" else item[0] for item in events][-2:] == ["focus", "find"]


def test_capture_rejects_nonlocal_requests() -> None:
    from types import SimpleNamespace
    import MultiRoleStudioWeb as web

    def request(client, origin, host):
        return SimpleNamespace(client=SimpleNamespace(host=client), headers={"origin": origin, "host": host})

    assert web._local_capture_request_allowed(request("127.0.0.1", "http://127.0.0.1:7862", "127.0.0.1:7862"))
    assert not web._local_capture_request_allowed(request("192.0.2.1", "http://127.0.0.1:7862", "127.0.0.1:7862"))
    assert not web._local_capture_request_allowed(request("127.0.0.1", "https://example.com", "127.0.0.1:7862"))
    assert not web._local_capture_request_allowed(request("127.0.0.1", "", "127.0.0.1:7862"))


@pytest.mark.parametrize(
    ("args", "environment_host", "enabled"),
    [
        ([], None, True),
        (["--host", "0.0.0.0"], None, False),
        (["--share"], None, False),
        ([], "0.0.0.0", False),
    ],
)
def test_capture_enabled_only_for_local_server(monkeypatch, args, environment_host, enabled) -> None:
    import builtins
    import sys
    import MultiRoleStudioWeb as web

    calls = {}

    class Demo:
        app = object()

        def launch(self, **kwargs):
            calls["server_host"] = kwargs["server_name"]

        def close(self):
            pass

    def build(*_args, **kwargs):
        calls["enabled"] = kwargs["local_screen_capture"]
        return Demo()

    monkeypatch.setattr(sys, "argv", ["MultiRoleStudioWeb.py", "--no-browser", *args])
    if environment_host is None:
        monkeypatch.delenv("GRADIO_SERVER_NAME", raising=False)
    else:
        monkeypatch.setenv("GRADIO_SERVER_NAME", environment_host)
    monkeypatch.setattr(web, "build_ui", build)
    monkeypatch.setattr(web, "expand_engine_spec", lambda *_args: "http://127.0.0.1:50021")
    monkeypatch.setattr(web, "use_japanese_html_template", lambda: None)
    monkeypatch.setattr(web, "suppress_connection_reset_log", lambda: None)
    monkeypatch.setattr(web, "mount_timeline_route", lambda *_args: None)
    monkeypatch.setattr(builtins, "input", lambda: "q")
    web.main()
    assert calls["enabled"] is enabled
    assert calls["server_host"] == (environment_host or ("0.0.0.0" if "--host" in args else "127.0.0.1"))


def test_call_timeline_available_while_browser_open_blocks(studio_root: Path, monkeypatch) -> None:
    import builtins
    import json
    import socket
    import sys
    import threading
    from urllib.request import urlopen

    import MultiRoleStudioWeb as web

    class Monitor:
        def start(self): pass
        def states(self): return []

    sessions = studio_root / "sessions"
    parent = sessions / "audio" / "parent"
    child = sessions / "audio" / "child"
    parent.mkdir(parents=True)
    child.mkdir()
    (sessions / "parent.jsonl").write_text(json.dumps({
        "type": "secretary_handoff", "operation": "call", "child_session_id": "child",
    }) + "\n", encoding="utf-8")
    (sessions / "child.jsonl").write_text(
        json.dumps({"type": "session_meta", "talents": {}}) + "\n", encoding="utf-8",
    )
    for folder, start in ((parent, 1), (child, 2)):
        (folder / "timeline_meta.json").write_text(json.dumps({"started_at": start}), encoding="utf-8")
        (folder / "timeline.jsonl").write_text(
            json.dumps({"kind": "step_start", "t": 0, "talent_id": folder.name}) + "\n", encoding="utf-8",
        )

    browser_started = threading.Event()
    release_browser = threading.Event()

    def open_browser(_url):
        browser_started.set()
        return release_browser.wait(15)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    def quit_after_check():
        try:
            assert browser_started.wait(10)
            with urlopen(f"http://127.0.0.1:{port}/studio/audio/parent/timeline.jsonl", timeout=5) as response:
                events = [json.loads(line) for line in response.read().splitlines()]
            assert any(event.get("call_session_id") == "child" for event in events)
            return "q"
        finally:
            release_browser.set()

    monkeypatch.setattr(sys, "argv", ["MultiRoleStudioWeb.py", "--root", str(studio_root), "--port", str(port)])
    monkeypatch.setattr(web, "engine_monitor", lambda _urls: Monitor())
    monkeypatch.setattr(web, "expand_engine_spec", lambda *_args: "http://127.0.0.1:50021")
    monkeypatch.setattr(web, "use_japanese_html_template", lambda: None)
    monkeypatch.setattr(web.webbrowser, "open", open_browser)
    monkeypatch.setattr(builtins, "input", quit_after_check)
    web.main()


def test_capture_button_adds_image_without_replacing_files(studio_root: Path, monkeypatch) -> None:
    from contextlib import contextmanager
    import io
    import os
    import socket

    from PIL import Image
    from playwright.sync_api import expect, sync_playwright
    import MultiRoleStudioWeb as web

    class Monitor:
        def start(self): pass
        def states(self): return []

    image = io.BytesIO()
    Image.new("RGB", (4, 3), "red").save(image, "PNG")
    events = []

    @contextmanager
    def capture(marker):
        events.append(("hide", marker))
        yield image.getvalue()
        events.append(("restore", marker))

    accepted = False

    def submit(*_args, **_kwargs):
        yield [], "送信完了" if accepted else "送信できません", False, "", accepted

    monkeypatch.setattr(web, "engine_monitor", lambda _urls: Monitor())
    monkeypatch.setattr(web, "capture_local_region", capture)
    monkeypatch.setattr(web, "handle_chat_submit", submit)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    demo = web.build_ui(studio_root, cli_org="solo", local_screen_capture=True)
    try:
        demo.launch(server_name="127.0.0.1", server_port=port, prevent_thread_lock=True, quiet=True,
                    css=web.STUDIO_WEB_CSS, head=web.STUDIO_HEAD)
        with sync_playwright() as playwright:
            chromium = Path(playwright.chromium.executable_path)
            edge = Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
            if not chromium.is_file() and not edge.is_file():
                pytest.skip("Playwright Chromium または Microsoft Edge がインストールされていません")
            browser = playwright.chromium.launch(headless=True, **({} if chromium.is_file() else {"channel": "msedge"}))
            try:
                page = browser.new_page()
                page.add_init_script("Object.defineProperty(navigator, 'userAgentData', {value: {platform: 'Linux'}})")
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                button = page.get_by_role("button", name="画面を撮影")
                button.wait_for(timeout=15000)
                assert page.get_by_role("button", name="画像を貼り付け").is_hidden()
                observer = page.get_by_text("画像の観察役（画像入力対応モデルを選択）", exact=True)
                assert observer.is_hidden()
                title = page.title()
                note = studio_root / "note.txt"
                note.write_text("添付メモ", encoding="utf-8")
                page.locator('#studio-upload-files input[type="file"]').set_input_files(str(note))
                page.get_by_text("note.txt").wait_for(timeout=15000)
                assert observer.is_hidden()
                button.click()
                page.locator('#studio-upload-files [aria-label="window-capture.png"]').wait_for(timeout=15000)
                observer.wait_for(state="visible", timeout=15000)
                page.wait_for_function("(title) => document.title === title", arg=title, timeout=5000)
                assert page.locator('#studio-upload-files [aria-label="note.txt"]').is_visible()
                assert [event[0] for event in events] == ["hide", "restore"]
                assert events[0][1] == events[1][1]
                assert events[0][1].startswith("MRS-CAPTURE-")
                page.locator('#studio-upload-files button[aria-label="クリア"]').click()
                observer.wait_for(state="hidden", timeout=15000)

                photo = studio_root / "photo.JPG"
                Image.new("RGB", (4, 3), "red").save(photo, "JPEG")
                page.locator('#studio-upload-files input[type="file"]').set_input_files([str(note), str(photo)])
                observer.wait_for(state="visible", timeout=15000)
                page.get_by_role("button", name="送信", exact=True).click()
                expect(page.get_by_label("状態")).to_have_value("送信できません", timeout=15000)
                assert observer.is_visible()
                accepted = True
                page.get_by_role("button", name="送信", exact=True).click()
                observer.wait_for(state="hidden", timeout=15000)
                assert page.locator('#studio-upload-files [aria-label="photo.JPG"]').count() == 0
            finally:
                browser.close()
    finally:
        demo.close()


def test_paste_image_in_message_adds_attachment(studio_root: Path, monkeypatch) -> None:
    import base64
    import io
    import os
    import socket

    from PIL import Image
    from playwright.sync_api import expect, sync_playwright
    import MultiRoleStudioWeb as web

    class Monitor:
        def start(self): pass
        def states(self): return []

    monkeypatch.setattr(web, "engine_monitor", lambda _urls: Monitor())
    image = io.BytesIO()
    Image.new("RGB", (4, 3), "red").save(image, "PNG")
    png = base64.b64encode(image.getvalue()).decode("ascii")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    demo = web.build_ui(studio_root, cli_org="solo")
    try:
        demo.launch(server_name="127.0.0.1", server_port=port, prevent_thread_lock=True, quiet=True,
                    css=web.STUDIO_WEB_CSS, head=web.STUDIO_HEAD)
        with sync_playwright() as playwright:
            chromium = Path(playwright.chromium.executable_path)
            edge = Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
            if not chromium.is_file() and not edge.is_file():
                pytest.skip("Playwright Chromium または Microsoft Edge がインストールされていません")
            browser = playwright.chromium.launch(headless=True, **({} if chromium.is_file() else {"channel": "msedge"}))
            try:
                page = browser.new_page()
                page.add_init_script("Object.defineProperty(navigator, 'userAgentData', {value: {platform: 'Windows'}})")
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                message = page.get_by_label("メッセージ", exact=True)
                message.wait_for(timeout=15000)
                paste_button = page.get_by_role("button", name="画像を貼り付け")
                expect(paste_button).to_be_visible()
                assert page.get_by_role("button", name="画面を撮影").is_hidden()
                note = studio_root / "note.txt"
                note.write_text("添付メモ", encoding="utf-8")
                page.locator('#studio-upload-files input[type="file"]').set_input_files(str(note))
                page.locator('#studio-upload-files [aria-label="note.txt"]').wait_for(timeout=15000)
                page.wait_for_timeout(1000)
                observer = page.get_by_text("画像の観察役（画像入力対応モデルを選択）", exact=True)
                assert observer.is_hidden()
                paste_image = """(element, png) => {
                    const data = new DataTransfer();
                    const bytes = Uint8Array.from(atob(png), c => c.charCodeAt(0));
                    data.items.add(new File([bytes], 'image.png', {type: 'image/png'}));
                    const event = new ClipboardEvent('paste', {clipboardData: data, bubbles: true, cancelable: true});
                    element.dispatchEvent(event);
                    return event.defaultPrevented;
                }"""
                assert message.evaluate(paste_image, png)
                page.locator('#studio-upload-files [aria-label^="clipboard-"]').wait_for(timeout=15000)
                observer.wait_for(state="visible", timeout=15000)
                assert page.locator('#studio-upload-files [aria-label="note.txt"]').is_visible()
                assert page.locator('#studio-upload-files [aria-label^="clipboard-"]').count() == 1
                page.wait_for_timeout(1000)
                page.evaluate("""png => {
                    const descriptor = Object.getOwnPropertyDescriptor(ClipboardEvent.prototype, 'clipboardData');
                    window.__restoreClipboardData = () =>
                        Object.defineProperty(ClipboardEvent.prototype, 'clipboardData', descriptor);
                    Object.defineProperty(ClipboardEvent.prototype, 'clipboardData', {
                        configurable: true,
                        get() {
                            const data = new DataTransfer();
                            const bytes = Uint8Array.from(atob(png), c => c.charCodeAt(0));
                            data.items.add(new File([bytes], 'image.png', {type: 'image/png'}));
                            return data;
                        },
                    });
                }""", png)
                choosers = []
                page.on("filechooser", lambda chooser: choosers.append(chooser))
                message.click()
                page.keyboard.press("Control+V")
                expect(page.locator('#studio-upload-files [aria-label^="clipboard-"]')).to_have_count(2, timeout=15000)
                page.evaluate("window.__restoreClipboardData()")
                assert not choosers
                page.wait_for_timeout(1000)
                page.evaluate("""png => {
                    const bytes = Uint8Array.from(atob(png), c => c.charCodeAt(0));
                    const image = new Blob([bytes], {type: 'image/png'});
                    window.clipboardReadCount = 0;
                    Object.defineProperty(navigator.clipboard, 'read', {
                        configurable: true,
                        writable: true,
                        value: async () => {
                            window.clipboardReadCount++;
                            return new Promise(resolve => {
                                window.completeClipboardRead = () =>
                                    resolve([{types: ['image/png'], getType: async () => image}]);
                            });
                        },
                    });
                }""", png)
                assert page.evaluate("window.clipboardReadCount") == 0
                paste_button.evaluate("button => button.addEventListener('click', event => event.stopPropagation())")
                paste_button.click()
                expect(page.locator("#studio-clipboard-feedback")).to_contain_text("読み取り中")
                expect(paste_button).to_be_disabled()
                page.evaluate("window.completeClipboardRead()")
                expect(page.locator('#studio-upload-files [aria-label^="clipboard-"]')).to_have_count(3, timeout=15000)
                assert page.evaluate("window.clipboardReadCount") == 1
                expect(paste_button).to_be_enabled()
                assert page.locator('#studio-upload-files [aria-label="note.txt"]').is_visible()
                assert not choosers
                page.evaluate("""() => {
                    navigator.clipboard.read = async () => { throw new DOMException('Denied', 'NotAllowedError'); };
                }""")
                paste_button.click()
                expect(page.locator("#studio-clipboard-feedback")).to_contain_text("ブラウザーの許可")
                page.evaluate("navigator.clipboard.read = async () => []")
                paste_button.click()
                expect(page.locator("#studio-clipboard-feedback")).to_contain_text("画像がありません")
                page.evaluate("""() => {
                    navigator.clipboard.read = () => new Promise(() => {});
                    const original = window.setTimeout;
                    window.setTimeout = (fn, delay, ...args) =>
                        original(fn, delay === 30000 ? 50 : delay, ...args);
                }""")
                paste_button.click()
                expect(page.locator("#studio-clipboard-feedback")).to_contain_text("タイムアウト")
                expect(paste_button).to_be_enabled()
                assert page.locator('#studio-upload-files [aria-label^="clipboard-"]').count() == 3
                assert not message.evaluate("""element => {
                    const data = new DataTransfer();
                    data.setData('text/plain', 'hello');
                    const event = new ClipboardEvent('paste', {clipboardData: data, bubbles: true, cancelable: true});
                    element.dispatchEvent(event);
                    return event.defaultPrevented;
                }""")
                linux_page = browser.new_page()
                try:
                    linux_page.add_init_script(
                        "Object.defineProperty(navigator, 'userAgentData', {value: {platform: 'Linux'}})"
                    )
                    linux_page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                    expect(linux_page.get_by_role("button", name="画面を撮影")).to_be_visible(timeout=15000)
                    assert linux_page.get_by_role("button", name="画像を貼り付け").is_hidden()
                finally:
                    linux_page.close()
            finally:
                browser.close()
    finally:
        demo.close()


def test_resume_branch_preserves_user_context_rag(studio_root: Path) -> None:
    import json

    studio_root.joinpath("studio_config.json").write_text(
        json.dumps({"user_context": {"enabled": True, "rag": {"enabled": True}}}),
        encoding="utf-8",
    )

    MockAssistant.reset()
    ctx = load_session_context("solo", studio_root)
    engine = SessionEngine(ctx)
    collect_events(engine, "first turn", stream=False)
    parent_id = engine.state.logger.session_id

    from studio.session_resume import load_resumed_session

    resumed = load_resumed_session(studio_root, parent_id)

    session = WebSession(root=studio_root)
    session.resume_branch(
        resumed,
        ctx,
        stream=False,
        temperature=0.7,
        user_context=True,
        user_context_rag=True,
    )
    assert session.engine.state.user_context_rag_enabled is True

    collect_events(session.engine, "branch turn", stream=False)
    child_id = session.engine.state.logger.session_id
    child_meta = json.loads(
        (studio_root / "sessions" / f"{child_id}.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()[0]
    )
    assert child_meta["generation"]["user_context_rag"] is True

    session2 = WebSession(root=studio_root)
    session2.resume_branch(
        resumed,
        ctx,
        stream=False,
        temperature=0.7,
        user_context=True,
        user_context_rag=False,
    )
    assert session2.engine.state.user_context_rag_enabled is False


def test_ui_settings_are_recorded_and_restored(studio_root: Path, monkeypatch) -> None:
    from studio.session_resume import load_resumed_session
    from studio.web_ui import apply_session_resume

    settings = {
        "stream": False, "user_context": False, "user_context_rag": False,
        "web_search": False, "voice": False, "timing": True, "merge": False,
    }
    session = WebSession(root=studio_root, ui_settings=settings.copy())
    MockAssistant.reset()
    list(handle_chat_submit(
        session, "hello", org_id="solo", workflow_value="", stream=False, temperature=0.7,
        user_context=False, user_context_rag=False,
    ))
    logger = session.engine.state.logger
    session.ui_settings["web_search"] = True
    session.ui_settings["merge"] = True
    session.save_ui_settings()
    session.save_ui_settings()
    records = [json.loads(line) for line in logger.log_path.read_text(encoding="utf-8").splitlines()]
    saved = [record["settings"] for record in records if record["type"] == "ui_settings"]
    assert saved == [settings, session.ui_settings]
    assert load_resumed_session(studio_root, logger.session_id).ui_settings == session.ui_settings

    monkeypatch.setattr("studio.web_ui.missing_audio_files", lambda *_args: [])
    restored = WebSession(root=studio_root)
    result = apply_session_resume(
        restored, logger.session_id, stream=True, temperature=0.7,
        ui_settings={key: not value for key, value in session.ui_settings.items()},
    )
    assert restored.ui_settings == session.ui_settings
    assert restored.stream is False
    assert restored.user_context is False
    assert "保存されていない設定" not in result[2]


def test_settings_changed_at_session_start_are_recorded(studio_root: Path) -> None:
    settings = {"stream": False, "voice": False}
    session = WebSession(root=studio_root, ui_settings=settings.copy())
    MockAssistant.reset()
    updates = handle_chat_submit(
        session, "hello", org_id="solo", workflow_value="", stream=False, temperature=0.7,
    )
    next(updates)
    next(updates)
    assert session.engine is not None and session.engine.state is not None
    assert not session.engine.state.started
    session.ui_settings["voice"] = True
    list(updates)
    assert session.engine.state.logger is not None
    records = [
        json.loads(line)
        for line in session.engine.state.logger.log_path.read_text(encoding="utf-8").splitlines()
    ]
    assert [record["settings"] for record in records if record["type"] == "ui_settings"] == [
        settings, {"stream": False, "voice": True},
    ]


def test_resume_preserves_and_reports_unrecorded_settings(studio_root: Path, monkeypatch) -> None:
    from studio.web_ui import apply_session_resume

    MockAssistant.reset()
    engine = SessionEngine(load_session_context("solo", studio_root))
    collect_events(engine, "hello", stream=False)
    monkeypatch.setattr("studio.web_ui.missing_audio_files", lambda *_args: [])
    current = {
        "stream": True, "user_context": True, "user_context_rag": True,
        "web_search": True, "voice": True, "timing": False, "merge": True,
    }
    restored = WebSession(root=studio_root)
    result = apply_session_resume(
        restored, engine.state.logger.session_id, stream=True, temperature=0.7, ui_settings=current,
    )
    assert restored.ui_settings["stream"] is False
    assert restored.ui_settings["web_search"] is True
    assert restored.ui_settings["voice"] is True
    assert restored.ui_settings["timing"] is False
    assert "ウェブ検索" in result[2] and "読み上げ" in result[2]


def test_resume_infers_voice_only_when_not_saved(studio_root: Path, monkeypatch) -> None:
    from studio.web_ui import apply_session_resume

    MockAssistant.reset()
    engine = SessionEngine(load_session_context("solo", studio_root))
    collect_events(engine, "hello", stream=False)
    logger = engine.state.logger
    audio_dir = studio_root / "sessions" / "audio" / logger.session_id
    audio_dir.mkdir(parents=True)
    timeline = audio_dir / "timeline.jsonl"
    monkeypatch.setattr("studio.web_ui.missing_audio_files", lambda *_args: [])
    current = {
        "stream": True, "user_context": True, "user_context_rag": True,
        "web_search": False, "voice": False, "timing": True, "merge": False,
    }

    restored = WebSession(root=studio_root)
    timeline.write_text('{"kind":"utterance","file":"01.wav"}\n', encoding="utf-8")
    result = apply_session_resume(restored, logger.session_id, stream=True, temperature=0.7, ui_settings=current)
    assert restored.ui_settings["voice"] is False
    assert "音声記録から ON と推定" not in result[2]
    timeline.unlink()
    (audio_dir / "01.wav").write_bytes(b"audio")
    result = apply_session_resume(restored, logger.session_id, stream=True, temperature=0.7, ui_settings=current)
    assert restored.ui_settings["voice"] is False

    timeline.write_text('{"kind":"utterance","file":"01.wav"}\n', encoding="utf-8")
    result = apply_session_resume(restored, logger.session_id, stream=True, temperature=0.7, ui_settings=current)
    assert restored.ui_settings["voice"] is True
    assert "音声記録から ON と推定" in result[2]
    assert "最後の設定は不明" in result[2]
    assert "音声記録から ON と推定" in result[-1]

    logger.log_ui_settings({"voice": False})
    current["voice"] = True
    result = apply_session_resume(restored, logger.session_id, stream=True, temperature=0.7, ui_settings=current)
    assert restored.ui_settings["voice"] is False
    assert "音声記録から ON と推定" not in result[2]


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("recorded", [False, True])
def test_session_regeneration_shows_live_timeline(studio_root: Path, monkeypatch, force: bool, recorded: bool) -> None:
    import io
    import socket
    import threading
    import wave
    from playwright.sync_api import sync_playwright
    import MultiRoleStudioWeb as web
    from studio import voice

    session_id = "20261205_123456"
    session_dir = studio_root / "sessions"
    audio = session_dir / "audio" / session_id
    audio.mkdir(parents=True)
    records = [
        {"type": "session_meta", "organization": "solo", "talents": {"solo_bot": "話者"}},
        {"type": "user_input", "text": "質問"},
        {"type": "step", "talent_id": "solo_bot", "text": "回答"},
    ]
    events = [
        {"kind": "turn_start", "t": 0, "turn": 1},
        {"kind": "step_start", "t": 1, "turn": 1, "talent_id": "solo_bot"},
        {"kind": "step_done", "t": 2, "turn": 1, "talent_id": "solo_bot"},
        {"kind": "utterance_text", "t": 2, "turn": 1, "file": "01_solo_bot.wav",
         "talent_id": "solo_bot", "text": "回答"},
        {"kind": "end", "t": 3},
    ]
    session_log = session_dir / f"{session_id}.jsonl"
    session_log.write_text("\n".join(json.dumps(r) for r in records), encoding="utf-8")
    original_log = session_log.read_bytes()
    if recorded:
        (audio / "timeline.jsonl").write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")
    (studio_root / "organizations" / "solo" / "voice_mapping.json").write_text(
        json.dumps({"solo_bot": {"speaker": 1}}), encoding="utf-8"
    )
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setparams((1, 2, 10, 0, "NONE", "not compressed"))
        wav.writeframes(b"\x01\x00" * 4)
    if force:
        wav_dir = audio if recorded else audio / "reconstructed"
        wav_dir.mkdir(exist_ok=True)
        (wav_dir / "u01_user.wav").write_bytes(buffer.getvalue())
        (wav_dir / "01_solo_bot.wav").write_bytes(buffer.getvalue())
    entered, release = threading.Event(), threading.Event()

    def synthesize(*_args):
        entered.set()
        assert release.wait(40)
        return buffer.getvalue()

    class Monitor:
        def start(self): pass
        def states(self): return []

    monkeypatch.setattr(web, "engine_monitor", lambda _urls: Monitor())
    monkeypatch.setattr(voice, "engine_available", lambda url: url == "http://voice.test:50021")
    monkeypatch.setattr(voice, "synthesize", synthesize)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    demo = web.build_ui(
        studio_root,
        cli_org="solo",
        voicevox_url="http://voice.test:50021,http://disabled.test:50021",
    )
    try:
        demo.launch(server_name="127.0.0.1", server_port=port, prevent_thread_lock=True, quiet=True,
                    css=web.STUDIO_WEB_CSS, head=web.STUDIO_HEAD, allowed_paths=[str(session_dir / "audio")])
        web.mount_timeline_route(demo.app, studio_root)
        with sync_playwright() as playwright:
            executable = Path(playwright.chromium.executable_path)
            if not executable.is_file():
                executable = Path("/usr/bin/chromium")
            if not executable.is_file():
                pytest.skip("Chromium がインストールされていません")
            browser = playwright.chromium.launch(headless=True, executable_path=str(executable))
            try:
                page = browser.new_page()
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.get_by_role("tab", name="📄 セッション").click()
                button = "音声を作り直して再生" if force else "タイミング再生"
                page.get_by_role("button", name=button, exact=True).click()
                assert entered.wait(10)
                locator = page.locator("#studio-session-timing iframe")
                locator.wait_for()
                frame = locator.element_handle().content_frame()
                assert frame is not None
                url = frame.evaluate("DATA.timeline_url")
                response = page.request.get(f"http://127.0.0.1:{port}{url}")
                assert response.status == 200
                assert '"synth_start"' in response.text()
                assert float(response.headers["x-studio-elapsed"]) >= 0
                frame.wait_for_function("() => events.some(e => e.kind === 'synth_start')", timeout=10000)
                assert frame.evaluate("model.lanes.map(lane => lane.label)") == ["voice.test", "disabled.test"]
                assert frame.evaluate("model.lanes[0].bars.some(bar => bar.open)") is True
                page.route("**/studio/regeneration/**", lambda route: route.abort())
                frame.wait_for_function(
                    "() => document.getElementById('warning').textContent.includes('音声生成タイムラインを取得できません')",
                    timeout=5000,
                )
                page.unroute("**/studio/regeneration/**")
                frame.wait_for_function("() => !document.getElementById('warning').textContent", timeout=5000)
                assert page.request.get(f"http://127.0.0.1:{port}{url}").status == 200
                release.set()
                page.frame_locator("#studio-session-timing iframe").locator("body:not(.live)").wait_for(timeout=15000)
                frame = page.locator("#studio-session-timing iframe").element_handle().content_frame()
                assert frame is not None
                if not recorded:
                    assert "実際のタイミング記録がない" in frame.locator("#warning").inner_text()
                    assert frame.evaluate("DATA.playback.plays.map(p => p.file)") == ["u01_user.wav", "01_solo_bot.wav"]
                    base = frame.evaluate("DATA.base")
                    assert page.request.get(f"http://127.0.0.1:{port}{base}01_solo_bot.wav").status == 200
                    assert not (audio / "timeline.jsonl").exists()
                assert session_log.read_bytes() == original_log
                assert page.request.get(f"http://127.0.0.1:{port}{url}").status == 404
                from studio.voice_stats import collect_synth_stats

                runs = list((audio / "regeneration").glob("*.jsonl"))
                assert len(runs) == 1
                events = [json.loads(line) for line in runs[0].read_text(encoding="utf-8").splitlines()]
                assert any(event["kind"] == "synth" and not event["failed"] for event in events)
                stats, _ = collect_synth_stats(studio_root)
                assert sum(stat.regenerated for stat in stats) >= 1
            finally:
                release.set()
                browser.close()
    finally:
        release.set()
        demo.close()


@pytest.mark.parametrize("viewport", [{"width": 1500, "height": 800}, {"width": 900, "height": 600}])
def test_session_timing_replay_can_be_scrolled_into_view(studio_root: Path, monkeypatch, viewport) -> None:
    import socket

    from playwright.sync_api import sync_playwright
    import MultiRoleStudioWeb as web

    session_id = "20261124_030249"
    session_dir = studio_root / "sessions"
    session_dir.mkdir()
    (session_dir / f"{session_id}.jsonl").write_text(
        json.dumps({"type": "session_meta", "organization": "solo", "talents": {}}) + "\n",
        encoding="utf-8",
    )
    audio_dir = session_dir / "audio" / session_id
    audio_dir.mkdir(parents=True)
    events = [
        {"kind": "synth", "t": 0, "end": 1, "engine": f"http://engine{i}:50021", "file": "01_a.wav"}
        for i in range(5)
    ]
    events += [
        {"kind": "utterance_text", "t": 0, "file": "01_a.wav", "talent_id": "a", "text": "発言 " * 600}
    ]
    (audio_dir / "timeline.jsonl").write_text(
        "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events), encoding="utf-8"
    )

    class Monitor:
        def start(self):
            pass

        def states(self):
            return []

    monkeypatch.setattr(web, "engine_monitor", lambda _urls: Monitor())
    monkeypatch.setattr("studio.sessions_ui.missing_audio_files", lambda *_args, **_kwargs: [])
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    demo = web.build_ui(studio_root, cli_org="solo")
    try:
        demo.launch(
            server_name="127.0.0.1", server_port=port, prevent_thread_lock=True, quiet=True,
            css=web.STUDIO_WEB_CSS, head=web.STUDIO_HEAD,
        )
        with sync_playwright() as playwright:
            if not Path(playwright.chromium.executable_path).is_file():
                pytest.skip("Playwright Chromium がインストールされていません")
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport=viewport)
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.get_by_role("tab", name="📄 セッション").click()
                page.get_by_role("button", name="タイミング再生", exact=True).click()
                replay = page.frame_locator("#studio-session-timing iframe")
                replay.locator("#script .line").first.wait_for()
                panel = page.locator("#studio-session-panel")
                frame = page.locator("#studio-session-timing iframe")
                panel.evaluate("""el => {
                    const frame = document.querySelector('#studio-session-timing iframe');
                    el.scrollTop += frame.getBoundingClientRect().top - el.getBoundingClientRect().top - 40;
                }""")
                previous_scroll = panel.evaluate("(el) => el.scrollTop")
                box = frame.bounding_box()
                assert box is not None
                page.mouse.move(box["x"] + 200, box["y"] + 150)
                page.mouse.wheel(0, 2000)
                page.wait_for_timeout(300)
                assert panel.evaluate("(el) => el.scrollTop") > previous_scroll
                assert frame.evaluate("""el => {
                    const panel = document.querySelector('#studio-session-panel');
                    return el.getBoundingClientRect().bottom <= panel.getBoundingClientRect().bottom + 1;
                }""")
                assert replay.locator("#legend").evaluate(
                    "(el) => el.getBoundingClientRect().bottom <= window.innerHeight"
                )
                script = replay.locator("#script")
                script_box = script.bounding_box()
                assert script_box is not None
                page.mouse.move(script_box["x"] + 20, script_box["y"] + 20)
                page.mouse.wheel(0, 1000)
                page.wait_for_timeout(200)
                assert script.evaluate("(el) => el.scrollTop > 0")
            finally:
                browser.close()
    finally:
        demo.close()


def test_resume_restores_workflow_and_toggles_in_browser(studio_root: Path, monkeypatch) -> None:
    import socket
    import time

    from playwright.sync_api import sync_playwright
    import MultiRoleStudioWeb as web

    _copy_nokuru_tree(studio_root)
    (studio_root / "studio_config.json").write_text(
        json.dumps({"user_context": {"enabled": True, "rag": {"enabled": True}}}), encoding="utf-8"
    )
    saved = {
        "stream": False, "user_context": False, "user_context_rag": False,
        "web_search": True, "voice": True, "timing": False, "merge": True,
    }
    session_dir = studio_root / "sessions"
    session_dir.mkdir()
    session_id = "20261124_030249"
    records = [
        {"type": "session_meta", "organization": "nokuru", "workflow": "meeting", "talents": {},
         "generation": {"stream": True}},
        {"type": "ui_settings", "settings": {key: value for key, value in saved.items() if key != "voice"}},
        {"type": "user_input", "text": "first"},
    ]
    (session_dir / f"{session_id}.jsonl").write_text(
        "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8"
    )
    audio_dir = session_dir / "audio" / session_id
    audio_dir.mkdir(parents=True)
    (audio_dir / "timeline.jsonl").write_text('{"kind":"utterance","file":"01.wav"}\n', encoding="utf-8")
    (audio_dir / "01.wav").write_bytes(b"audio")

    class Monitor:
        def start(self):
            pass

        def states(self):
            return []

    monkeypatch.setattr(web, "engine_monitor", lambda _urls: Monitor())
    monkeypatch.setattr("studio.web_ui.missing_audio_files", lambda *_args: [])
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    demo = web.build_ui(studio_root, cli_org="solo")
    try:
        demo.launch(server_name="127.0.0.1", server_port=port, prevent_thread_lock=True, quiet=True)
        with sync_playwright() as playwright:
            if not Path(playwright.chromium.executable_path).is_file():
                pytest.skip("Playwright Chromium がインストールされていません")
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.get_by_role("tab", name="📄 セッション").click()
                page.get_by_role("button", name="再開", exact=True).click()
                page.get_by_label("ワークフロー", exact=True).wait_for(state="visible")
                page.wait_for_function(
                    "() => document.querySelectorAll('[role=tab]')[0].getAttribute('aria-selected') === 'true'"
                )
                page.wait_for_timeout(1200)
                assert page.get_by_label("組織", exact=True).input_value() == "nokuru"
                assert page.get_by_label("ワークフロー", exact=True).input_value() == "meeting"
                labels = {
                    "stream": "ストリーミング", "user_context": "ユーザーコンテキスト",
                    "user_context_rag": "コンテキスト RAG", "web_search": "ウェブ検索",
                    "voice": "読み上げ", "timing": "タイミング表示", "merge": "連続メッセージを1つにまとめる",
                }
                assert {key: page.get_by_label(label, exact=True).is_checked() for key, label in labels.items()} == saved
                assert "音声記録から ON と推定" in page.get_by_label("状態", exact=True).input_value()

                page.get_by_label("読み上げ", exact=True).uncheck()
                page.get_by_label("メッセージ", exact=True).fill("続き")
                page.get_by_role("button", name="送信", exact=True).click()
                deadline = time.monotonic() + 15
                branch_records = []
                branch_path = None
                while time.monotonic() < deadline:
                    for path in session_dir.glob("*.jsonl"):
                        if path.stem != session_id:
                            branch_path = path
                            branch_records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
                    if any(record.get("type") == "ui_settings" for record in branch_records):
                        break
                    page.wait_for_timeout(100)
                branch_settings = next(record["settings"] for record in branch_records if record["type"] == "ui_settings")
                assert branch_records[0]["workflow"] == "meeting"
                assert branch_records[0]["parent_session_id"] == session_id
                assert branch_settings == {**saved, "voice": False}
                assert branch_path is not None
                from playwright.sync_api import expect

                expect(page.get_by_label("状態", exact=True)).to_have_value(IDLE_STATUS, timeout=15000)
                page.get_by_label("タイミング表示", exact=True).check()
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    branch_records = [json.loads(line) for line in branch_path.read_text(encoding="utf-8").splitlines()]
                    recorded = [record["settings"] for record in branch_records if record["type"] == "ui_settings"]
                    if recorded[-1]["timing"]:
                        break
                    page.wait_for_timeout(100)
                assert recorded[-1] == {**saved, "voice": False, "timing": True}

                page.get_by_role("tab", name="⚙️ 設定編集").click()
                page.get_by_role("tab", name="🏢 組織").click()
                page.get_by_label("組織 ID", exact=True).click()
                page.get_by_role("option", name="solo", exact=True).click()
                solo = json.loads((studio_root / "organizations" / "solo" / "config.json").read_text(encoding="utf-8"))
                expect(page.get_by_role("textbox", name="name", exact=True)).to_have_value(solo["name"], timeout=15000)
                page.get_by_role("button", name="組織 config を保存", exact=True).click()
                page.get_by_role("tab", name="💬 チャット").click()
                expect(page.get_by_label("組織", exact=True)).to_have_value("solo", timeout=15000)
                expected_workflow = resolve_workflow_value_for_org(studio_root, "solo", "meeting")
                expected_label = next(
                    label for label, value in workflow_dropdown_choices_for_org(studio_root, "solo")
                    if value == expected_workflow
                )
                expect(page.get_by_label("ワークフロー", exact=True)).to_have_value(expected_label)
                talent_id = solo["talent_ids"][0]
                talent_name = json.loads(
                    (studio_root / "talents" / f"{talent_id}.json").read_text(encoding="utf-8")
                )["name"]
                expect(page.get_by_text(talent_name, exact=False).first).to_be_visible(timeout=15000)
            finally:
                browser.close()
    finally:
        demo.close()


def test_workflow_availability_cache_follows_config_edits(studio_root: Path) -> None:
    _copy_nokuru_tree(studio_root)
    assert workflow_available_for_org(studio_root, "nokuru", "quiz") is True

    config_path = studio_root / "organizations" / "nokuru" / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config.get("workflow_bindings", {}).pop("quiz", None)
    config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")

    assert workflow_available_for_org(studio_root, "nokuru", "quiz") is False
