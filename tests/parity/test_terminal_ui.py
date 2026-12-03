"""Terminal renderer and engine integration, without external LLM or audio."""

from __future__ import annotations

import argparse
import errno
import json
import os
import select
import struct
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("curses")

from studio.engine import EngineEvent
from studio.loader import load_session_context
from studio.terminal_ui import (
    OutputToEvents,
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


@pytest.mark.parametrize("rows,columns,voice", [(20, 80, True), (24, 80, False), (35, 120, True), (12, 45, True)])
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
    emphasized = {text for text, attr in screen.attributes if attr & curses.A_BOLD}
    expected = {"[会話]", "[入力 /quit 終了]"} | ({"[読み上げ]"} if voice else set())
    assert emphasized == (expected if supports_bold else set())
    colored = {text for text, attr in screen.attributes if attr & curses.A_COLOR}
    assert colored == (expected if use_color else set())
    assert wrap_cells("あいうえお", 4) == ["あい", "うえ", "お"]
    assert "\x1b" not in "".join(wrap_cells("文\x1b[31m", 79))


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

    def wait_for(text: str) -> None:
        deadline = time.monotonic() + 20
        while text.encode() not in captured and time.monotonic() < deadline:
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
        assert text.encode() in captured, captured.decode(errors="replace")[-4000:]

    try:
        wait_for("MultiRoleStudioCLI")
        time.sleep(0.2)
        while select.select([master], [], [], 0)[0]:
            captured.extend(os.read(master, 65536))
        assert not select.select([master], [], [], 0.3)[0], "idle UI must not continuously repaint"
        os.write(master, "こんにちは\n".encode())
        wait_for("mock")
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
        assert records[-1]["type"] == "session_end"
        assert b"Traceback" not in captured
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)
        os.close(master)
