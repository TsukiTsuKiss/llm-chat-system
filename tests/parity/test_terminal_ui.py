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

from MultiRoleStudioCLI import build_parser
from studio.call_context import CallTranscript, call_input, format_call_messages, returned_input
from studio.engine import EngineEvent
from studio.loader import load_session_context
from studio.terminal_ui import (
    OrganizationMember,
    OutputToEvents,
    PauseRequest,
    SessionSelector,
    TerminalModel,
    TerminalSession,
    TerminalTimeline,
    cell_width,
    draw,
    draw_selector,
    effective_web_search_for_workflow,
    _format_member_table,
    initialize_heading_color,
    initialize_name_colors,
    layout,
    wrap_cells,
)
from studio.voice import VoiceProgress


def _replay_fixture(root: Path, session_id: str = "saved") -> Path:
    sessions = root / "sessions"
    sessions.mkdir(exist_ok=True)
    records = [
        {"type": "session_meta", "organization": "solo", "workflow": "discussion", "talents": {"a": "話者"}},
        {"type": "user_input", "text": "質問"},
        {"type": "step", "talent_id": "a", "text": "**元の回答**"},
    ]
    (sessions / f"{session_id}.jsonl").write_text(
        "\n".join(json.dumps(record, ensure_ascii=False) for record in records), encoding="utf-8"
    )
    audio = sessions / "audio" / session_id
    audio.mkdir(parents=True)
    return audio


class _ReplayScreen:
    def getmaxyx(self):
        return 24, 100


def test_voice_check_reviews_edits_and_rejects_without_calling_llm(tmp_path, monkeypatch):
    import curses
    import studio.terminal_replay as replay
    import studio.terminal_voice_check as check
    from studio.voice_check import list_pending, save_pending

    _replay_fixture(tmp_path)
    (tmp_path / "organizations" / "solo").mkdir(parents=True)
    save_pending(tmp_path, "solo", [("Foo", "フー"), ("Bar", "バー")], "saved", {"Foo": "フオ"})
    keys = iter([" ", "e", "\x15", "ひ", "\n", "\x15", "フ", "ウ", "\n", "a",
                 curses.KEY_DOWN, " ", "d", "\x1b"])
    screens = []
    monkeypatch.setattr(replay, "_key", lambda _screen: next(keys))
    monkeypatch.setattr(replay, "_draw_lines", lambda _screen, lines, *_args: screens.append(lines))
    monkeypatch.setattr(check, "suggest_for_session", lambda *_args, **_kwargs: pytest.fail("明示操作なしで点検"))
    assert not check.show_voice_check(_ReplayScreen(), tmp_path, "saved", 0)
    registered = json.loads((tmp_path / "organizations" / "solo" / "voice_dictionary.json").read_text())
    pending = json.loads((tmp_path / "organizations" / "solo" / "voice_dictionary.pending.json").read_text())
    assert registered == {"Foo": "フウ"}
    assert pending["rejected"] == ["Bar"]
    assert list_pending(tmp_path, "solo") == []
    assert any("カタカナで入力" in line for lines in screens for line in lines)
    assert any("フオ → フー" in line for lines in screens for line in lines)


def test_voice_check_runs_only_on_request_and_reports_errors(tmp_path, monkeypatch):
    import studio.terminal_replay as replay
    import studio.terminal_voice_check as check

    calls = []
    monkeypatch.setattr(replay, "_draw_lines", lambda *_args: None)
    monkeypatch.setattr(replay, "_key", lambda _screen: threading.Event().wait(0.001) or None)
    monkeypatch.setattr(check, "suggest_for_session", lambda root, session, *, urls: (
        calls.append((root, session, urls)) or ("solo", "mock/model", [("Foo", "フー")])
    ))
    message, leave, quit_requested = check._run_check(_ReplayScreen(), tmp_path, "saved", 0, "http://voice.test")
    assert calls == [(tmp_path, "saved", ["http://voice.test"])]
    assert "1 件" in message and "mock/model" in message
    assert not leave and not quit_requested

    def failed(*_args, **_kwargs):
        raise ConnectionError("ENGINE unavailable")

    monkeypatch.setattr(check, "suggest_for_session", failed)
    message, leave, quit_requested = check._run_check(_ReplayScreen(), tmp_path, "saved", 0, "http://voice.test")
    assert "ConnectionError" in message and "ENGINE unavailable" in message
    assert not leave and not quit_requested


def test_voice_check_supports_multiple_candidate_selection(tmp_path, monkeypatch):
    import curses
    import studio.terminal_replay as replay
    import studio.terminal_voice_check as check
    from studio.voice_check import save_pending

    _replay_fixture(tmp_path)
    (tmp_path / "organizations" / "solo").mkdir(parents=True)
    save_pending(tmp_path, "solo", [("Foo", "フー"), ("漢字", "カンジ")], "saved")
    keys = iter([" ", curses.KEY_DOWN, " ", "e", "a", "\x1b"])
    screens = []
    monkeypatch.setattr(replay, "_key", lambda _screen: next(keys))
    monkeypatch.setattr(replay, "_draw_lines", lambda _screen, lines, *_args: screens.append(lines))
    assert not check.show_voice_check(_ReplayScreen(), tmp_path, "saved", 0)
    registered = json.loads((tmp_path / "organizations" / "solo" / "voice_dictionary.json").read_text())
    assert registered == {"Foo": "フー", "漢字": "カンジ"}
    assert any("1件選択" in line for lines in screens for line in lines)
    assert any("要確認・承認まで未適用" in line for lines in screens for line in lines)


def test_voice_check_action_adds_candidates_visible_to_web(tmp_path, monkeypatch):
    import studio.terminal_replay as replay
    import studio.terminal_voice_check as check
    from studio.sessions_ui import _pending_choices
    from studio.voice_check import save_pending

    _replay_fixture(tmp_path)
    (tmp_path / "organizations" / "solo").mkdir(parents=True)
    keys = iter(["c", "\x1b"])
    screens = []
    key = lambda _screen: next(keys)
    monkeypatch.setattr(replay, "_key", key)
    monkeypatch.setattr(replay, "_draw_lines", lambda _screen, lines, *_args: screens.append(lines))

    def suggest(root, session, *, urls):
        assert urls == ["http://voice.test"]
        save_pending(root, "solo", [("Foo", "フー")], session)
        return "solo", "mock/model", [("Foo", "フー")]

    monkeypatch.setattr(check, "suggest_for_session", suggest)
    run_check = check._run_check

    def run_without_keys(*args):
        monkeypatch.setattr(replay, "_key", lambda _screen: threading.Event().wait(0.001) or None)
        try:
            return run_check(*args)
        finally:
            monkeypatch.setattr(replay, "_key", key)

    monkeypatch.setattr(check, "_run_check", run_without_keys)
    assert not check.show_voice_check(_ReplayScreen(), tmp_path, "saved", 0, "http://voice.test")
    assert _pending_choices(tmp_path, "saved") == [("Foo：→ フー", "Foo")]
    assert any("1 件" in line and "mock/model" in line for lines in screens for line in lines)


def test_voice_check_waits_for_inflight_request_before_exit(tmp_path, monkeypatch):
    import studio.terminal_replay as replay
    import studio.terminal_voice_check as check

    entered, release, requested = threading.Event(), threading.Event(), threading.Event()
    result = []

    def suggest(*_args, **_kwargs):
        entered.set()
        assert release.wait(5)
        return "solo", "mock/model", []

    monkeypatch.setattr(check, "suggest_for_session", suggest)
    monkeypatch.setattr(replay, "_draw_lines", lambda *_args: None)

    def key(_screen):
        if entered.wait(0.01):
            requested.set()
            return "\x11"
        return None

    monkeypatch.setattr(replay, "_key", key)
    worker = threading.Thread(target=lambda: result.append(
        check._run_check(_ReplayScreen(), tmp_path, "saved", 0, "http://voice.test")
    ))
    worker.start()
    try:
        assert entered.wait(5)
        assert requested.wait(5)
        assert worker.is_alive()
    finally:
        release.set()
        worker.join(timeout=5)
    assert not worker.is_alive()
    assert result[0][1:] == (True, True)


def test_replay_without_timing_preserves_conversation_order(tmp_path):
    from studio.terminal_replay import load_replay

    _replay_fixture(tmp_path)
    plan = load_replay(tmp_path, "saved")
    assert plan.timed
    assert [(text.name, text.text) for text in plan.texts] == [
        ("あなた", "質問"), ("話者", "**元の回答**")
    ]
    assert "実際のタイミング記録がない" in plan.warnings[0]


def test_replay_generates_missing_user_audio_and_reuses_it(tmp_path, monkeypatch):
    import io
    import wave
    import studio.terminal_replay as replay
    from studio import voice

    audio = _replay_fixture(tmp_path)
    events = [
        {"kind": "turn_start", "t": 0, "turn": 1},
        {"kind": "step_start", "t": 0.1, "turn": 1, "talent_id": "a", "name": "話者"},
        {"kind": "step_done", "t": 0.2, "turn": 1, "talent_id": "a"},
        {"kind": "utterance_text", "t": 0.2, "turn": 1, "file": "text_a.wav", "talent_id": "a",
         "text": "元の回答", "text_only": True},
        {"kind": "end", "t": 1},
    ]
    (audio / "timeline.jsonl").write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")
    wav_data = io.BytesIO()
    with wave.open(wav_data, "wb") as wav:
        wav.setparams((1, 2, 10, 0, "NONE", "not compressed"))
        wav.writeframes(struct.pack("<4h", 1, 2, 3, 4))
    synthesized = []
    plans = []

    def synthesize(text, entry, url):
        synthesized.append((text, entry["speaker"], url))
        return wav_data.getvalue()

    monkeypatch.setattr(voice, "engine_available", lambda _url: True)
    monkeypatch.setattr(voice, "synthesize", synthesize)
    monkeypatch.setattr(replay, "select_replay", lambda *_args: ("saved", False, False))
    monkeypatch.setattr(replay, "_draw_lines", lambda *_args: None)
    monkeypatch.setattr(replay, "_key", lambda _screen: threading.Event().wait(0.001) or None)
    monkeypatch.setattr(replay, "show_replay", lambda _screen, plan, *_args: plans.append(plan) or False)

    assert not replay.run_replay(_ReplayScreen(), tmp_path, 0, voicevox_url="http://voice.test")
    assert synthesized == [("質問", 8, "http://voice.test")]
    assert (audio / "u01_user.wav").read_bytes() == wav_data.getvalue()
    assert plans[0].plays[0].file == "u01_user.wav"
    assert plans[0].plays[0].start == 0
    assert next(t.time for t in plans[0].texts if t.name == "話者") > 0.2
    assert any("1 件" in warning for warning in plans[0].warnings)

    monkeypatch.setattr(voice, "engine_available", lambda _url: pytest.fail("既存音声の再生成は不要"))
    assert not replay.run_replay(_ReplayScreen(), tmp_path, 0, voicevox_url="http://voice.test")
    assert len(synthesized) == 1


def test_replay_regenerates_missing_answer_audio(tmp_path, monkeypatch):
    import io
    import wave
    import studio.terminal_replay as replay
    from studio import voice

    audio = _replay_fixture(tmp_path)
    org = tmp_path / "organizations" / "solo"
    org.mkdir(parents=True)
    (org / "voice_mapping.json").write_text(json.dumps({"a": {"speaker": 1}}), encoding="utf-8")
    events = [
        {"kind": "turn_start", "t": 0, "turn": 1},
        {"kind": "step_start", "t": 1, "turn": 1, "talent_id": "a", "name": "話者"},
        {"kind": "step_done", "t": 2, "turn": 1, "talent_id": "a"},
        {"kind": "utterance_text", "t": 2, "turn": 1, "file": "01_a.wav", "talent_id": "a", "text": "回答"},
        {"kind": "utterance", "t": 2, "file": "01_a.wav", "duration": 0.4},
        {"kind": "end", "t": 3},
    ]
    (audio / "timeline.jsonl").write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")
    wav_data = io.BytesIO()
    with wave.open(wav_data, "wb") as wav:
        wav.setparams((1, 2, 10, 0, "NONE", "not compressed"))
        wav.writeframes(struct.pack("<4h", 1, 2, 3, 4))
    (audio / "u01_user.wav").write_bytes(wav_data.getvalue())
    generated = []
    plans = []

    def synthesize(text, entry, url):
        generated.append((text, entry["speaker"], url))
        return wav_data.getvalue()

    monkeypatch.setattr(voice, "engine_available", lambda _url: True)
    monkeypatch.setattr(voice, "synthesize", synthesize)
    monkeypatch.setattr(replay, "select_replay", lambda *_args: ("saved", False, False))
    monkeypatch.setattr(replay, "_draw_lines", lambda *_args: None)
    monkeypatch.setattr(replay, "_key", lambda _screen: threading.Event().wait(0.001) or None)
    monkeypatch.setattr(replay, "show_replay", lambda _screen, plan, *_args: plans.append(plan) or False)
    assert not replay.run_replay(_ReplayScreen(), tmp_path, 0, voicevox_url="http://voice.test")
    assert generated == [("回答", 1, "http://voice.test")]
    assert (audio / "01_a.wav").read_bytes() == wav_data.getvalue()
    assert any(play.file == "01_a.wav" for play in plans[0].plays)
    assert (audio / "u01_user.wav").read_bytes() == wav_data.getvalue()


def test_replay_recreates_existing_user_and_answer_audio(tmp_path, monkeypatch):
    import io
    import wave
    import studio.terminal_replay as replay
    from studio import voice

    audio = _replay_fixture(tmp_path)
    org = tmp_path / "organizations" / "solo"
    org.mkdir(parents=True)
    (org / "voice_mapping.json").write_text(json.dumps({"a": {"speaker": 1}}), encoding="utf-8")
    events = [
        {"kind": "turn_start", "t": 0, "turn": 1},
        {"kind": "step_start", "t": 1, "turn": 1, "talent_id": "a", "name": "話者"},
        {"kind": "step_done", "t": 2, "turn": 1, "talent_id": "a"},
        {"kind": "utterance_text", "t": 2, "turn": 1, "file": "01_a.wav", "talent_id": "a", "text": "回答"},
        {"kind": "utterance", "t": 2, "file": "01_a.wav", "duration": 0.4},
        {"kind": "end", "t": 3},
    ]
    timeline = audio / "timeline.jsonl"
    timeline.write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")
    original_timeline = timeline.read_bytes()

    def wav_data(sample):
        data = io.BytesIO()
        with wave.open(data, "wb") as wav:
            wav.setparams((1, 2, 10, 0, "NONE", "not compressed"))
            wav.writeframes(struct.pack("<4h", *([sample] * 4)))
        return data.getvalue()

    old, new = wav_data(1), wav_data(2)
    (audio / "u01_user.wav").write_bytes(old)
    (audio / "01_a.wav").write_bytes(old)
    generated, plans = [], []
    monkeypatch.setattr(voice, "engine_available", lambda _url: True)
    monkeypatch.setattr(voice, "synthesize", lambda text, entry, url: generated.append((text, entry["speaker"])) or new)
    monkeypatch.setattr(replay, "select_replay", lambda *_args: ("saved", False, True))
    monkeypatch.setattr(replay, "_draw_lines", lambda *_args: None)
    monkeypatch.setattr(replay, "_key", lambda _screen: threading.Event().wait(0.001) or None)
    monkeypatch.setattr(replay, "show_replay", lambda _screen, plan, *_args: plans.append(plan) or False)
    assert not replay.run_replay(_ReplayScreen(), tmp_path, 0, voicevox_url="http://voice.test")
    assert sorted(generated) == [("回答", 1), ("質問", 8)]
    assert (audio / "u01_user.wav").read_bytes() == new
    assert (audio / "01_a.wav").read_bytes() == new
    assert timeline.read_bytes() == original_timeline
    assert {play.file for play in plans[0].plays} == {"u01_user.wav", "01_a.wav"}
    assert any("2 件" in warning for warning in plans[0].warnings)


def test_replay_recreates_audio_without_timing(tmp_path, monkeypatch):
    import io
    import wave
    import studio.terminal_replay as replay
    from studio import voice

    audio = _replay_fixture(tmp_path)
    org = tmp_path / "organizations" / "solo"
    org.mkdir(parents=True)
    (org / "voice_mapping.json").write_text(json.dumps({"a": {"speaker": 1}}), encoding="utf-8")
    wav_data = io.BytesIO()
    with wave.open(wav_data, "wb") as wav:
        wav.setparams((1, 2, 10, 0, "NONE", "not compressed"))
        wav.writeframes(b"\x01\x00" * 4)
    spoken = []
    monkeypatch.setattr(voice, "engine_available", lambda _url: True)
    monkeypatch.setattr(voice, "synthesize", lambda text, *_args: spoken.append(text) or wav_data.getvalue())
    plans = []
    monkeypatch.setattr(replay, "select_replay", lambda *_args: ("saved", False, True))
    monkeypatch.setattr(replay, "_draw_lines", lambda *_args: None)
    monkeypatch.setattr(replay, "_key", lambda _screen: threading.Event().wait(0.001) or None)
    monkeypatch.setattr(replay, "show_replay", lambda _screen, plan, *_args: plans.append(plan) or False)
    assert not replay.run_replay(_ReplayScreen(), tmp_path, 0, voicevox_url="http://voice.test")
    assert sorted(spoken) == ["元の回答", "質問"]
    assert {p.file for p in plans[0].plays} == {"u01_user.wav", "01_a.wav"}
    assert plans[0].jump(0, 1) == pytest.approx(0.7)
    assert any("実際のタイミング記録がない" in warning for warning in plans[0].warnings)
    assert not (audio / "timeline.jsonl").exists()


@pytest.mark.parametrize("force", [False, True])
def test_replay_shows_live_regeneration_timeline(tmp_path, monkeypatch, force):
    import io
    import wave
    import studio.terminal_replay as replay
    from studio import voice

    audio = _replay_fixture(tmp_path)
    (audio / "timeline.jsonl").write_text(
        json.dumps({"kind": "turn_start", "t": 0, "turn": 1}) + "\n"
        + json.dumps({"kind": "end", "t": 1}), encoding="utf-8",
    )
    entered, release, shown = threading.Event(), threading.Event(), threading.Event()
    errors = []
    wav_data = io.BytesIO()
    with wave.open(wav_data, "wb") as wav:
        wav.setparams((1, 2, 10, 0, "NONE", "not compressed"))
        wav.writeframes(struct.pack("<4h", 1, 2, 3, 4))

    def synthesize(*_args):
        entered.set()
        assert release.wait(5)
        return wav_data.getvalue()

    def draw(_screen, lines, *_args):
        if any("voice.test" in line and ">" in line for line in lines):
            shown.set()

    monkeypatch.setattr(voice, "engine_available", lambda _url: True)
    monkeypatch.setattr(voice, "synthesize", synthesize)
    monkeypatch.setattr(replay, "select_replay", lambda *_args: ("saved", False, force))
    monkeypatch.setattr(replay, "_draw_lines", draw)
    monkeypatch.setattr(replay, "_key", lambda _screen: threading.Event().wait(0.01) or None)
    monkeypatch.setattr(replay, "show_replay", lambda *_args: False)

    def run():
        try:
            replay.run_replay(_ReplayScreen(), tmp_path, 0, voicevox_url="http://voice.test")
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert entered.wait(5)
        assert shown.wait(5)
    finally:
        release.set()
        worker.join(timeout=10)
    assert not worker.is_alive() and not errors


def test_regeneration_timeline_keeps_overlapping_engine_jobs_separate():
    from studio.terminal_replay import _regeneration_timeline
    from studio.voice_timeline import RegenerationTimeline

    progress = RegenerationTimeline()
    first = progress.begin("http://engine", "01_a.wav")
    second = progress.begin("http://engine", "02_b.wav")
    progress.finish(first, failed=True)
    timeline = _regeneration_timeline(progress, ["http://engine"], {"a": "A", "b": "B"})
    assert len(timeline.spans) == 2
    assert timeline.spans[0].end is not None
    assert timeline.spans[1].end is None
    assert list(timeline.active) == [str(second)]


def test_replay_reports_voice_engine_failure_and_remains_usable(tmp_path, monkeypatch):
    import studio.terminal_replay as replay
    from studio import voice

    audio = _replay_fixture(tmp_path)
    (audio / "timeline.jsonl").write_text(
        json.dumps({"kind": "turn_start", "t": 0, "turn": 1}) + "\n"
        + json.dumps({"kind": "end", "t": 1}), encoding="utf-8",
    )
    plans = []
    monkeypatch.setattr(voice, "engine_available", lambda _url: False)
    monkeypatch.setattr(replay, "select_replay", lambda *_args: ("saved", False, False))
    monkeypatch.setattr(replay, "_draw_lines", lambda *_args: None)
    monkeypatch.setattr(replay, "_key", lambda _screen: threading.Event().wait(0.001) or None)
    monkeypatch.setattr(replay, "show_replay", lambda _screen, plan, *_args: plans.append(plan) or False)
    assert not replay.run_replay(_ReplayScreen(), tmp_path, 0, voicevox_url="http://voice.test")
    assert any("接続できない" in warning for warning in plans[0].warnings)
    assert any("u01_user.wav" in warning for warning in plans[0].warnings)
    assert not (audio / "u01_user.wav").exists()


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize(("key", "quit_requested"), [("\x1b", False), ("\x11", True)])
def test_replay_cancels_audio_generation_before_returning(tmp_path, monkeypatch, key, quit_requested, force):
    import studio.terminal_replay as replay
    from studio.voice_regen import RegenResult

    audio = _replay_fixture(tmp_path)
    (audio / "timeline.jsonl").write_text(
        json.dumps({"kind": "turn_start", "t": 0, "turn": 1}) + "\n"
        + json.dumps({"kind": "end", "t": 1}), encoding="utf-8",
    )
    cancelled = threading.Event()

    def regenerate(_root, _session_id, *, urls, force, cancel, progress, allow_unrecorded):
        assert cancel.wait(5)
        cancelled.set()
        return RegenResult(message="中止しました")

    monkeypatch.setattr(replay, "select_replay", lambda *_args: ("saved", False, force))
    monkeypatch.setattr(replay, "_draw_lines", lambda *_args: None)
    monkeypatch.setattr(replay, "_key", lambda _screen: key)
    monkeypatch.setattr(replay, "regenerate_audio", regenerate)
    monkeypatch.setattr(replay, "show_replay", lambda *_args: pytest.fail("中止後に再生が開始された"))
    assert replay.run_replay(_ReplayScreen(), tmp_path, 0, voicevox_url="http://voice.test") == quit_requested
    assert cancelled.is_set()


def test_replay_reports_measurement_error_when_cancelled(tmp_path, monkeypatch):
    import studio.terminal_replay as replay
    from studio.voice_regen import RegenResult

    audio = _replay_fixture(tmp_path)
    (audio / "timeline.jsonl").write_text(
        json.dumps({"kind": "turn_start", "t": 0, "turn": 1}) + "\n"
        + json.dumps({"kind": "end", "t": 1}), encoding="utf-8",
    )
    screens = []

    def regenerate(_root, _session_id, *, urls, force, cancel, progress, allow_unrecorded):
        assert cancel.wait(5)
        return RegenResult(log_error="実績の保存に失敗")

    monkeypatch.setattr(replay, "select_replay", lambda *_args: ("saved", False, False))
    monkeypatch.setattr(replay, "_draw_lines", lambda _screen, lines, *_args: screens.append(lines))
    monkeypatch.setattr(
        replay, "_key", lambda _screen: "\n" if screens[-1][0] == "実績の保存に失敗" else "\x1b",
    )
    monkeypatch.setattr(replay, "regenerate_audio", regenerate)
    assert not replay.run_replay(_ReplayScreen(), tmp_path, 0)
    assert any("実績の保存に失敗" in line for lines in screens for line in lines)


def test_replay_uses_recorded_times_and_utterance_navigation(tmp_path):
    from studio.terminal_replay import load_replay

    audio = _replay_fixture(tmp_path)
    events = [
        {"kind": "turn_start", "t": 0, "turn": 1},
        {"kind": "step_start", "t": 1, "turn": 1, "talent_id": "a", "name": "話者"},
        {"kind": "step_done", "t": 2, "turn": 1, "talent_id": "a", "elapsed": 1},
        {"kind": "utterance_text", "t": 2, "turn": 1, "file": "01_a.wav", "talent_id": "a", "text": "元の回答"},
        {"kind": "synth", "t": 2.1, "end": 2.5, "file": "01_a.wav", "engine": "http://192.0.2.1:50021"},
        {"kind": "utterance", "t": 2.5, "file": "01_a.wav", "duration": 2, "chunks": [[2, 1], [4, 1]]},
        {"kind": "speaker_play", "t": 3, "end": 4, "file": "01_a.wav", "offset": 0},
        {"kind": "speaker_play", "t": 5, "end": 6, "file": "01_a.wav", "offset": 1},
        {"kind": "speaker_play", "t": 7, "end": 8, "file": "02_a.wav", "offset": 0},
        {"kind": "end", "t": 8},
    ]
    (audio / "timeline.jsonl").write_text("\n".join(json.dumps(event) for event in events), encoding="utf-8")
    plan = load_replay(tmp_path, "saved")
    assert [(t.time, t.text) for t in plan.texts] == [(0, "質問"), (2, "**元の回答**")]
    assert [(p.start, p.end, p.offset) for p in plan.plays] == [(3, 4, 0), (5, 6, 1), (7, 8, 0)]
    assert [(s.lane, s.start, s.end) for s in plan.spans] == [
        ("LLM回答", 1, 2), ("http://192.0.2.1:50021", 2.1, 2.5)
    ]
    assert [s.label for s in plan.spans] == ["話者", "a"]
    assert plan.texts[1].file == "01_a.wav"
    assert plan.durations["01_a.wav"] == 2
    assert plan.chunks["01_a.wav"] == [(2, 1), (4, 1)]
    assert plan.voice_names["a"] == "a"
    assert plan.jump(3.1, 1) == 7
    assert plan.jump(5.1, -1) == 3
    assert plan.jump(7.1, -1) == 3
    assert plan.jump(9.1, -1) == 7
    assert any("01_a.wav" in warning and "音声がありません" in warning for warning in plan.warnings)


def test_replay_ambiguous_timing_displays_complete_transcript(tmp_path):
    from studio.terminal_replay import load_replay

    audio = _replay_fixture(tmp_path)
    events = [
        {"kind": "turn_start", "t": 0, "turn": 1},
        {"kind": "step_done", "t": 1, "turn": 1, "talent_id": "other"},
        {"kind": "end", "t": 2},
    ]
    (audio / "timeline.jsonl").write_text("\n".join(json.dumps(event) for event in events), encoding="utf-8")
    plan = load_replay(tmp_path, "saved")
    assert [(text.time, text.text) for text in plan.texts] == [(0, "質問"), (0, "**元の回答**")]
    assert any("一括表示" in warning for warning in plan.warnings)


def test_replay_matches_repeated_speaker_steps_in_one_turn(tmp_path):
    from studio.terminal_replay import load_replay
    from studio.voice_timeline import replay_data

    audio = _replay_fixture(tmp_path)
    records = [
        {"type": "session_meta", "organization": "solo", "talents": {"a": "話者", "b": "別の人"}},
        {"type": "user_input", "text": "質問"},
        {"type": "step", "talent_id": "a", "text": "無音の回答"},
        {"type": "step", "talent_id": "a", "text": "一つ目"},
        {"type": "step", "talent_id": "b", "text": "別の回答"},
        {"type": "step", "talent_id": "a", "text": "二つ目"},
    ]
    events = [{"kind": "turn_start", "t": 0, "turn": 1}]
    for stamp, tid, file, text in [
        (1, "a", "", ""), (2, "a", "01_a.wav", "一つ目"),
        (3, "b", "02_b.wav", "別の回答"), (4, "a", "03_a.wav", "二つ目"),
    ]:
        events.append({"kind": "step_done", "t": stamp, "turn": 1, "talent_id": tid})
        if file:
            events.append({"kind": "utterance_text", "t": stamp, "turn": 1, "talent_id": tid,
                           "file": file, "text": text})
    (tmp_path / "sessions" / "saved.jsonl").write_text(
        "\n".join(json.dumps(record, ensure_ascii=False) for record in records), encoding="utf-8"
    )
    (audio / "timeline.jsonl").write_text(
        "\n".join(json.dumps(event, ensure_ascii=False) for event in events), encoding="utf-8"
    )
    shared = replay_data(tmp_path, "saved")
    assert len(shared["step_matches"]) == 4
    assert any(e.get("text") == "無音の回答" and e.get("text_only") for e in shared["events"])
    plan = load_replay(tmp_path, "saved")
    assert [(text.time, text.text, text.file) for text in plan.texts] == [
        (0, "質問", "u01_user.wav"), (1, "無音の回答", ""),
        (2, "一つ目", "01_a.wav"), (3, "別の回答", "02_b.wav"),
        (4, "二つ目", "03_a.wav"),
    ]
    assert not any("会話と時刻を対応できない" in warning for warning in plan.warnings)


def test_replay_local_audio_seeks_and_stops_without_synthesis(tmp_path, monkeypatch):
    import io
    import wave
    import studio.terminal_replay as replay

    audio = _replay_fixture(tmp_path)
    with wave.open(str(audio / "01_a.wav"), "wb") as wav:
        wav.setparams((1, 2, 10, 0, "NONE", "not compressed"))
        wav.writeframes(struct.pack("<20h", *range(20)))
    plan = replay.ReplayPlan("saved", "solo", audio, [], [],
                             [replay.ReplayPlay(3, 4, "01_a.wav")], [], [], 4, True, {})
    captured = []

    class Process:
        def __init__(self, command, **_kwargs):
            self.path = Path(command[-1])
            captured.append(self.path.read_bytes())
            self.returncode = None

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = -15

        def wait(self, timeout=None):
            return self.returncode

    monkeypatch.setattr(replay, "_find_player", lambda: ["local-player"])
    monkeypatch.setattr(replay.subprocess, "Popen", Process)
    player = replay.LocalAudio(plan)
    player.sync(3.5, True)
    temporary = next(iter(player.running.values()))[1]
    with wave.open(io.BytesIO(captured[0]), "rb") as wav:
        assert struct.unpack("<5h", wav.readframes(5)) == (5, 6, 7, 8, 9)
    player.stop()
    assert not temporary.exists()
    assert not player.running


def test_replay_rejects_audio_paths_outside_session(tmp_path):
    from studio.terminal_replay import load_replay

    audio = _replay_fixture(tmp_path)
    (audio / "timeline.jsonl").write_text(
        json.dumps({"kind": "utterance_text", "t": 0, "file": "../secret.wav", "talent_id": "a"}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="不正な音声"):
        load_replay(tmp_path, "saved")


@pytest.mark.parametrize("use_color", [False, True])
def test_replay_timeline_uses_live_colors_and_voice_labels(tmp_path, monkeypatch, use_color):
    import curses
    import types
    import studio.terminal_replay as replay

    plan = replay.ReplayPlan(
        "saved", "solo", tmp_path, [],
        [replay.ReplaySpan("LLM回答", "話者", 0.5, 2),
         replay.ReplaySpan("http://192.0.2.1:50021", "a", 1, 3)],
        [replay.ReplayPlay(1.5, 4, "01_a.wav")],
        ["http://192.0.2.1:50021"], [], 5, True, {"a": "話者"}, {"a": "a"},
    )
    clock = iter([0.0, 0.0, 2.0])
    keys = iter([curses.KEY_F5, "\x1b"])
    frames = []

    class Screen:
        def getmaxyx(self): return 24, 100
        def get_wch(self): return next(keys)

    monkeypatch.setattr(replay, "time", types.SimpleNamespace(monotonic=lambda: next(clock)))
    monkeypatch.setattr(replay, "_find_player", lambda: None)
    monkeypatch.setattr(curses, "termattrs", lambda: 0)
    monkeypatch.setattr(replay, "_draw_lines", lambda _s, lines, _r, overlays: frames.append((lines, overlays)))
    colors = (0x100, 0x200, 0x300, 0x400, 0x500, 0x600) if use_color else ()
    assert not replay.show_replay(Screen(), plan, 0, name_colors=colors)
    lines, overlays = frames[-1]
    colored = [entry for entries in overlays.values() for entry in entries]
    if use_color:
        assert [attr for _, _, attr in colored] == [colors[3], colors[0], colors[4]]
        assert any(">" in text for _, text, _ in colored)
    else:
        assert not colored
    assert any("話者" in line for line in lines if "LLM 回答" in line)
    assert any("a" in line for line in lines if "192.0.2.1" in line)
    assert any("a" in line for line in lines if "スピーカー再生" in line)
    assert any(">" in line for line in lines)


def test_replay_highlights_only_the_playing_answer(tmp_path, monkeypatch):
    import curses
    import types
    import studio.terminal_replay as replay

    plan = replay.ReplayPlan(
        "saved", "solo", tmp_path,
        [replay.ReplayText(0, "話者", "古い回答", "01_a.wav"),
         replay.ReplayText(1, "話者", "再生中の回答", "02_a.wav")],
        [], [replay.ReplayPlay(2, 4, "02_a.wav")], [], [], 5, True, {"a": "話者"},
    )
    clock = iter([0.0, 0.0, 1.3, 1.3])
    keys = iter([None, " ", "\x1b"])
    frames = []

    class Screen:
        def getmaxyx(self): return 24, 100
        def get_wch(self): return next(keys)

    class Audio:
        def __init__(self, _plan):
            self.running = {}
            self.warnings = []
        def sync(self, position, playing):
            self.running = {0: None} if playing and 2 <= position < 4 else {}
        def stop(self):
            self.running.clear()

    monkeypatch.setattr(replay, "LocalAudio", Audio)
    monkeypatch.setattr(replay, "time", types.SimpleNamespace(monotonic=lambda: next(clock)))
    monkeypatch.setattr(curses, "termattrs", lambda: 0)
    monkeypatch.setattr(replay, "_draw_lines", lambda _s, lines, _r, overlays: frames.append((lines, overlays)))
    assert not replay.show_replay(Screen(), plan, 0, heading_color=0x100)
    active = [text for entries in frames[1][1].values() for _, text, attr in entries if attr == 0x100]
    assert "話者: 再生中の回答" in active
    assert "話者: 古い回答" not in active
    stopped = [text for entries in frames[2][1].values() for _, text, attr in entries if attr == 0x100]
    assert "話者: 再生中の回答" not in stopped


def test_replay_scrolls_active_answer_into_view_and_respects_manual_scroll(tmp_path, monkeypatch):
    import curses
    import types
    import studio.terminal_replay as replay

    texts = [
        replay.ReplayText(0, "話者", f"回答 {index}", "active.wav" if index == 9 else "")
        for index in range(12)
    ]
    plan = replay.ReplayPlan(
        "saved", "solo", tmp_path, texts, [],
        [replay.ReplayPlay(0, 5, "active.wav")], [], [], 5, True, {"a": "話者"},
    )
    keys = iter([None, curses.KEY_HOME, None, curses.KEY_END, "\x1b"])
    frames = []

    class Screen:
        def getmaxyx(self): return 12, 80
        def get_wch(self): return next(keys)

    class Audio:
        def __init__(self, _plan):
            self.running, self.warnings = {}, []
        def sync(self, position, playing):
            self.running = {0: None} if playing and position < 5 else {}
        def stop(self): self.running.clear()

    monkeypatch.setattr(replay, "LocalAudio", Audio)
    monkeypatch.setattr(replay, "time", types.SimpleNamespace(monotonic=lambda: 0.0))
    monkeypatch.setattr(curses, "termattrs", lambda: 0)
    monkeypatch.setattr(replay, "_draw_lines", lambda _s, lines, *_args: frames.append(lines))
    assert not replay.show_replay(Screen(), plan, 0)
    assert "話者: 回答 9" in frames[0][3:]
    assert "話者: 回答 9" not in frames[2][3:]
    assert "話者: 回答 9" in frames[4][3:]


def test_replay_follows_progress_within_long_answer(tmp_path, monkeypatch):
    import curses
    import types
    import studio.terminal_replay as replay

    text = "\n".join(f"行 {index:02}" for index in range(40))
    plan = replay.ReplayPlan(
        "saved", "solo", tmp_path, [replay.ReplayText(0, "話者", text, "active.wav")], [],
        [replay.ReplayPlay(0, 10, "active.wav"), replay.ReplayPlay(15, 25, "active.wav", 10)],
        [], [], 25, True, {}, durations={"active.wav": 20},
        chunks={"active.wav": [(10, 10), (30, 10)]},
    )
    clock = iter([0, 0, 5, 15, 20, 20, 20])
    keys = iter([None, None, None, curses.KEY_HOME, curses.KEY_END, "\x1b"])
    frames = []

    class Screen:
        def getmaxyx(self): return 12, 80
        def get_wch(self): return next(keys)

    class Audio:
        def __init__(self, _plan):
            self.running, self.warnings = {}, []
        def sync(self, position, playing):
            self.running = {
                i: None for i, play in enumerate(plan.plays)
                if playing and play.start <= position < play.end
            }
        def stop(self): self.running.clear()

    monkeypatch.setattr(replay, "LocalAudio", Audio)
    monkeypatch.setattr(replay, "time", types.SimpleNamespace(monotonic=lambda: next(clock)))
    monkeypatch.setattr(curses, "termattrs", lambda: 0)
    monkeypatch.setattr(replay, "_draw_lines", lambda _s, lines, *_args: frames.append(lines))
    assert not replay.show_replay(Screen(), plan, 0)
    assert "話者: 行 00" in frames[0]
    assert "行 05" in frames[1]
    assert "行 10" in frames[2]
    assert "行 25" in frames[3]
    assert "話者: 行 00" in frames[4]
    assert "行 25" in frames[5]


def test_replay_switches_between_continuous_and_realtime(tmp_path, monkeypatch):
    import curses
    import types
    import studio.terminal_replay as replay

    plan = replay.ReplayPlan(
        "saved", "solo", tmp_path, [], [],
        [replay.ReplayPlay(5, 6, "01_a.wav"), replay.ReplayPlay(20, 22, "02_a.wav")],
        [], [], 25, True, {},
    )
    clock = iter([0, 0, 0.1, 1.5, 1.6, 1.7, 1.8, 1.9])
    keys = iter(["m", None, "M", " ", "m", " ", "\x1b"])
    frames, positions, stops = [], [], []

    class Screen:
        def getmaxyx(self): return 24, 100
        def get_wch(self): return next(keys)

    class Audio:
        def __init__(self, _plan):
            self.running, self.warnings = {}, []
        def sync(self, position, playing):
            positions.append((position, playing))
        def stop(self): stops.append(len(positions))

    monkeypatch.setattr(replay, "LocalAudio", Audio)
    monkeypatch.setattr(replay, "time", types.SimpleNamespace(monotonic=lambda: next(clock)))
    monkeypatch.setattr(curses, "termattrs", lambda: 0)
    monkeypatch.setattr(replay, "_draw_lines", lambda _s, lines, *_args: frames.append(lines))
    assert not replay.show_replay(Screen(), plan, 0)
    assert [position for position, _ in positions] == pytest.approx([4.7, 4.8, 6.2, 19.7, 19.7, 19.7, 19.8])
    assert [playing for _, playing in positions] == [True, True, True, True, False, False, True]
    assert "連続" in frames[0][1] and "実時間" in frames[1][1] and "連続" in frames[3][1]
    assert "M:方式" in frames[0][2]
    assert stops == [4, 6, 7]


def test_replay_small_terminal_shows_resize_guidance(tmp_path, monkeypatch):
    import curses
    import studio.terminal_replay as replay

    plan = replay.ReplayPlan("saved", "solo", tmp_path, [], [], [], [], [], 0, False, {})
    frames = []

    class Screen:
        def getmaxyx(self): return 5, 12
        def get_wch(self): return "\x1b"

    monkeypatch.setattr(replay, "_find_player", lambda: None)
    monkeypatch.setattr(curses, "termattrs", lambda: 0)
    monkeypatch.setattr(replay, "_draw_lines", lambda _s, lines, _r, overlays: frames.append((lines, overlays)))
    assert not replay.show_replay(Screen(), plan, 0, 0x100, (0x100,) * 6)
    assert "端末を広げてください" in frames[0][0][0]
    assert frames[0][1] == {}


def test_live_highlight_tracks_queued_file_not_just_speaker(monkeypatch):
    import curses
    import studio.terminal_ui as terminal_ui

    class Screen:
        def __init__(self): self.writes = []
        def move(self, *_args): pass
        def clrtoeol(self): pass
        def addstr(self, y, x, text, attr=0): self.writes.append((y, x, text, attr))
        def noutrefresh(self): pass

    monkeypatch.setattr(curses, "doupdate", lambda: None)
    monkeypatch.setattr(curses, "termattrs", lambda: 0)
    model = TerminalModel()
    for file, text in (("01_a.wav", "古い回答"), ("02_a.wav", "再生中の回答")):
        model.apply(EngineEvent("step_start", {"talent_id": "a", "display_name": "話者"}))
        model.apply(EngineEvent("ui_voice_queued", {"talent_id": "a", "file": file}))
        model.apply(EngineEvent("step_done", {"talent_id": "a", "text": text}))
    model.apply(VoiceProgress("play_start", "a", "a", file="02_a.wav"))
    screen = Screen()
    draw(screen, model, layout(24, 80, True, 1), "", 0, heading_color=0x100)
    emphasized = [text for _, _, text, attr in screen.writes if attr == 0x100]
    assert "話者: 再生中の回答" in emphasized
    assert "話者: 古い回答" not in emphasized
    model.apply(VoiceProgress("play_stop", "a", "a", file="02_a.wav"))
    screen = Screen()
    draw(screen, model, layout(24, 80, True, 1), "", 0, heading_color=0x100)
    assert "話者: 再生中の回答" not in [text for _, _, text, attr in screen.writes if attr == 0x100]


@pytest.mark.parametrize(("key", "force"), [("\n", False), ("r", True), ("R", True)])
def test_replay_filter_selects_organization_and_workflow(tmp_path, monkeypatch, key, force):
    import curses
    import studio.terminal_replay as replay

    _replay_fixture(tmp_path, "one")
    other = tmp_path / "sessions" / "two.jsonl"
    other.write_text(json.dumps({"type": "session_meta", "organization": "other", "workflow": "other-wf"}), encoding="utf-8")
    keys = iter([curses.KEY_DOWN, "\n", curses.KEY_DOWN, "\n", key])

    class Screen:
        def getmaxyx(self):
            return 24, 80

        def get_wch(self):
            return next(keys)

    monkeypatch.setattr(replay, "_draw_lines", lambda *_args: None)
    assert replay.select_replay(Screen(), tmp_path, 0) == ("two", False, force)


def test_replay_selector_opens_voice_check_for_selected_session(tmp_path, monkeypatch):
    import studio.terminal_replay as replay
    import studio.terminal_voice_check as check

    _replay_fixture(tmp_path)
    keys = iter(["\n", "\n", "c", "\n"])
    opened = []
    monkeypatch.setattr(replay, "_draw_lines", lambda *_args: None)
    monkeypatch.setattr(replay, "_key", lambda _screen: next(keys))
    monkeypatch.setattr(check, "show_voice_check", lambda _screen, root, session, reserved, url: (
        opened.append((root, session, reserved, url)) or False
    ))
    assert replay.select_replay(_ReplayScreen(), tmp_path, 0, "http://voice.test") == ("saved", False, False)
    assert opened == [(tmp_path, "saved", 0, "http://voice.test")]


def test_terminal_replay_waits_for_voice_and_never_calls_llm(studio_root, monkeypatch):
    import curses
    import studio.terminal_replay as replay
    import studio.terminal_ui as terminal_ui

    keys: queue.Queue[str] = queue.Queue()
    draining, release, opened = threading.Event(), threading.Event(), threading.Event()
    errors = []

    class Screen:
        def keypad(self, _enabled): pass
        def timeout(self, _milliseconds): pass
        def getmaxyx(self): return 24, 80
        def redrawwin(self): pass
        def get_wch(self):
            try:
                return keys.get(timeout=0.02)
            except queue.Empty:
                raise curses.error()

    class Voice:
        on_progress = None
        def drain(self):
            draining.set()
            if not release.wait(5):
                raise TimeoutError("音声の待機が終わりません")
        def cancel(self): pass
        def close(self, *, wait=True): pass

    def forbidden(*_args, **_kwargs):
        raise AssertionError("再生でLLMを呼び出しました")

    monkeypatch.setattr(curses, "raw", lambda: None)
    monkeypatch.setattr(terminal_ui, "initialize_heading_color", lambda _model: 0)
    monkeypatch.setattr(terminal_ui, "initialize_name_colors", lambda: ())
    monkeypatch.setattr(terminal_ui, "draw", lambda *_args: None)
    monkeypatch.setattr("MultiRoleStudio.create_voice_reader", lambda *_args: Voice())
    monkeypatch.setattr(terminal_ui.SessionEngine, "run_turn", forbidden)
    monkeypatch.setattr(replay, "run_replay", lambda *_args: opened.set() or False)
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
        for key in "/replay\n":
            keys.put(key)
        assert draining.wait(5)
        assert not opened.is_set()
        release.set()
        assert opened.wait(5)
    finally:
        release.set()
        keys.put("\x11")
        controller.join(timeout=10)
    assert not controller.is_alive()
    assert not errors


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
    repo_workflows = Path(__file__).resolve().parents[2] / "workflows"
    shutil.copy2(repo_workflows / "discussion.json", workflows / "discussion.json")
    shutil.copy2(repo_workflows / "quiz.json", workflows / "quiz.json")
    ctx = load_session_context("solo", studio_root)
    ctx.workflow_id = "discussion"
    selector = SessionSelector.open(ctx)
    assert selector.choose(ctx) is None
    assert selector.choices == ["", "discussion"]
    assert selector.choose(ctx) == ("solo", "discussion")
    selector.move(-1)
    assert selector.choose(ctx) == ("solo", None)


def test_session_selector_shows_member_models_and_only_shows_voice_when_enabled(studio_root: Path, monkeypatch):
    import studio.terminal_ui as terminal_ui

    org_dir = studio_root / "organizations" / "z_preview"
    org_dir.mkdir()
    (org_dir / "config.json").write_text(
        json.dumps({"talent_ids": ["solo_bot"], "mission": "preview"}),
        encoding="utf-8",
    )
    (org_dir / "model_mapping.json").write_text(
        json.dumps({"solo_bot": {"assistant": "mock", "model": "demo-model"}}),
        encoding="utf-8",
    )
    (org_dir / "voice_mapping.json").write_text(
        json.dumps({"solo_bot": {"speaker": 3, "label": "テストボイス"}}),
        encoding="utf-8",
    )
    ctx = load_session_context("solo", studio_root)
    screens: list[str] = []

    class Screen:
        def move(self, *_args):
            pass

        def clrtoeol(self):
            pass

        def addstr(self, _y, _x, text, *_args):
            screens.append(text)

        def noutrefresh(self):
            pass

    monkeypatch.setattr(terminal_ui.curses, "doupdate", lambda: None)
    without_voice = SessionSelector.open(ctx)
    without_voice.move(1)
    draw_selector(Screen(), without_voice, layout(20, 100, False, 0))
    rendered_without_voice = "".join(screens)
    assert "ソロBot | mock/demo-model" in rendered_without_voice
    assert "テストボイス" not in rendered_without_voice
    assert " | 声" not in rendered_without_voice

    screens.clear()
    with_voice = SessionSelector.open(ctx, include_voice=True)
    with_voice.move(1)
    draw_selector(Screen(), with_voice, layout(20, 100, True, 0))
    member_line = next(line for line in screens if "ソロBot" in line)
    assert member_line.index("ソロBot") < member_line.index("テストボイス") < member_line.index("mock/demo-model")
    header_line = next(line for line in screens if line.startswith("メンバ"))
    assert header_line.index("メンバ") < header_line.index("声") < header_line.index("モデル")


def test_member_table_aligns_name_voice_and_model_columns():
    members = [
        OrganizationMember("短名", "テストボイス", "provider/model-a"),
        OrganizationMember("とても長いメンバ名", "短い声", "provider/a-model-with-a-long-name"),
    ]

    with_voice = _format_member_table(members, include_voice=True, width=60)
    voice_starts = [cell_width(line[:line.index(member.voice)]) for line, member in zip(with_voice[1:], members)]
    model_starts = [cell_width(line[:line.index("provider/")]) for line in with_voice[1:]]
    assert len(set(voice_starts)) == 1
    assert len(set(model_starts)) == 1

    without_voice = _format_member_table(members, include_voice=False, width=60)
    model_starts = [cell_width(line[:line.index("provider/")]) for line in without_voice[1:]]
    assert len(set(model_starts)) == 1


def test_session_selector_shows_workflow_details_below_title_and_instructions(studio_root: Path, monkeypatch):
    import studio.terminal_ui as terminal_ui

    workflows = studio_root / "workflows"
    workflows.mkdir()
    repo_workflows = Path(__file__).resolve().parents[2] / "workflows"
    shutil.copy2(repo_workflows / "discussion.json", workflows / "discussion.json")
    ctx = load_session_context("solo", studio_root)
    selector = SessionSelector.open(ctx)
    assert selector.choose(ctx) is None
    selector.move(1)
    rendered: list[tuple[int, int, str]] = []

    class Screen:
        def move(self, *_args):
            pass

        def clrtoeol(self):
            pass

        def addstr(self, y, x, text, *_args):
            rendered.append((y, x, text))

        def noutrefresh(self):
            pass

    monkeypatch.setattr(terminal_ui.curses, "doupdate", lambda: None)
    draw_selector(Screen(), selector, layout(20, 100, False, 0))

    assert any(y == 0 and "ワークフロー（solo）を選択" in text for y, _x, text in rendered)
    assert any(y == 1 and "Enter: 決定" in text for y, _x, text in rendered)
    assert not any(y < 2 and x > 0 for y, x, _text in rendered)
    detail_text = "".join(text for y, _x, text in rendered if y >= 2)
    assert "ワークフロー情報" in detail_text
    assert "自由討議" in detail_text
    assert "全参加者が serial 順に意見を述べる" in detail_text
    assert "participant: 議論参加者" in detail_text
    assert "ソロBot" not in detail_text


def test_cli_workflow_search_default_and_explicit_overrides(studio_root: Path):
    parser = build_parser()
    ctx = load_session_context("solo", studio_root)
    ctx.workflow = {"web_search_default": True}

    assert parser.parse_args([]).web_search is None
    assert parser.parse_args(["--web-search"]).web_search is True
    assert parser.parse_args(["--no-web-search"]).web_search is False
    assert effective_web_search_for_workflow(ctx, None) is True
    assert effective_web_search_for_workflow(ctx, False) is False
    assert effective_web_search_for_workflow(ctx, True) is True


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


def test_terminal_follow_keeps_playing_answer_visible_and_manual_scroll_pauses_it():
    model = TerminalModel()
    messages = [model.add("話者", f"回答 {index}") for index in range(20)]
    model.voice_messages["active.wav"] = messages[16]
    model.apply(VoiceProgress("play_start", "話者", "読み上げ中", file="active.wav"))

    visible = model.visible(79, 8)
    assert "回答 16" in "\n".join(visible)
    assert model.top > 0

    model.follow, model.top = False, 0
    visible = model.visible(79, 8)
    assert "回答 16" not in "\n".join(visible)
    assert model.top == 0

    model.follow = True
    assert "回答 16" in "\n".join(model.visible(79, 8))


def test_live_follows_progress_within_long_answer(monkeypatch):
    import studio.terminal_ui as terminal_ui

    model = TerminalModel()
    text = "\n".join(f"行 {index:02}" for index in range(40))
    message = model.add("話者", text)
    model.voice_messages["active.wav"] = message
    model.apply(VoiceProgress(
        "play_start", "a", "話者", "文" * 100, file="active.wav", timestamp=100,
        char_offset=0, char_total=100, duration=20,
    ))
    monkeypatch.setattr(terminal_ui.time, "monotonic", lambda: 100)
    assert "話者: 行 00" in model.visible(79, 8)
    monkeypatch.setattr(terminal_ui.time, "monotonic", lambda: 110)
    assert "行 20" in model.visible(79, 8)
    model.follow, model.top = False, 0
    monkeypatch.setattr(terminal_ui.time, "monotonic", lambda: 118)
    assert "話者: 行 00" in model.visible(79, 8)
    model.follow = True
    assert "行 36" in model.visible(79, 8)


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


def test_timeline_matches_web_lane_order_and_labels():
    timeline = TerminalTimeline()
    engine_a = "http://192.168.10.101:50021"
    engine_b = "http://192.168.10.102:50021"
    timeline.apply(EngineEvent("ui_voice_engines", {"engines": [engine_a, engine_b]}), 9)
    timeline.apply(EngineEvent("turn_start", {}), 10)
    timeline.apply(EngineEvent("phase_start", {"phase_type": "serial"}), 10)
    timeline.apply(EngineEvent("step_start", {"talent_id": "m", "display_name": "みどり"}), 11)
    timeline.apply(EngineEvent("step_done", {"talent_id": "m"}), 14)
    timeline.apply(EngineEvent("step_start", {"talent_id": "a", "display_name": "あかり"}), 15)
    timeline.apply(VoiceProgress("play_start", "m", "みどり"), 16)
    timeline.apply(VoiceProgress("synth_start", "a", "あかり", engine=engine_b), 17)
    timeline.apply(VoiceProgress("synth_start", "m", "みどり", engine=engine_a), 18)
    lines = timeline.lines(140, 20)
    lanes = [line for line in lines if "|" in line]
    assert [line.split("|")[0].strip() for line in lanes] == [
        "LLM 回答", "192.168.10.101", "192.168.10.102", "スピーカー再生",
    ]
    assert "みどり" in lanes[0] and "あかり" in lanes[0]
    assert ">" in lanes[0] and ">" in lanes[1] and ">" in lanes[2] and ">" in lanes[3]
    assert not any(line.startswith(("合成1:", "合成2:")) for line in lines)
    timeline.apply(EngineEvent("step_done", {"talent_id": "a"}), 19)
    timeline.apply(VoiceProgress("synth_stop", "a", "あかり", engine=engine_b), 20)
    timeline.apply(VoiceProgress("synth_stop", "m", "みどり", engine=engine_a), 20)
    timeline.apply(VoiceProgress("play_stop", "m", "みどり"), 20)
    timeline.apply(EngineEvent("ui_turn_done", {}), 21)
    assert not timeline.active
    assert "10.0秒" in timeline.lines(60, 100)[0]


def test_timeline_hides_roles_in_live_and_replay_bars(tmp_path):
    from studio.terminal_replay import ReplayPlan, ReplaySpan, _timeline_render

    timeline = TerminalTimeline()
    timeline.apply(EngineEvent("turn_start", {}), 0)
    timeline.apply(EngineEvent("step_start", {"talent_id": "a", "display_name": "あかり（司会）"}), 1)
    timeline.apply(EngineEvent("step_done", {"talent_id": "a"}), 5)
    live = next(line for line in timeline.lines(100, 5) if line.startswith("LLM 回答"))
    plan = ReplayPlan("s", "", tmp_path, [], [ReplaySpan("LLM回答", "あかり（司会）", 1, 5)],
                      [], [], [], 5, True, {})
    replay = next(line.text for line in _timeline_render(plan, 5, 100) if line.text.startswith("LLM 回答"))
    for line in (live, replay):
        assert "あかり" in line
        assert "司会" not in line
        assert line.split("|")[0].strip() == "LLM 回答"


def test_timeline_zoom_follows_and_scrolls_without_compressing():
    import curses
    from studio.terminal_ui import TimelineViewport

    timeline = TerminalTimeline()
    timeline.started = 0
    for label, start, end in [("A", 0, 10), ("B", 45, 55), ("C", 80, 90)]:
        timeline.start(label, "LLM回答", label, start)
        timeline.stop(label, end)
    timeline.start("D", "LLM回答", "D", 95)
    viewport = TimelineViewport()
    assert viewport.interval(100) == (0, 100)
    assert viewport.handle(curses.KEY_F8, 100)
    assert viewport.interval(100) == (50, 100)
    lines = timeline.lines(100, 100)
    zoomed = timeline.render(100, 100, viewport)
    assert "0.0〜100.0" in lines[0]
    assert "50.0〜100.0" in zoomed[0].text
    lane = next(line.text for line in zoomed if line.text.startswith("LLM 回答"))
    assert all(name in lane for name in ("B", "C", "D"))
    assert "A" not in lane and ">" in lane
    viewport.handle("\x02", 100)
    assert viewport.interval(100) == (25, 75)
    assert viewport.interval(200) == (25, 75)
    lane = next(line.text for line in timeline.render(100, 200, viewport) if line.text.startswith("LLM 回答"))
    assert "B" in lane and "C" not in lane and "D" not in lane and ">" not in lane
    viewport.handle(curses.KEY_F11, 200)
    assert viewport.interval(200) == (150, 200)
    viewport.handle(curses.KEY_F7, 200)
    assert viewport.interval(200) == (100, 200)
    viewport.handle(curses.KEY_F7, 200)
    assert viewport.interval(200) == (0, 200)


def test_timeline_zoom_clips_open_replay_bars(tmp_path):
    import curses
    from studio.terminal_replay import ReplayPlan, ReplaySpan, _timeline_render
    from studio.terminal_ui import TimelineViewport

    plan = ReplayPlan("s", "", tmp_path, [], [ReplaySpan("LLM回答", "A", 0, 200)],
                      [], [], [], 200, True, {})
    viewport = TimelineViewport()
    viewport.handle(curses.KEY_F8, 100)
    viewport.handle("\x02", 100)
    viewport.handle("\x02", 100)
    lines = _timeline_render(plan, 100, 100, viewport)
    lane = next(line.text for line in lines if line.text.startswith("LLM 回答"))
    assert "0.0〜50.0" in lines[0].text
    assert "A" in lane and ">" not in lane
    viewport.handle("\x06", 100)
    viewport.handle("\x06", 100)
    lane = next(line.text for line in _timeline_render(plan, 100, 100, viewport) if line.text.startswith("LLM 回答"))
    assert ">" in lane
    assert viewport.left is None


def test_replay_timeline_zoom_keeps_arrow_keys_for_utterances(tmp_path, monkeypatch):
    import curses
    import types
    import studio.terminal_replay as replay

    plan = replay.ReplayPlan(
        "s", "", tmp_path, [], [], [replay.ReplayPlay(5, 6, "01_a.wav"), replay.ReplayPlay(10, 11, "02_a.wav")],
        [], [], 20, True, {},
    )
    keys = iter([curses.KEY_F5, curses.KEY_F8, curses.KEY_RIGHT,
                 "\x02", "\x06", "\x02", curses.KEY_F11, "\x1b"])
    frames = []

    class Screen:
        def getmaxyx(self): return 24, 100
        def get_wch(self): return next(keys)

    monkeypatch.setattr(replay, "time", types.SimpleNamespace(monotonic=lambda: 0.0))
    monkeypatch.setattr(replay, "_find_player", lambda: None)
    monkeypatch.setattr(curses, "termattrs", lambda: 0)
    monkeypatch.setattr(replay, "_draw_lines", lambda _s, lines, *_args: frames.append(lines))
    assert not replay.show_replay(Screen(), plan, 0)
    assert any("2.4〜4.7" in line for line in frames[2])
    assert any("2.6〜5.0" in line for line in frames[3])
    assert any("1.5〜3.8" in line for line in frames[4])
    assert any("2.6〜5.0" in line for line in frames[5])
    assert any("1.5〜3.8" in line for line in frames[6])
    assert any("2.6〜5.0" in line for line in frames[7])


def test_timeline_reconstructs_overlapping_parallel_answers_after_completion():
    timeline = TerminalTimeline()
    timeline.apply(EngineEvent("turn_start", {}), 10)
    timeline.apply(EngineEvent("phase_start", {"phase_type": "parallel"}), 11)
    timeline.apply(EngineEvent("step_start", {"talent_id": "a", "display_name": "あかり"}), 20)
    assert not timeline.spans
    timeline.apply(EngineEvent("step_done", {
        "talent_id": "a", "display_name": "あかり", "elapsed": 8.0,
    }), 20)
    timeline.apply(EngineEvent("step_start", {"talent_id": "b", "display_name": "みどり"}), 20)
    timeline.apply(EngineEvent("step_done", {
        "talent_id": "b", "display_name": "みどり", "elapsed": 6.0,
    }), 20)
    lanes = [line for line in timeline.lines(100, 20) if "|" in line]
    assert lanes[0].startswith("LLM 回答") and "あかり" in lanes[0]
    assert not lanes[1].split("|")[0].strip() and "みどり" in lanes[1]
    assert lanes[2].startswith("スピーカー再生")


def test_timeline_keeps_adjacent_engine_activity_on_one_row():
    timeline = TerminalTimeline()
    engine = "http://192.168.1.41:50021"
    timeline.apply(EngineEvent("ui_voice_engines", {"engines": [engine]}), 100)
    timeline.apply(EngineEvent("turn_start", {}), 100)
    timeline.apply(EngineEvent("step_start", {"talent_id": "a", "display_name": "A"}), 100)
    timeline.apply(VoiceProgress("synth_start", "a", "A", engine=engine), 101)
    timeline.apply(VoiceProgress("synth_stop", "a", "A", engine=engine), 101.1)
    timeline.apply(VoiceProgress("synth_start", "b", "B", engine=engine), 101.1)
    timeline.apply(VoiceProgress("synth_stop", "b", "B", engine=engine), 101.2)
    lanes = [line for line in timeline.lines(80, 200) if "|" in line]
    assert [line.split("|")[0].strip() for line in lanes] == [
        "LLM 回答", "192.168.1.41", "スピーカー再生",
    ]


def test_timeline_groups_playback_by_utterance_and_keeps_long_gaps():
    timeline = TerminalTimeline()
    timeline.apply(EngineEvent("turn_start", {}), 100)
    for kind, file, when in [
        ("play_start", "01_a.wav", 101), ("play_stop", "01_a.wav", 104),
        ("play_start", "01_a.wav", 104.1), ("play_stop", "01_a.wav", 107),
        ("play_start", "01_a.wav", 109), ("play_stop", "01_a.wav", 112),
        ("play_start", "02_a.wav", 113), ("play_stop", "02_a.wav", 116),
    ]:
        timeline.apply(VoiceProgress(kind, "a", "あかり", file=file), when)
    spans = [span for span in timeline.spans if span.lane == "再生"]
    assert [(span.start, span.end, span.label) for span in spans] == [
        (101, 107, "あかり"), (109, 112, ""), (113, 116, "あかり"),
    ]
    playback = next(line for line in timeline.lines(160, 117) if line.startswith("スピーカー再生"))
    assert playback.count("あかり") == 2
    assert "  " in playback.split("|")[1]


def test_timeline_uses_playback_event_time_when_delivery_is_delayed(monkeypatch):
    monkeypatch.setattr("studio.terminal_ui.time.monotonic", lambda: 200.0)
    model = TerminalModel()
    model.timeline.apply(EngineEvent("turn_start", {}), 100)
    model.apply(VoiceProgress("play_start", "a", "あかり", file="01_a.wav", timestamp=101))
    model.apply(VoiceProgress("play_stop", "a", "あかり", file="01_a.wav", timestamp=104))
    model.apply(VoiceProgress("play_start", "a", "あかり", file="01_a.wav", timestamp=110))
    model.apply(VoiceProgress("play_stop", "a", "あかり", file="01_a.wav", timestamp=112))
    spans = [span for span in model.timeline.spans if span.lane == "再生"]
    assert [(span.start, span.end) for span in spans] == [(101, 104), (110, 112)]


def test_timeline_displays_engine_hostname_and_wraps_long_addresses():
    timeline = TerminalTimeline()
    timeline.apply(EngineEvent("ui_voice_engines", {
        "engines": ["http://voice.example.com:50021", "http://[2001:db8:1234:5678:9abc:def0:1234:5678]:50021"],
    }), 10)
    lines = timeline.lines(39, 10)
    assert any(line.startswith("voice.example.com") and "|" in line for line in lines)
    ipv6 = next(i for i, line in enumerate(lines) if line.startswith("[2001:"))
    assert "|" in lines[ipv6]
    assert lines[ipv6].split("|")[0].strip() + lines[ipv6 + 1] == "[2001:db8:1234:5678:9abc:def0:1234:5678]"


def test_terminal_timeline_toggle_works_during_generation(studio_root: Path, monkeypatch):
    import curses
    import studio.terminal_ui as terminal_ui

    keys: queue.Queue[str | int] = queue.Queue()
    snapshots: queue.Queue[tuple[bool, bool, bool]] = queue.Queue()
    started, release, panned = threading.Event(), threading.Event(), threading.Event()
    errors: list[BaseException] = []
    received: list[str] = []

    class Screen:
        def keypad(self, _enabled):
            pass

        def timeout(self, _milliseconds):
            pass

        def getmaxyx(self):
            return 20, 80

        def get_wch(self):
            try:
                return keys.get(timeout=0.02)
            except queue.Empty:
                raise curses.error()

    def run_turn(_self, text, **_kwargs):
        received.append(text)
        yield EngineEvent("turn_start", {"turn": 1})
        yield EngineEvent("step_start", {"talent_id": "a", "display_name": "A"})
        started.set()
        assert release.wait(timeout=5)

    def capture_draw(_screen, model, *_args):
        snapshots.put((model.show_timeline, bool(model.generating), model.timeline_viewport.seconds is not None))

    handle_viewport = terminal_ui.TimelineViewport.handle

    def handle_key(viewport, key, end):
        handled = handle_viewport(viewport, key, end)
        if key == "\x06" and handled:
            panned.set()
        return handled

    monkeypatch.setattr(terminal_ui.SessionEngine, "run_turn", run_turn)
    monkeypatch.setattr(terminal_ui.TimelineViewport, "handle", handle_key)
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

    def wait_for(expected):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                if snapshots.get(timeout=0.1) == expected:
                    return
            except queue.Empty:
                continue
        pytest.fail(f"画面が {expected} になりませんでした")

    worker = threading.Thread(target=run)
    worker.start()
    try:
        for key in "test\n":
            keys.put(key)
        assert started.wait(timeout=5)
        wait_for((False, True, False))
        keys.put(curses.KEY_F5)
        wait_for((True, True, False))
        keys.put(curses.KEY_F8)
        wait_for((True, True, True))
        keys.put("\x06")
        assert panned.wait(timeout=5)
        keys.put("\x14")
        wait_for((False, True, True))
        assert received == ["test"]
    finally:
        release.set()
        keys.put("\x11")
        worker.join(timeout=10)
    assert not worker.is_alive()
    assert not errors


def test_terminal_timeline_follows_call_session(studio_root: Path, monkeypatch):
    import curses
    import studio.terminal_ui as terminal_ui

    shutil.copytree(studio_root / "organizations" / "solo", studio_root / "organizations" / "z_other")
    keys: queue.Queue[str] = queue.Queue()
    snapshots: queue.Queue[tuple[str, bool, int, int]] = queue.Queue()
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

    def capture_draw(_screen, model, _size, _text, _cursor, _heading, _colors, ctx, _switching):
        snapshots.put((ctx.org_id, model.busy, id(model.timeline), len(model.timeline.spans)))

    monkeypatch.setattr(curses, "raw", lambda: None)
    monkeypatch.setattr(terminal_ui, "initialize_heading_color", lambda _model: 0)
    monkeypatch.setattr(terminal_ui, "initialize_name_colors", lambda: ())
    monkeypatch.setattr(terminal_ui, "draw", capture_draw)
    monkeypatch.setattr(terminal_ui, "draw_call_form", lambda *_args: None)
    args = argparse.Namespace(
        voice=False, voicevox_url=None, stream=False, no_user_context=True,
        no_user_context_rag=True, web_search=False, mapping=None, reserve_lines=1,
    )

    def run():
        try:
            terminal_ui.run_terminal(Screen(), load_session_context("solo", studio_root), args)
        except BaseException as exc:
            errors.append(exc)

    def wait_for(org):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                snapshot = snapshots.get(timeout=0.1)
            except queue.Empty:
                continue
            if snapshot[0] == org and not snapshot[1] and snapshot[3]:
                return snapshot
        pytest.fail(f"{org} のタイムラインが表示されませんでした")

    def send(text):
        for key in text:
            keys.put(key)

    worker = threading.Thread(target=run)
    worker.start()
    try:
        send("parent\n")
        parent = wait_for("solo")
        send("/call z_other -\n\ntopic\n\n")
        child = wait_for("z_other")
        assert child[2] != parent[2]
        send("/return\n")
        restored = wait_for("solo")
        assert restored[2:] == parent[2:]
    finally:
        keys.put("\x11")
        worker.join(timeout=10)
    assert not worker.is_alive()
    assert not errors


@pytest.mark.parametrize("voice", [False, True])
def test_timeline_view_keeps_input_and_voice_status(monkeypatch, voice):
    class Screen:
        def __init__(self):
            self.written: dict[int, str] = {}

        def move(self, y, x):
            assert 0 <= y < 19
            assert 0 <= x < 80

        def clrtoeol(self):
            pass

        def addstr(self, y, x, text, *_args):
            assert x + cell_width(text) < 80
            self.written[y] = text

        def noutrefresh(self):
            pass

    monkeypatch.setattr("studio.terminal_ui.curses.doupdate", lambda: None)
    monkeypatch.setattr("studio.terminal_ui.curses.termattrs", lambda: 0)
    screen = Screen()
    model = TerminalModel()
    model.show_timeline = True
    model.apply(EngineEvent("turn_start", {}))
    model.apply(EngineEvent("step_start", {"talent_id": "a", "display_name": "あかり"}))
    draw(screen, model, layout(20, 80, voice, 1), "質問", 2)
    lines = list(screen.written.values())
    assert any("[タイムライン]" in line for line in lines)
    assert any("LLM 回答" in line and ">" in line for line in lines)
    assert any("> 質問" in line for line in lines)
    assert any("[読み上げ]" in line for line in lines) == voice


@pytest.mark.parametrize("use_color", [False, True])
def test_timeline_colors_only_activity_bars(monkeypatch, use_color):
    class Screen:
        def __init__(self):
            self.writes: list[tuple[int, int, str, int]] = []

        def move(self, y, x):
            assert 0 <= y < 19 and 0 <= x < 80

        def clrtoeol(self):
            pass

        def addstr(self, y, x, text, attr=0):
            assert x + cell_width(text) < 80
            self.writes.append((y, x, text, attr))

        def noutrefresh(self):
            pass

    monkeypatch.setattr("studio.terminal_ui.curses.doupdate", lambda: None)
    monkeypatch.setattr("studio.terminal_ui.curses.termattrs", lambda: 0)
    monkeypatch.setattr("studio.terminal_ui.time.monotonic", lambda: 20.0)
    model = TerminalModel()
    model.show_timeline = True
    timeline = model.timeline
    timeline.apply(EngineEvent("ui_voice_engines", {"engines": ["http://192.168.1.1:50021"]}), 10)
    timeline.apply(EngineEvent("turn_start", {}), 10)
    timeline.apply(EngineEvent("step_start", {"talent_id": "a", "display_name": "あかり"}), 11)
    timeline.apply(VoiceProgress("synth_start", "a", "あかり", engine="http://192.168.1.1:50021"), 13)
    timeline.apply(VoiceProgress("play_start", "a", "あかり"), 15)
    colors = (0x100, 0x200, 0x300, 0x400, 0x500, 0x600) if use_color else ()
    screen = Screen()
    draw(screen, model, layout(20, 80, True, 1), "", 0, name_colors=colors)
    colored = [entry for entry in screen.writes if entry[3]]
    if not use_color:
        assert not colored
        assert any("192.168.1.1" in text for _, _, text, _ in screen.writes)
    else:
        assert [attr for _, _, _, attr in colored] == [colors[3], colors[0], colors[4]]
        assert all(x > 0 and ">" in text for _, x, text, _ in colored)
        assert all("あかり" in text for _, _, text, _ in colored)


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
def test_terminal_replay_in_pty_without_timeline(studio_root: Path):
    import fcntl
    import termios

    _replay_fixture(studio_root)
    log = studio_root / "sessions" / "saved.jsonl"
    original = log.read_bytes()
    master, slave = os.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 100, 0, 0))
    process = subprocess.Popen(
        [sys.executable, str(Path(__file__).parents[2] / "MultiRoleStudioCLI.py"), "--root", str(studio_root)],
        stdin=slave, stdout=slave, stderr=slave,
        env={**os.environ, "TERM": "xterm-256color", "LC_ALL": "C.UTF-8"}, close_fds=True,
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
        os.write(master, b"/replay\n")
        wait_for("組織で絞り込み", start)
        start = len(captured)
        os.write(master, b"\n")
        wait_for("ワークフローで絞り込み", start)
        start = len(captured)
        os.write(master, b"\n")
        wait_for("再生するセッション", start)
        start = len(captured)
        os.write(master, b"\n")
        wait_for("元の回答", start)
        start = len(captured)
        os.write(master, b"\x1b")
        wait_for("MultiRoleStudioCLI", start)
        os.write(master, b"\x11")
        process.wait(timeout=20)
        assert process.returncode == 0
        assert log.read_bytes() == original
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)
        os.close(master)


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
        start = len(captured)
        os.write(master, b"\x1b[15~")
        wait_for("タイムライン", start)
        start = len(captured)
        os.write(master, b"\x14")
        wait_for("会話", start)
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
        menu_start = len(captured)
        send(b"\n", "ワークフロー")
        wait_for("直接送信", menu_start)
        # reviewer 未割当の discussion は solo では一覧に出ない（選べない）
        assert "自由討議".encode() not in captured[menu_start:]
        send(b"\x1b", "[組織")
        send(b"\x1b", "会話")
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
