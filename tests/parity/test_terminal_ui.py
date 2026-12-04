"""Terminal renderer and engine integration, without external LLM or audio."""

from __future__ import annotations

import argparse
import errno
import json
import os
import queue
import select
import shutil
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("curses")

from studio.call_context import CallTranscript, call_input, format_call_messages, returned_input
from studio.engine import EngineEvent
from studio.loader import load_session_context
from studio.terminal_ui import (
    OutputToEvents,
    PauseRequest,
    SessionSelector,
    TerminalModel,
    TerminalSession,
    cell_width,
    draw,
    initialize_heading_color,
    initialize_name_colors,
    layout,
    wrap_cells,
)
from studio.voice import VoiceProgress


def test_call_context_preserves_full_conversation_and_recent_turn():
    transcript = CallTranscript()
    transcript.start_turn("最初の質問")
    transcript.add("回答者", "最初の回答")
    transcript.start_turn("次の質問")
    transcript.add("回答者", "次の回答")
    assert transcript.messages("none") == []
    assert "最初の質問" not in format_call_messages(transcript.messages("recent"))
    assert "最初の質問" in format_call_messages(transcript.messages("all"))
    assert "次の回答" in call_input("深掘り", format_call_messages(transcript.messages("all")))
    assert "結果" in returned_input("続けて", ["結果"])
    transcript.start_turn("大きな質問" + "あ" * 110_000)
    assert "最初の質問" in format_call_messages(transcript.messages("all"))


def test_session_selector_preserves_current_workflow_and_supports_direct(studio_root: Path):
    workflows = studio_root / "workflows"
    workflows.mkdir()
    (workflows / "discussion.json").write_text("{}", encoding="utf-8")
    ctx = load_session_context("solo", studio_root)
    ctx.workflow_id = "discussion"
    selector = SessionSelector.open(ctx)
    assert selector.choose(ctx) is None
    assert selector.choose(ctx) == ("solo", "discussion")
    selector.move(-1)
    assert selector.choose(ctx) == ("solo", None)


def test_terminal_scroll_does_not_jump_when_generation_or_playback_changes():
    model = TerminalModel()
    model.add("あなた", "\n".join(f"過去の会話 {i}" for i in range(60)))
    model.visible(79, 10)
    model.scroll(-20, 79, 10)
    before = model.visible(79, 10)
    model.apply(EngineEvent("step_start", {"talent_id": "b", "display_name": "次の人"}))
    model.apply(EngineEvent("chunk", {"talent_id": "b", "text": "生成された文"}))
    model.apply(VoiceProgress("play_start", "a", "前の人", "前の人が話しています"))
    assert model.visible(79, 10) == before
    assert model.playing == "前の人"
    assert model.generating == {"b": "次の人（回答受信中）"}
    model.follow = True
    assert "生成された文" in model.visible(79, 10)[-1]
    model.apply(EngineEvent("step_done", {"talent_id": "b", "text": "生成された文"}))
    assert sum(m.text == "生成された文" for m in model.messages) == 1


def test_terminal_control_keys_page_through_history(studio_root: Path, monkeypatch):
    import curses
    import studio.terminal_ui as terminal_ui

    keys: queue.Queue[str] = queue.Queue()
    snapshots: queue.Queue[tuple[int, bool, bool]] = queue.Queue()
    errors: list[BaseException] = []

    class Screen:
        def keypad(self, _enabled):
            pass

        def timeout(self, _milliseconds):
            pass

        def getmaxyx(self):
            return 12, 40

        def get_wch(self):
            try:
                return keys.get(timeout=0.02)
            except queue.Empty:
                raise curses.error()

    def capture_draw(_screen, model, *_args):
        snapshots.put((model.top, model.follow, any("コマンド一覧" in msg.text for msg in model.messages)))

    monkeypatch.setattr(curses, "raw", lambda: None)
    monkeypatch.setattr(terminal_ui, "initialize_heading_color", lambda _model: 0)
    monkeypatch.setattr(terminal_ui, "initialize_name_colors", lambda: ())
    monkeypatch.setattr(terminal_ui, "draw", capture_draw)
    args = argparse.Namespace(
        voice=False, voicevox_url=None, stream=False, no_user_context=True,
        no_user_context_rag=True, web_search=False, mapping=None, reserve_lines=1,
    )

    def run():
        try:
            terminal_ui.run_terminal(Screen(), load_session_context("solo", studio_root), args)
        except BaseException as exc:
            errors.append(exc)

    def wait_for(predicate):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                snapshot = snapshots.get(timeout=0.1)
            except queue.Empty:
                continue
            if predicate(snapshot):
                return
        pytest.fail("期待したスクロール状態になりませんでした")

    controller = threading.Thread(target=run)
    controller.start()
    try:
        for key in "/help\n":
            keys.put(key)
        wait_for(lambda state: state == (0, False, True))
        keys.put("\x0e")
        wait_for(lambda state: state[0] > 0 and state[2])
        keys.put("\x10")
        wait_for(lambda state: state == (0, False, True))
    finally:
        keys.put("\x11")
        controller.join(timeout=10)
    assert not controller.is_alive()
    assert not errors


@pytest.mark.parametrize("stream", [False, True])
def test_terminal_separates_completed_answer_from_next_speaker(stream):
    model = TerminalModel()
    model.apply(EngineEvent("step_start", {"talent_id": "a", "display_name": "前の人"}))
    if stream:
        model.apply(EngineEvent("chunk", {"talent_id": "a", "text": "回答です"}))
    model.apply(EngineEvent("step_done", {"talent_id": "a", "text": "回答です"}))
    model.apply(EngineEvent("step_start", {"talent_id": "b", "display_name": "次の人"}))
    for width in (79, 39):
        lines = model.conversation(width)
        assert lines[0] == "前の人: 回答です"
        assert lines[-2:] == ["", "次の人: "]
        assert lines[-3]
        assert sum("回答です" in line for line in lines) == 1


def test_terminal_keeps_generation_synthesis_and_playback_independent():
    model = TerminalModel()
    model.apply(EngineEvent("step_start", {"talent_id": "b", "display_name": "次の人"}))
    model.apply(VoiceProgress("synth_start", "a", "前の人", engine="one"))
    model.apply(VoiceProgress("synth_start", "c", "別の人", engine="two"))
    model.apply(VoiceProgress("play_start", "a", "前の人", "再生中の文"))
    model.apply(VoiceProgress("synth_stop", "a", "前の人", engine="one"))
    assert model.generating == {"b": "次の人（回答待ち）"}
    assert model.synthesizing == {"two": "別の人"}
    assert (model.playing, model.spoken) == ("前の人", "再生中の文")
    model.apply(VoiceProgress("play_stop", "a", "前の人"))
    assert not model.playing and not model.spoken


@pytest.mark.parametrize("rows,columns,voice", [(20, 80, True), (24, 80, False), (35, 120, True), (12, 40, True)])
@pytest.mark.parametrize("supports_bold", [False, True])
@pytest.mark.parametrize("use_color", [False, True])
def test_terminal_layout_respects_cells_and_ime_reserved_row(
    monkeypatch, rows, columns, voice, supports_bold, use_color,
):
    class Screen:
        def __init__(self):
            self.written = {}
            self.attributes = []

        def move(self, y, x):
            assert 0 <= y < rows - 1
            assert 0 <= x < columns

        def clrtoeol(self):
            pass

        def addstr(self, y, x, text, attr=0):
            self.move(y, x)
            assert x + cell_width(text) < columns
            self.written[y] = text
            self.attributes.append((text, attr))

        def noutrefresh(self):
            pass

    monkeypatch.setattr("studio.terminal_ui.curses.doupdate", lambda: None)
    import curses

    monkeypatch.setattr("studio.terminal_ui.curses.termattrs", lambda: curses.A_BOLD if supports_bold else 0)
    screen = Screen()
    model = TerminalModel()
    model.add("ソロBot", "日本語の文章と e\u0301。" * 20)
    model.spoken = "現在読んでいる文です"
    color = (curses.A_COLOR & -curses.A_COLOR) if use_color else 0
    draw(screen, model, layout(rows, columns, voice, 1), "入力途中の日本語", 4, color)
    assert any("会話" in line for line in screen.written.values())
    assert any("読み上げ" in line for line in screen.written.values()) == voice
    assert any("/help /call /jump /return /quit" in text for text, _ in screen.attributes)
    emphasized = {text for text, attr in screen.attributes if attr & curses.A_BOLD}
    expected = {"[会話]", "[入力]"} | ({"[読み上げ]"} if voice else set())
    assert emphasized == (expected if supports_bold else set())
    colored = {text for text, attr in screen.attributes if attr & curses.A_COLOR}
    assert colored == (expected if use_color else set())
    assert wrap_cells("あいうえお", 4) == ["あい", "うえ", "お"]
    assert "\x1b" not in "".join(wrap_cells("文\x1b[31m", 79))


def test_terminal_hides_command_hint_when_asking_for_human_input(monkeypatch):
    class Screen:
        def __init__(self):
            self.written = []

        def move(self, *_args):
            pass

        def clrtoeol(self):
            pass

        def addstr(self, _y, _x, text, *_args):
            self.written.append(text)

        def noutrefresh(self):
            pass

    monkeypatch.setattr("studio.terminal_ui.curses.doupdate", lambda: None)
    monkeypatch.setattr("studio.terminal_ui.curses.termattrs", lambda: 0)
    screen = Screen()
    model = TerminalModel()
    model.apply(EngineEvent("await_text", {}))
    draw(screen, model, layout(20, 80, False, 1), "", 0)
    assert any("回答を入力してください" in text for text in screen.written)
    assert not any("/call" in text for text in screen.written)


def test_terminal_speaker_names_colored_on_first_line_only(monkeypatch):
    import curses

    class Screen:
        def __init__(self):
            self.attributes = []

        def move(self, y, x):
            pass

        def clrtoeol(self):
            pass

        def addstr(self, y, x, text, attr=0):
            self.attributes.append((text, attr))

        def noutrefresh(self):
            pass

    monkeypatch.setattr("studio.terminal_ui.curses.doupdate", lambda: None)
    monkeypatch.setattr("studio.terminal_ui.curses.termattrs", lambda: curses.A_BOLD)
    colors = (0x100, 0x200)
    model = TerminalModel()
    model.add("あなた", "質問です")
    model.add("ソロBot", "長い回答の文章。" * 40)  # 複数行に折り返される
    model.add("計測", "1.0 s")
    model.add("三人目", "別の話者")
    # 読み上げ欄あり（voice=True）でも色が付くこと（合成表示の変数と衝突しない）
    for voice in (False, True):
        screen = Screen()
        draw(screen, model, layout(30, 80, voice, 1), "", 0, 0, colors)
        painted = [(text, attr) for text, attr in screen.attributes if attr & (colors[0] | colors[1])]
        # 初出順に色が付き、3人目は循環して1色目。各メッセージの先頭行の名前だけが対象
        assert painted == [
            ("あなた:", colors[0] | curses.A_BOLD),
            ("ソロBot:", colors[1] | curses.A_BOLD),
            ("三人目:", colors[0] | curses.A_BOLD),
        ], f"voice={voice}"
        assert "計測" not in {text.rstrip(":") for text, _attr in painted}


@pytest.mark.parametrize("mode", ["color", "limited", "monochrome"])
def test_terminal_name_colors_disable_on_unsupported_terminals(monkeypatch, mode):
    import curses

    pairs = []
    monkeypatch.setattr(curses, "has_colors", lambda: mode != "monochrome")
    monkeypatch.setattr(curses, "start_color", lambda: None)
    monkeypatch.setattr(curses, "COLORS", 8, raising=False)
    monkeypatch.setattr(curses, "COLOR_PAIRS", 4 if mode == "limited" else 64, raising=False)
    monkeypatch.setattr(curses, "use_default_colors", lambda: None)
    monkeypatch.setattr(curses, "init_pair", lambda pair, fg, bg: pairs.append((pair, fg, bg)))
    monkeypatch.setattr(curses, "color_pair", lambda pair: pair << 8)
    attrs = initialize_name_colors()
    if mode == "color":
        assert len(attrs) == 6
        assert [p for p, _fg, _bg in pairs] == [2, 3, 4, 5, 6, 7]
        assert all(bg == -1 for _p, _fg, bg in pairs)
    else:
        assert attrs == ()
        assert not pairs


@pytest.mark.parametrize("mode", ["color", "monochrome", "limited", "error"])
def test_terminal_heading_color_preserves_background_and_handles_unsupported_terminals(monkeypatch, mode):
    import curses

    calls = []
    monkeypatch.setattr(curses, "has_colors", lambda: mode != "monochrome")
    monkeypatch.setattr(curses, "start_color", lambda: None)
    monkeypatch.setattr(curses, "COLORS", 2 if mode == "limited" else 8, raising=False)
    monkeypatch.setattr(curses, "COLOR_PAIRS", 8, raising=False)

    def use_default_colors():
        if mode == "error":
            raise curses.error("default colors unsupported")
        calls.append("default_background")

    monkeypatch.setattr(curses, "use_default_colors", use_default_colors)
    monkeypatch.setattr(curses, "init_pair", lambda pair, fg, bg: calls.append((pair, fg, bg)))
    color = curses.A_COLOR & -curses.A_COLOR
    monkeypatch.setattr(curses, "color_pair", lambda _pair: color)
    model = TerminalModel()
    result = initialize_heading_color(model)
    if mode == "color":
        assert result == color
        assert calls == ["default_background", (1, curses.COLOR_CYAN, -1)]
    else:
        assert result == 0
        assert not calls
    assert bool(model.messages) == (mode == "error")
    if model.messages:
        assert "default colors unsupported" in model.messages[0].text


def test_terminal_diagnostic_output_is_bounded_and_displayed():
    events = []
    output = OutputToEvents(events.append)
    output.write("警告")
    output.write(": 接続失敗\n")
    output.write("x" * 5000)
    output.write("\n" + "y" * 5000 + "\n")
    output.flush()
    assert events[0].payload["text"] == "警告: 接続失敗"
    assert max(len(event.payload["text"]) for event in events) <= 4096


def test_terminal_worker_surfaces_failure_and_always_stops(studio_root: Path, monkeypatch):
    def fail(_self, _text, **_kwargs):
        raise OSError("test connection failed")

    monkeypatch.setattr("studio.terminal_ui.SessionEngine.run_turn", fail)
    session = TerminalSession(
        load_session_context("solo", studio_root),
        argparse.Namespace(
            voice=False, voicevox_url=None, stream=False, no_user_context=True,
            no_user_context_rag=True, web_search=False,
        ),
    )
    session.requests.put("test")
    session.worker.start()
    session.worker.join(timeout=5)
    assert not session.worker.is_alive()
    model = TerminalModel()
    while not session.events.empty():
        model.apply(session.events.get_nowait())
    assert model.failed and model.stopped
    assert model.errors == ["OSError: test connection failed"]


def test_terminal_stop_waits_for_current_request_but_not_next_step(studio_root: Path, monkeypatch):
    started, release, next_step = threading.Event(), threading.Event(), threading.Event()

    def run_turn(_self, _text, **_kwargs):
        yield EngineEvent("phase_start", {})
        started.set()
        assert release.wait(timeout=5)
        yield EngineEvent("notice", {"text": "応答終了"})
        next_step.set()

    monkeypatch.setattr("studio.terminal_ui.SessionEngine.run_turn", run_turn)
    args = argparse.Namespace(
        voice=False, voicevox_url=None, stream=False, no_user_context=True,
        no_user_context_rag=True, web_search=False,
    )
    session = TerminalSession(load_session_context("solo", studio_root), args)
    session.worker.start()
    session.requests.put("test")
    try:
        assert started.wait(timeout=5)
        session.stop(interrupt_voice=True)
        assert session.worker.is_alive()
        release.set()
        session.worker.join(timeout=5)
        assert not session.worker.is_alive()
        assert not next_step.is_set()
    finally:
        release.set()
        session.stop()
        session.worker.join(timeout=10)


def test_terminal_worker_handles_human_input_and_saves_session(studio_root: Path):
    mapping = studio_root / "organizations" / "solo" / "model_mapping.json"
    mapping.write_text(json.dumps({"solo_bot": {"assistant": "human"}}), encoding="utf-8")
    ctx = load_session_context("solo", studio_root)
    args = argparse.Namespace(
        voice=False, voicevox_url=None, stream=False, no_user_context=True,
        no_user_context_rag=True, web_search=False,
    )
    session = TerminalSession(ctx, args)
    session.requests.put("こんにちは")
    session.worker.start()
    model = TerminalModel()
    try:
        while True:
            event = session.events.get(timeout=10)
            model.apply(event)
            if isinstance(event, EngineEvent) and event.type == "await_text":
                session.replies.put("人間の回答です")
            if isinstance(event, EngineEvent) and event.type == "ui_turn_done":
                break
        assert any(m.text == "人間の回答です" for m in model.messages)
    finally:
        session.stop()
        session.worker.join(timeout=10)
    assert not session.worker.is_alive()
    assert not (studio_root / "sessions" / "audio").exists()
    records = [
        json.loads(line) for path in (studio_root / "sessions").glob("*.jsonl")
        for line in path.read_text(encoding="utf-8").splitlines()
    ]
    assert records[-1]["type"] == "session_end"


def test_terminal_worker_waits_for_voice_before_stopped(studio_root: Path, monkeypatch):
    entered_close = threading.Event()
    release_close = threading.Event()

    class Voice:
        on_progress = None

        def handle(self, _event):
            pass

        def mark_turn_end(self):
            pass

        def close(self):
            entered_close.set()
            assert release_close.wait(timeout=10)

    monkeypatch.setattr("MultiRoleStudio.create_voice_reader", lambda *_args: Voice())
    args = argparse.Namespace(
        voice=True, voicevox_url=None, stream=False, no_user_context=True,
        no_user_context_rag=True, web_search=False,
    )
    session = TerminalSession(load_session_context("solo", studio_root), args)
    session.worker.start()
    session.requests.put("test")
    try:
        while session.events.get(timeout=10).type != "ui_turn_done":
            pass
        session.stop()
        assert entered_close.wait(timeout=10)
        assert session.worker.is_alive()
        assert all(event.type != "ui_stopped" for event in list(session.events.queue))
    finally:
        release_close.set()
        session.worker.join(timeout=10)
    assert not session.worker.is_alive()
    assert any(event.type == "ui_stopped" for event in list(session.events.queue))


@pytest.mark.parametrize("quit_keys", ["/quit\n", "\x11"])
def test_terminal_quit_interrupts_voice(studio_root: Path, monkeypatch, quit_keys: str):
    import curses
    import studio.terminal_ui as terminal_ui

    keys: queue.Queue[str] = queue.Queue()
    playing = threading.Event()
    cancelled = threading.Event()
    close_wait: list[bool] = []
    errors: list[BaseException] = []

    class Screen:
        def keypad(self, _enabled):
            pass

        def timeout(self, _milliseconds):
            pass

        def getmaxyx(self):
            return 24, 100

        def get_wch(self):
            try:
                return keys.get(timeout=0.02)
            except queue.Empty:
                raise curses.error()

    class Voice:
        on_progress = None

        def handle(self, event):
            if event.type == "step_done" and self.on_progress:
                self.on_progress(VoiceProgress("play_start", "solo_bot", "ソロBot", "音声"))

        def mark_turn_end(self):
            pass

        def cancel(self):
            cancelled.set()

        def close(self, *, wait=True):
            close_wait.append(wait)

    def capture_draw(_screen, model, *_args):
        if model.playing:
            playing.set()

    monkeypatch.setattr(curses, "raw", lambda: None)
    monkeypatch.setattr(terminal_ui, "initialize_heading_color", lambda _model: 0)
    monkeypatch.setattr(terminal_ui, "initialize_name_colors", lambda: ())
    monkeypatch.setattr(terminal_ui, "draw", capture_draw)
    monkeypatch.setattr("MultiRoleStudio.create_voice_reader", lambda *_args: Voice())
    args = argparse.Namespace(
        voice=True, voicevox_url=None, stream=False, no_user_context=True,
        no_user_context_rag=True, web_search=False, mapping=None, reserve_lines=1,
    )

    def run():
        try:
            terminal_ui.run_terminal(Screen(), load_session_context("solo", studio_root), args)
        except BaseException as exc:
            errors.append(exc)

    controller = threading.Thread(target=run)
    controller.start()
    try:
        for key in "test\n":
            keys.put(key)
        assert playing.wait(timeout=10)
        for key in quit_keys:
            keys.put(key)
        controller.join(timeout=5)
        assert not controller.is_alive()
        assert cancelled.is_set()
        assert close_wait == [False]
        assert not errors
    finally:
        if controller.is_alive():
            keys.put("\x11")
            controller.join(timeout=10)


def test_terminal_stop_interrupts_real_player(studio_root: Path, monkeypatch):
    import io
    import wave
    import studio.voice as voice_module
    from studio.voice import VoiceReader

    player_started = threading.Event()
    monkeypatch.setattr(voice_module, "_find_player", lambda: [sys.executable, "-c", "import time; time.sleep(30)"])
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(24000)
        wav.writeframes(b"\x01\x00")
    monkeypatch.setattr(voice_module, "synthesize", lambda *_args: output.getvalue())
    reader = VoiceReader(studio_root, {"solo_bot": {"speaker": 1}}, play=True)
    original = reader._register_player

    def register(process):
        original(process)
        player_started.set()

    monkeypatch.setattr(reader, "_register_player", register)
    monkeypatch.setattr("MultiRoleStudio.create_voice_reader", lambda *_args: reader)
    args = argparse.Namespace(
        voice=True, voicevox_url=None, stream=False, no_user_context=True,
        no_user_context_rag=True, web_search=False,
    )
    session = TerminalSession(load_session_context("solo", studio_root), args)
    session.worker.start()
    session.requests.put("test")
    try:
        assert player_started.wait(timeout=5)
        process = reader._player_process
        assert process is not None and process.poll() is None
        session.stop(interrupt_voice=True)
        session.worker.join(timeout=5)
        assert not session.worker.is_alive()
        assert process.poll() is not None
    finally:
        session.stop(interrupt_voice=True)
        session.worker.join(timeout=10)


def test_terminal_worker_surfaces_voice_drain_failure_without_waiting(studio_root: Path, monkeypatch):
    class Voice:
        on_progress = None
        wait_on_close = None

        def drain(self):
            raise RuntimeError("音声ワーカー停止")

        def close(self, *, wait=True):
            self.wait_on_close = wait

    voice = Voice()
    monkeypatch.setattr("MultiRoleStudio.create_voice_reader", lambda *_args: voice)
    args = argparse.Namespace(voice=True, voicevox_url=None)
    session = TerminalSession(load_session_context("solo", studio_root), args)
    session.worker.start()
    session.requests.put(PauseRequest())
    events = []
    while True:
        event = session.events.get(timeout=10)
        events.append(event)
        if event.type == "ui_stopped":
            break
    session.worker.join(timeout=10)
    assert not session.worker.is_alive()
    assert voice.wait_on_close is False
    assert any(event.type == "ui_error" and "音声ワーカー停止" in event.payload["text"] for event in events)


@pytest.mark.parametrize("operation", ["switch", "switch_f3", "jump"])
def test_terminal_switch_starts_new_session_only_after_audio_closes(studio_root: Path, monkeypatch, operation: str):
    import curses
    import studio.terminal_ui as terminal_ui

    shutil.copytree(studio_root / "organizations" / "solo", studio_root / "organizations" / "z_other")
    keys: queue.Queue[str | int] = queue.Queue()
    turn_done = threading.Event()
    closing_audio = threading.Event()
    release_audio = threading.Event()
    switched = threading.Event()
    created: list[str] = []
    errors: list[BaseException] = []

    class Screen:
        def keypad(self, _enabled):
            pass

        def timeout(self, _milliseconds):
            pass

        def getmaxyx(self):
            return 24, 100

        def get_wch(self):
            try:
                return keys.get(timeout=0.02)
            except queue.Empty:
                raise curses.error()

    class Voice:
        on_progress = None

        def handle(self, event):
            if event.type == "step_done" and self.on_progress:
                self.on_progress(VoiceProgress("play_start", "solo_bot", "ソロBot", "音声"))

        def mark_turn_end(self):
            pass

        def cancel(self):
            pass

        def close(self, *, wait=True):
            if len(created) == 1:
                closing_audio.set()
                if not release_audio.wait(timeout=10):
                    raise TimeoutError("audio was not released")

    def create_session(ctx, args):
        created.append(ctx.org_id)
        if len(created) == 2:
            switched.set()
        return TerminalSession(ctx, args)

    def capture_draw(_screen, model, *_args):
        if not model.busy and model.playing and any(m.name == "計測" for m in model.messages):
            turn_done.set()

    monkeypatch.setattr(curses, "raw", lambda: None)
    monkeypatch.setattr(terminal_ui, "initialize_heading_color", lambda _model: 0)
    monkeypatch.setattr(terminal_ui, "initialize_name_colors", lambda: ())
    monkeypatch.setattr(terminal_ui, "draw", capture_draw)
    monkeypatch.setattr(terminal_ui, "draw_selector", lambda *_args: None)
    monkeypatch.setattr(terminal_ui, "draw_call_form", lambda *_args: None)
    monkeypatch.setattr(terminal_ui, "TerminalSession", create_session)
    monkeypatch.setattr("MultiRoleStudio.create_voice_reader", lambda *_args: Voice())
    args = argparse.Namespace(
        voice=True, voicevox_url=None, stream=False, no_user_context=True,
        no_user_context_rag=True, web_search=False, mapping=None, reserve_lines=1,
    )
    ctx = load_session_context("solo", studio_root)

    def run():
        try:
            terminal_ui.run_terminal(Screen(), ctx, args)
        except BaseException as exc:
            errors.append(exc)

    controller = threading.Thread(target=run)
    controller.start()
    try:
        for key in "test\n":
            keys.put(key)
        assert turn_done.wait(timeout=10)
        if operation in ("switch", "switch_f3"):
            key = curses.KEY_F2 if operation == "switch" else curses.KEY_F3
            transition = (key, curses.KEY_DOWN, "\n", "\n")
        else:
            transition = tuple("/jump z_other -\n\n話題\n\n")
        for key in transition:
            keys.put(key)
        assert closing_audio.wait(timeout=10)
        assert created == ["solo"]
        assert not switched.is_set()
        release_audio.set()
        assert switched.wait(timeout=10)
        assert created == ["solo", "z_other"]
    finally:
        release_audio.set()
        keys.put("\x11")
        controller.join(timeout=10)
    assert not controller.is_alive()
    assert not errors


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pseudo-terminal required")
def test_terminal_linux_f3_opens_selector(studio_root: Path):
    import fcntl
    import termios

    master, slave = os.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    process = subprocess.Popen(
        [sys.executable, str(Path(__file__).parents[2] / "MultiRoleStudioCLI.py"), "--root", str(studio_root)],
        stdin=slave, stdout=slave, stderr=slave,
        env={**os.environ, "TERM": "linux", "LC_ALL": "C.UTF-8"}, close_fds=True,
    )
    os.close(slave)
    captured = bytearray()

    def wait_for(text: str, start: int = 0):
        deadline = time.monotonic() + 20
        while text.encode() not in captured[start:] and time.monotonic() < deadline:
            if select.select([master], [], [], 0.1)[0]:
                try:
                    captured.extend(os.read(master, 65536))
                except OSError as exc:
                    if exc.errno != errno.EIO:
                        raise
                    break
        assert text.encode() in captured[start:], captured.decode(errors="replace")[-4000:]

    try:
        wait_for("MultiRoleStudioCLI")
        start = len(captured)
        os.write(master, b"\x1b[[C")
        wait_for("組織を選択", start)
        os.write(master, b"\x11")
        process.wait(timeout=20)
        assert process.returncode == 0
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)
        os.close(master)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pseudo-terminal required")
@pytest.mark.parametrize("quit_keys", [b"/quit\n", b"\x11"])
def test_terminal_in_pty_accepts_japanese_and_resizes(studio_root: Path, quit_keys: bytes):
    import fcntl
    import signal
    import termios

    master, slave = os.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 20, 80, 0, 0))
    command = [
        sys.executable, str(Path(__file__).parents[2] / "MultiRoleStudioCLI.py"),
        "--root", str(studio_root), "--no-user-context", "--no-user-context-rag",
    ]
    process = subprocess.Popen(
        command, stdin=slave, stdout=slave, stderr=slave,
        env={**os.environ, "TERM": "xterm", "LC_ALL": "C.UTF-8"}, close_fds=True,
    )
    os.close(slave)
    captured = bytearray()

    def wait_for(text: str, start: int = 0) -> None:
        deadline = time.monotonic() + 20
        while text.encode() not in captured[start:] and time.monotonic() < deadline:
            if select.select([master], [], [], 0.1)[0]:
                try:
                    data = os.read(master, 65536)
                except OSError as exc:
                    if exc.errno != errno.EIO:
                        raise
                    break
                if not data:
                    break
                captured.extend(data)
        assert text.encode() in captured[start:], captured.decode(errors="replace")[-4000:]

    try:
        wait_for("MultiRoleStudioCLI")
        time.sleep(0.2)
        while select.select([master], [], [], 0)[0]:
            captured.extend(os.read(master, 65536))
        assert not select.select([master], [], [], 0.3)[0], "idle UI must not continuously repaint"
        os.write(master, b"/help\n")
        wait_for("コマンド一覧")
        assert not list(studio_root.glob("sessions/*.jsonl"))
        os.write(master, "こんにちは\n".encode())
        wait_for("mock")
        fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 12, 40, 0, 0))
        process.send_signal(signal.SIGWINCH)
        time.sleep(0.2)
        start = len(captured)
        os.write(master, b"/help\n")
        wait_for("コマンド一覧", start)
        for rows, columns in ((35, 120), (8, 30), (24, 80)):
            fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))
            process.send_signal(signal.SIGWINCH)
            time.sleep(0.2)
        os.write(master, quit_keys)
        process.wait(timeout=20)
        assert process.returncode == 0
        logs = list((studio_root / "sessions").glob("*.jsonl"))
        assert len(logs) == 1
        records = [json.loads(line) for line in logs[0].read_text(encoding="utf-8").splitlines()]
        assert any(r.get("text") == "こんにちは" for r in records)
        assert not any(r.get("text") == "/help" for r in records)
        assert records[-1]["type"] == "session_end"
        assert b"Traceback" not in captured
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)
        os.close(master)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pseudo-terminal required")
def test_terminal_switch_waits_for_human_reply_and_preserves_sessions(studio_root: Path):
    import fcntl
    import termios

    solo = studio_root / "organizations" / "solo"
    other = studio_root / "organizations" / "z_other"
    shutil.copytree(solo, other)
    (solo / "model_mapping.json").write_text(
        json.dumps({"solo_bot": {"assistant": "human"}}), encoding="utf-8",
    )
    config = json.loads((other / "config.json").read_text(encoding="utf-8"))
    config["workflow_bindings"] = {
        "discussion": {"participant": ["solo_bot"], "reviewer": ["solo_bot"]},
    }
    (other / "config.json").write_text(json.dumps(config), encoding="utf-8")
    workflows = studio_root / "workflows"
    workflows.mkdir()
    workflow = json.loads((Path(__file__).parents[2] / "workflows" / "discussion.json").read_text(encoding="utf-8"))
    workflow["slots"]["reviewer"] = {"description": "確認役", "count": "1"}
    (workflows / "discussion.json").write_text(json.dumps(workflow), encoding="utf-8")

    master, slave = os.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 100, 0, 0))
    process = subprocess.Popen(
        [
            sys.executable, str(Path(__file__).parents[2] / "MultiRoleStudioCLI.py"),
            "--root", str(studio_root), "--no-user-context", "--no-user-context-rag",
        ],
        stdin=slave, stdout=slave, stderr=slave,
        env={**os.environ, "TERM": "xterm", "LC_ALL": "C.UTF-8"}, close_fds=True,
    )
    os.close(slave)
    captured = bytearray()

    def wait_for(text: str, start: int = 0) -> None:
        deadline = time.monotonic() + 20
        while text.encode() not in captured[start:] and time.monotonic() < deadline:
            if select.select([master], [], [], 0.1)[0]:
                try:
                    captured.extend(os.read(master, 65536))
                except OSError as exc:
                    if exc.errno != errno.EIO:
                        raise
                    break
        assert text.encode() in captured[start:], captured.decode(errors="replace")[-5000:]

    def send(keys: bytes, expected: str) -> None:
        start = len(captured)
        os.write(master, keys)
        wait_for(expected, start)

    try:
        wait_for("MultiRoleStudioCLI")
        send(b"/select\n", "組織を選択")
        send(b"\n", "ワークフロー")
        send(b"\x1bOB\n", "切り替えできません")
        send("最初の質問\n".encode(), "回答を入力して")
        send(b"/help\n", "コマンド一覧")
        send(b"\x1bOQ", "組織を選択")
        send(b"\x1bOB\n", "ワークフロー")
        send(b"\x1bOB\n", "切替を予約しました")
        assert len(list(studio_root.glob("sessions/*.jsonl"))) == 1
        send(b"/cancel-switch\n", "切替を取り消しました")
        send(b"\x1bOQ", "組織を選択")
        send(b"\x1bOB\n", "ワークフロー")
        send(b"\x1bOB\n", "切替を予約しました")
        send("人間の回答\n".encode(), "新しいセッション")
        send("次の質問\n".encode(), "MOCK:solo_bot")
        os.write(master, b"/quit\n")
        process.wait(timeout=20)
        assert process.returncode == 0
        logs = [
            [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            for path in (studio_root / "sessions").glob("*.jsonl")
        ]
        assert len(logs) == 2
        old = next(records for records in logs if any(r.get("text") == "最初の質問" for r in records))
        new = next(records for records in logs if any(r.get("text") == "次の質問" for r in records))
        assert old[-1]["type"] == new[-1]["type"] == "session_end"
        assert any(r.get("organization") == "solo" for r in old)
        assert not any(r.get("text") == "/help" for r in old)
        assert any(r.get("organization") == "z_other" and r.get("workflow") == "discussion" for r in new)
        assert not any(r.get("text") == "最初の質問" for r in new)
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)
        os.close(master)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pseudo-terminal required")
def test_terminal_nested_call_passes_and_returns_selected_context(studio_root: Path):
    import fcntl
    import termios

    shutil.copytree(studio_root / "organizations" / "solo", studio_root / "organizations" / "z_other")
    master, slave = os.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 100, 0, 0))
    process = subprocess.Popen(
        [
            sys.executable, str(Path(__file__).parents[2] / "MultiRoleStudioCLI.py"),
            "--root", str(studio_root), "--stream", "off", "--no-user-context", "--no-user-context-rag",
        ],
        stdin=slave, stdout=slave, stderr=slave,
        env={**os.environ, "TERM": "xterm", "LC_ALL": "C.UTF-8"}, close_fds=True,
    )
    os.close(slave)
    captured = bytearray()

    def wait_for(text: str, start: int = 0) -> None:
        deadline = time.monotonic() + 20
        while text.encode() not in captured[start:] and time.monotonic() < deadline:
            if select.select([master], [], [], 0.1)[0]:
                try:
                    captured.extend(os.read(master, 65536))
                except OSError as exc:
                    if exc.errno != errno.EIO:
                        raise
                    break
        assert text.encode() in captured[start:], captured.decode(errors="replace")[-6000:]

    def send(keys: bytes, expected: str) -> int:
        start = len(captured)
        os.write(master, keys)
        wait_for(expected, start)
        return start

    try:
        wait_for("MultiRoleStudioCLI")
        send("親の質問\n".encode(), "MOCK:solo_bot")
        time.sleep(0.2)
        send(b"/call\n", "組織を選択")
        send(b"\x1bOB\n", "ワークフロー")
        send(b"\n", "引き継ぐ文脈を選択")
        send(b"\x1bOB\x1bOB\n", "深掘りのトピックを入力")
        send("子のトピック\n".encode(), "受け渡す会話・質問を確認")
        start = send(b"\n", "call: z_other")
        wait_for("MOCK:solo_bot", start)
        time.sleep(0.2)
        send(b"/call solo -\n", "引き継ぐ文脈を選択")
        send(b"\n", "深掘りのトピックを入力")
        send("孫のトピック\n".encode(), "受け渡す会話・質問を確認")
        start = send(b"\n", "call: solo")
        wait_for("MOCK:solo_bot", start)
        send(b"/return\n", "call から戻りました")
        send(b"/help\n", "コマンド一覧")
        send("子の続き\n".encode(), "MOCK:solo_bot")
        send(b"/return\n", "call から戻りました")
        send("親の続き\n".encode(), "MOCK:solo_bot")
        os.write(master, b"/quit\n")
        process.wait(timeout=20)
        assert process.returncode == 0
        logs = {
            path.stem: [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            for path in (studio_root / "sessions").glob("*.jsonl")
        }
        assert len(logs) == 3
        root = next(records for records in logs.values() if any(r.get("text") == "親の質問" for r in records))
        root_call = next(r for r in root if r["type"] == "call_start")
        assert root_call["call_kind"] == "interactive"
        child = logs[root_call["child_session_id"]]
        child_call = next(r for r in child if r["type"] == "call_start")
        grandchild = logs[child_call["child_session_id"]]
        child_input = next(r["text"] for r in child if r["type"] == "user_input")
        grandchild_input = next(r["text"] for r in grandchild if r["type"] == "user_input")
        assert root_call["context_mode"] == "all"
        assert "親の質問" in child_input and "子のトピック" in child_input
        assert grandchild_input == "孫のトピック"
        assert any(r["type"] == "call_end" and r["status"] == "returned" for r in child)
        assert any(r["type"] == "call_end" and r["call_kind"] == "interactive" for r in root)
        child_next = next(r["text"] for r in child if r["type"] == "user_input" and "子の続き" in r["text"])
        root_next = next(r["text"] for r in root if r["type"] == "user_input" and "親の続き" in r["text"])
        assert "孫のトピック" in child_next
        assert "子のトピック" in root_next and "孫のトピック" in root_next
        assert all(records[-1]["type"] == "session_end" for records in logs.values())
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)
        os.close(master)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pseudo-terminal required")
@pytest.mark.parametrize("nested", [False, True])
def test_terminal_jump_replaces_current_session_and_preserves_return_address(studio_root: Path, nested: bool):
    import fcntl
    import termios

    shutil.copytree(studio_root / "organizations" / "solo", studio_root / "organizations" / "z_other")
    master, slave = os.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 100, 0, 0))
    process = subprocess.Popen(
        [
            sys.executable, str(Path(__file__).parents[2] / "MultiRoleStudioCLI.py"),
            "--root", str(studio_root), "--stream", "off", "--no-user-context", "--no-user-context-rag",
        ],
        stdin=slave, stdout=slave, stderr=slave,
        env={**os.environ, "TERM": "xterm", "LC_ALL": "C.UTF-8"}, close_fds=True,
    )
    os.close(slave)
    captured = bytearray()

    def wait_for(text: str, start: int = 0) -> None:
        deadline = time.monotonic() + 20
        while text.encode() not in captured[start:] and time.monotonic() < deadline:
            if select.select([master], [], [], 0.1)[0]:
                try:
                    captured.extend(os.read(master, 65536))
                except OSError as exc:
                    if exc.errno != errno.EIO:
                        raise
                    break
        assert text.encode() in captured[start:], captured.decode(errors="replace")[-6000:]

    def send(keys: bytes, expected: str) -> int:
        start = len(captured)
        os.write(master, keys)
        wait_for(expected, start)
        return start

    try:
        wait_for("MultiRoleStudioCLI")
        send("親の質問\n".encode(), "MOCK:solo_bot")
        time.sleep(0.2)
        if nested:
            send(b"/call z_other -\n", "引き継ぐ文脈を選択")
            send(b"\n", "深掘りのトピックを入力")
            send("子Aの話題\n".encode(), "受け渡す会話・質問を確認")
            start = send(b"\n", "call: z_other")
            wait_for("MOCK:solo_bot", start)
            time.sleep(0.2)
            send(b"/jump solo -\n", "引き継ぐ文脈を選択")
            send(b"\x1bOB\x1bOB\n", "深掘りのトピックを入力")
        else:
            send(b"/jump missing -\n", "組織またはワークフローが見つかりません")
            send(b"/jump\n", "組織を選択")
            send(b"\x1bOB\n", "ワークフロー")
            send(b"\n", "引き継ぐ文脈を選択")
            send(b"\n", "深掘りのトピックを入力")
        send("子Bの話題\n".encode(), "受け渡す会話・質問を確認")
        start = send(b"\n", "jump:")
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            paths = list((studio_root / "sessions").glob("*.jsonl"))
            if len(paths) == (3 if nested else 2) and all(
                '"type": "state_snapshot"' in path.read_text(encoding="utf-8") for path in paths
            ):
                break
            time.sleep(0.05)
        else:
            pytest.fail("jump 先の回答が完了しませんでした")
        wait_for("MOCK:solo_bot", start)
        if nested:
            send(b"/return\n", "call から戻りました")
            send("親の続き\n".encode(), "MOCK:solo_bot")
        else:
            send(b"/return\n", "戻る呼び出し元がありません")
        os.write(master, b"/quit\n")
        process.wait(timeout=20)
        assert process.returncode == 0
        logs = {
            path.stem: [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            for path in (studio_root / "sessions").glob("*.jsonl")
        }
        assert len(logs) == (3 if nested else 2)
        root = next(records for records in logs.values() if any(r.get("text") == "親の質問" for r in records))
        if nested:
            calls = [r for r in root if r["type"] == "call_start"]
            assert len(calls) == 2
            source = logs[calls[0]["child_session_id"]]
            destination = logs[calls[1]["child_session_id"]]
        else:
            source = root
            destination = next(records for records in logs.values() if records is not root)
        jump = next(r for r in source if r["type"] == "jump_start")
        arrival = next(r for r in destination if r["type"] == "jump_arrival")
        assert arrival["jump_id"] == jump["jump_id"]
        assert logs[arrival["source_session_id"]] is source
        new_input = next(r["text"] for r in destination if r["type"] == "user_input")
        assert "子Bの話題" in new_input
        if nested:
            assert "子Aの話題" in new_input
            assert calls[1]["jump_id"] == jump["jump_id"]
            ends = [r for r in root if r["type"] == "call_end"]
            assert [r["status"] for r in ends] == ["jumped", "returned"]
            result = ends[-1]["result"]
            assert "子Bの話題" in result and "子Aの話題" not in result
            parent_input = next(r["text"] for r in root if r["type"] == "user_input" and "親の続き" in r["text"])
            assert "子Bの話題" in parent_input and "子Aの話題" not in parent_input
        else:
            assert new_input == "子Bの話題"
        assert all(records[-1]["type"] == "session_end" for records in logs.values())
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)
        os.close(master)
