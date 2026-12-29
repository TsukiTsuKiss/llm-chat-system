"""VOICEVOX 読み上げ（studio/voice.py）のテスト。"""

from __future__ import annotations

import io
import json
import urllib.error
import wave
from pathlib import Path

import pytest

from studio import voice
from studio.engine import EngineEvent
from studio.voice import VoiceReader, clean_for_speech, join_wavs, load_voice_mapping, split_for_speech


def test_clean_for_speech_strips_markdown():
    text = "**今日の日付**\n- [記事](https://example.com/a) です。https://example.com/b\n1. 次の項目"
    assert clean_for_speech(text) == "今日の日付\n記事 です。\n次の項目"


def test_clean_for_speech_skips_only_search_citation_markers():
    text = "記事です【1†L16-L24】【2✝L7】。別の記事【12†L3-L4】。\n【重要】 【1†補足】 [1]"
    assert clean_for_speech(text) == "記事です。別の記事。\n【重要】 【1†補足】 [1]"


def test_voice_reader_does_not_read_citation_or_modify_event(tmp_path: Path, monkeypatch):
    calls = []
    monkeypatch.setattr(voice, "synthesize", lambda text, *_args: calls.append(text) or _wav(b"\x01\x00"))
    reader = VoiceReader(tmp_path, {"a": {"speaker": 1}}, play=False)
    reader.handle(EngineEvent("session_start", {"session_id": "citation"}))
    event = EngineEvent("step_done", {"talent_id": "a", "text": "記事です【1†L16-L24】。"})
    reader.handle(event)
    reader.close()
    assert calls == ["記事です。"]
    assert event.payload["text"] == "記事です【1†L16-L24】。"


def test_load_voice_mapping_falls_back_to_example(tmp_path: Path):
    org = tmp_path / "organizations" / "demo"
    org.mkdir(parents=True)
    (org / "voice_mapping.example.json").write_text(
        json.dumps({"a": {"speaker": 3}, "b": {"speaker": "x"}, "c": "bad"}), encoding="utf-8"
    )
    assert load_voice_mapping(tmp_path, "demo") == {"a": {"speaker": 3}}
    assert load_voice_mapping(tmp_path, "missing") == {}


def test_voice_reader_saves_mapped_talents_only(tmp_path: Path, monkeypatch):
    calls: list[tuple[str, int]] = []

    def fake_synthesize(text, entry, base_url=voice.DEFAULT_BASE_URL):
        calls.append((text, entry["speaker"]))
        return b"RIFF"

    monkeypatch.setattr(voice, "synthesize", fake_synthesize)
    reader = VoiceReader(tmp_path, {"akari": {"speaker": 14}}, play=False)
    reader.handle(EngineEvent("session_start", {"session_id": "s1"}))
    reader.handle(EngineEvent("step_done", {"talent_id": "midori", "text": "進行表"}))
    reader.handle(EngineEvent("step_done", {"talent_id": "akari", "text": "**おはようございます**"}))
    reader.close()

    assert calls == [("おはようございます", 14)]
    assert (tmp_path / "sessions" / "audio" / "s1" / "01_akari.wav").read_bytes() == b"RIFF"


def test_voice_reader_when_action_reads_only_matching_step(tmp_path: Path, monkeypatch):
    calls: list[str] = []

    def fake_synthesize(text, entry, base_url=voice.DEFAULT_BASE_URL):
        calls.append(text)
        return _wav(b"\x01\x00")

    monkeypatch.setattr(voice, "synthesize", fake_synthesize)
    mapping = {"midori": {"speaker": 2, "when_action": "放送後"}}
    reader = VoiceReader(tmp_path, mapping, play=False)
    reader.handle(EngineEvent("session_start", {"session_id": "s4"}))
    reader.handle(EngineEvent("step_start", {"talent_id": "midori", "action": "放送前。進行表を作る"}))
    reader.handle(EngineEvent("step_done", {"talent_id": "midori", "text": "進行表"}))
    reader.handle(EngineEvent("step_start", {"talent_id": "midori", "action": "放送後の点検"}))
    reader.handle(EngineEvent("step_done", {"talent_id": "midori", "text": "**ディレクター点検**\n- 数字が未確認です。"}))
    reader.close()

    assert calls == ["ディレクター点検", "数字が未確認です。"]
    assert (tmp_path / "sessions" / "audio" / "s4" / "01_midori.wav").exists()


def test_voice_progress_reports_chunk_only_when_playback_starts(tmp_path: Path, monkeypatch):
    import threading

    progress = []
    queued = []
    playing = threading.Event()
    release = threading.Event()
    monkeypatch.setattr(voice, "_find_player", lambda: ["fake-player"])
    monkeypatch.setattr(voice, "split_for_speech", lambda _text: ["first。", "second。"])
    monkeypatch.setattr(voice, "synthesize", lambda *_args: _wav(b"\x01\x00" * 2400))

    def play(_self, _wav):
        playing.set()
        assert release.wait(timeout=5)

    monkeypatch.setattr(VoiceReader, "_play_one", play)
    reader = VoiceReader(tmp_path, {"a_bot": {"speaker": 1}}, on_progress=progress.append)
    reader.on_queued = lambda talent_id, file: queued.append((talent_id, file))
    try:
        reader.handle(EngineEvent("session_start", {"session_id": "progress"}))
        reader.handle(EngineEvent("step_done", {"talent_id": "a_bot", "display_name": "話す人", "text": "test"}))
        assert queued == [("a_bot", "01_a_bot.wav")]
        assert playing.wait(timeout=5)
        starts = [event for event in progress if event.kind == "play_start"]
        assert [(event.talent_id, event.name, event.text) for event in starts] == [("a_bot", "話す人", "first。")]
    finally:
        release.set()
        reader.close()
    assert [event.text for event in progress if event.kind == "play_start"] == ["first。", "second。"]
    starts = [event for event in progress if event.kind == "play_start"]
    assert [(event.char_offset, event.char_total) for event in starts] == [(0, 13), (6, 13)]
    assert all(event.duration > 0 for event in starts)
    assert len([event for event in progress if event.kind == "play_stop"]) == 2
    assert len([event for event in progress if event.kind == "synth_start"]) == 2
    assert len([event for event in progress if event.kind == "synth_stop"]) == 2
    playback = [event for event in progress if event.kind in ("play_start", "play_stop")]
    assert [event.file for event in playback] == ["01_a_bot.wav"] * 4
    assert all(event.timestamp is not None for event in playback)
    assert all(
        a.timestamp is not None and b.timestamp is not None and a.timestamp <= b.timestamp
        for a, b in zip(playback, playback[1:])
    )


def test_browser_first_segment_is_ready_before_remaining_synthesis(tmp_path: Path, monkeypatch):
    import threading

    from studio.session_report import read_jsonl
    from studio.voice_timeline import playback_model
    from studio.web_ui import WebSession, audio_started_update, audio_finished_update, next_audio_update

    release = threading.Event()
    first_ready = threading.Event()
    second_ready = threading.Event()
    segments: list[voice.AudioSegment] = []
    first_wav = _wav(b"\x01\x00" * 24000)
    second_wav = _wav(b"\x02\x00" * 24000)
    monkeypatch.setattr(voice, "split_for_speech", lambda _text: ["first。", "second。"])

    def synthesize(text, *_args):
        if text == "second。":
            assert release.wait(timeout=5)
            return second_wav
        return first_wav

    def push(segment):
        segments.append(segment)
        first_ready.set()
        if len(segments) == 2:
            second_ready.set()

    monkeypatch.setattr(voice, "synthesize", synthesize)
    reader = VoiceReader(tmp_path, {"a": {"speaker": 1}}, play=False, on_segment=push)
    path = tmp_path / "sessions" / "audio" / "early" / "01_a.wav"
    try:
        reader.handle(EngineEvent("session_start", {"session_id": "early"}))
        reader.handle(EngineEvent("step_done", {"talent_id": "a", "text": "first。second。"}))
        assert first_ready.wait(timeout=5)
        assert len(segments) == 1
        assert segments[0].wav == first_wav
        assert path.read_bytes() == first_wav
        relay = voice.AudioRelay()
        relay.timeline = reader.timeline
        session = WebSession(root=tmp_path, relay=relay, voice_enabled=True)
        relay.push(segments[0], 4)
        audio, playing = next_audio_update(session)
        assert audio[0] == 24000 and len(audio[1]) == 24000
        assert playing == "1:4:0.000000:0.461538"
        assert relay.playing_tag == (4, 0.0, 6 / 13)
        audio_started_update(session)
        audio_finished_update(session)
        release.set()
        assert second_ready.wait(timeout=5)
        assert len(segments) == 2
        assert segments[1].wav == second_wav
        assert segments[1].offset == 1.0
        assert path.read_bytes() == join_wavs([first_wav, second_wav])
        relay.push(segments[1], 4)
        audio, playing = next_audio_update(session)
        assert audio[0] == 24000 and len(audio[1]) == 24000
        assert playing.endswith(":4:0.461538:1.000000")
        audio_started_update(session)
        audio_finished_update(session)
    finally:
        release.set()
        reader.close()

    events = read_jsonl(path.parent / "timeline.jsonl")
    plays = playback_model(events)["plays"]
    assert [play["offset"] for play in plays] == [0.0, 1.0]
    assert len(plays) == 2


@pytest.mark.parametrize("stream", [True, False])
def test_web_stream_prepares_speech_before_answer_without_early_playback(studio_root: Path, monkeypatch, stream):
    import threading

    from studio import engine, web_ui
    from studio.loader import load_session_context
    from studio.web_ui import WebSession, handle_chat_submit

    talent_id = load_session_context("solo", studio_root).org["talent_ids"][0]
    (studio_root / "organizations" / "solo" / "voice_mapping.json").write_text(
        json.dumps({talent_id: {"speaker": 1}}), encoding="utf-8"
    )
    release, first_synth, synthesizing, completed = threading.Event(), threading.Event(), threading.Event(), threading.Event()
    calls: list[str] = []
    errors: list[BaseException] = []
    wav = _wav(b"\x01\x00" * 24)

    def invoke(_talent_id, _step_number, *, stream, on_chunk, **_kwargs):
        if stream:
            on_chunk("最")
            on_chunk("初。続")
            on_chunk("き。")
        assert release.wait(timeout=10)
        return engine.InvokeResultShim("最初。続き。", stream=stream)

    def synthesize(text, *_args):
        calls.append(text)
        first_synth.set()
        if len(calls) == 2:
            synthesizing.set()
        return wav

    monkeypatch.setattr(engine, "invoke_mock_step", invoke)
    monkeypatch.setattr(voice, "synthesize", synthesize)
    monkeypatch.setattr(web_ui, "engine_available", lambda _url=None: True)
    session = WebSession(root=studio_root)

    def run():
        try:
            list(handle_chat_submit(session, "質問", org_id="solo", workflow_value="", stream=stream, temperature=0.7, voice=True))
        except BaseException as exc:
            errors.append(exc)
        finally:
            completed.set()

    thread = threading.Thread(target=run)
    thread.start()
    try:
        if stream:
            assert synthesizing.wait(timeout=10)
            assert calls == ["最初。", "続き。"]
            assert not completed.is_set()
            assert session.relay is not None and session.relay.next_if_idle() is None
        else:
            assert not first_synth.wait(timeout=0.5)
        release.set()
        assert completed.wait(timeout=10)
        assert not errors
        assert session.voice is not None
        session.voice.drain()
        assert session.relay is not None
        first = session.relay.next_if_idle()
        assert isinstance(first, voice.AudioSegment)
        assert first.path.read_bytes() == (join_wavs([wav, wav]) if stream else wav)
        assert calls == (["最初。", "続き。"] if stream else ["最初。続き。"])
    finally:
        release.set()
        thread.join(timeout=10)
        session.close_voice()


def test_stream_speech_discards_changed_text_after_final_cleanup(tmp_path: Path, monkeypatch):
    import threading

    ready = threading.Event()
    calls: list[str] = []
    wavs = {"下書き。": _wav(b"\x01\x00" * 24), "本文。": _wav(b"\x02\x00" * 24)}

    def synthesize(text, *_args):
        calls.append(text)
        ready.set()
        return wavs[text]

    monkeypatch.setattr(voice, "synthesize", synthesize)
    segments: list[voice.AudioSegment] = []
    reader = VoiceReader(tmp_path, {"a": {"speaker": 1}}, play=False, on_segment=segments.append)
    try:
        reader.handle(EngineEvent("session_start", {"session_id": "final"}))
        reader.handle(EngineEvent("step_start", {"talent_id": "a"}))
        reader.begin_stream_speech("a")
        reader.stream_speech_chunk("a", "下書き。")
        assert ready.wait(timeout=5)
        assert segments == []
        reader.handle(EngineEvent("step_done", {"talent_id": "a", "text": "本文。"}))
        reader.drain()
        assert calls == ["下書き。", "本文。"]
        assert len(segments) == 1 and segments[0].wav == wavs["本文。"]
    finally:
        reader.close()


def test_stream_speech_continues_across_headings_and_reuses_all_chunks(tmp_path: Path, monkeypatch):
    import threading

    text = "最初の文。次の文。\n\n---\n\n### 1. 見出し\n- 内容です。次もあります。"
    expected = split_for_speech(clean_for_speech(text), limit=1)
    calls: list[str] = []
    ready = threading.Event()
    segments: list[voice.AudioSegment] = []

    def synthesize(chunk, *_args):
        calls.append(chunk)
        if len(calls) == len(expected):
            ready.set()
        return _wav(b"\x01\x00" * 24)

    monkeypatch.setattr(voice, "synthesize", synthesize)
    reader = VoiceReader(tmp_path, {"a": {"speaker": 1}}, play=False, on_segment=segments.append)
    try:
        reader.handle(EngineEvent("session_start", {"session_id": "headings"}))
        reader.handle(EngineEvent("step_start", {"talent_id": "a"}))
        reader.begin_stream_speech("a")
        for piece in (text[:5], text[5:20], text[20:]):
            reader.stream_speech_chunk("a", piece)
        assert ready.wait(timeout=5)
        assert calls == expected
        assert segments == []
        reader.handle(EngineEvent("step_done", {"talent_id": "a", "text": text}))
        reader.drain()
        assert calls == expected
        assert len(segments) == 2
    finally:
        reader.close()


def test_stream_speech_stops_at_code_block_but_keeps_prepared_prefix(tmp_path: Path, monkeypatch):
    import threading

    ready = threading.Event()
    calls: list[str] = []

    def synthesize(chunk, *_args):
        calls.append(chunk)
        ready.set()
        return _wav(b"\x01\x00" * 24)

    monkeypatch.setattr(voice, "synthesize", synthesize)
    reader = VoiceReader(tmp_path, {"a": {"speaker": 1}}, play=False)
    try:
        reader.handle(EngineEvent("session_start", {"session_id": "code"}))
        reader.handle(EngineEvent("step_start", {"talent_id": "a"}))
        reader.begin_stream_speech("a")
        reader.stream_speech_chunk("a", "最初。```秘密。")
        reader.stream_speech_chunk("a", "さらに秘密。```\n次。")
        assert ready.wait(timeout=5)
        reader.handle(EngineEvent("step_done", {"talent_id": "a", "text": "最初。```秘密。さらに秘密。```\n次。"}))
        reader.drain()
        assert calls == ["最初。", "次。"]
    finally:
        reader.close()


def test_stream_speech_cancels_pending_chunks_on_step_error(tmp_path: Path, monkeypatch):
    import threading

    started, release = threading.Event(), threading.Event()
    calls: list[str] = []
    segments: list[voice.AudioSegment] = []

    def synthesize(text, *_args):
        calls.append(text)
        started.set()
        assert release.wait(timeout=5)
        return _wav(b"\x01\x00" * 24)

    monkeypatch.setattr(voice, "synthesize", synthesize)
    reader = VoiceReader(tmp_path, {"a": {"speaker": 1}}, play=False, on_segment=segments.append)
    try:
        reader.handle(EngineEvent("session_start", {"session_id": "failed"}))
        reader.handle(EngineEvent("step_start", {"talent_id": "a"}))
        reader.begin_stream_speech("a")
        reader.stream_speech_chunk("a", "最初。次。")
        assert started.wait(timeout=5)
        reader.handle(EngineEvent("step_error", {"talent_id": "a"}))
        release.set()
        reader.drain()
        assert calls == ["最初。"]
        assert segments == []
    finally:
        release.set()
        reader.close()


def test_browser_segments_keep_order_after_failed_chunk(tmp_path: Path, monkeypatch):
    first_wav, last_wav = _wav(b"\x01\x00" * 24), _wav(b"\x02\x00" * 24)
    segments: list[voice.AudioSegment] = []
    monkeypatch.setattr(voice, "split_for_speech", lambda text: text.split("|"))

    def synthesize(text, *_args):
        if text == "failed":
            raise urllib.error.HTTPError("http://voice", 400, "bad text", {}, None)
        return first_wav if text == "first" else last_wav

    monkeypatch.setattr(voice, "synthesize", synthesize)
    reader = VoiceReader(tmp_path, {"a": {"speaker": 1}}, play=False, on_segment=segments.append)
    reader.handle(EngineEvent("session_start", {"session_id": "ordered"}))
    reader.handle(EngineEvent("step_done", {"talent_id": "a", "text": "first|failed|last"}), 0)
    reader.handle(EngineEvent("step_done", {"talent_id": "a", "text": "last"}), 1)
    reader.close()
    assert [s.path.name for s in segments] == ["01_a.wav", "01_a.wav", "02_a.wav"]
    assert [s.wav for s in segments] == [first_wav, last_wav, last_wav]
    assert segments[0].path.read_bytes() == join_wavs([first_wav, last_wav])


def test_browser_stopped_synthesis_preserves_already_played_audio(tmp_path: Path, monkeypatch):
    import threading

    entered, release, first_ready = threading.Event(), threading.Event(), threading.Event()
    segments: list[voice.AudioSegment] = []
    wav = _wav(b"\x01\x00" * 24)
    monkeypatch.setattr(voice, "split_for_speech", lambda text: ["first", "second"])

    def synthesize(text, *_args):
        if text == "second":
            entered.set()
            assert release.wait(timeout=5)
        return wav

    def push(segment):
        segments.append(segment)
        first_ready.set()

    monkeypatch.setattr(voice, "synthesize", synthesize)
    reader = VoiceReader(tmp_path, {"a": {"speaker": 1}}, play=False, on_segment=push)
    try:
        reader.handle(EngineEvent("session_start", {"session_id": "stopped"}))
        reader.handle(EngineEvent("step_done", {"talent_id": "a", "text": "first second"}))
        assert first_ready.wait(timeout=5)
        assert entered.wait(timeout=5)
        reader.cancel()
    finally:
        release.set()
        reader.close()
    assert len(segments) == 1
    assert segments[0].path.read_bytes() == wav


def test_drain_waits_for_synthesis_and_playback_and_keeps_session(tmp_path: Path, monkeypatch):
    import threading

    synthesizing, release_synth = threading.Event(), threading.Event()
    playing, release_play = threading.Event(), threading.Event()
    drained = threading.Event()
    monkeypatch.setattr(voice, "_find_player", lambda: ["fake-player"])

    def synthesize(*_args):
        synthesizing.set()
        assert release_synth.wait(timeout=5)
        return _wav(b"\x01\x00")

    def play(_self, _wav):
        playing.set()
        assert release_play.wait(timeout=5)
        return True

    monkeypatch.setattr(voice, "synthesize", synthesize)
    monkeypatch.setattr(VoiceReader, "_play_one", play)
    reader = VoiceReader(tmp_path, {"a": {"speaker": 1}}, play=True)
    reader.handle(EngineEvent("session_start", {"session_id": "drain"}))
    reader.handle(EngineEvent("turn_start", {"turn": 1}))
    reader.handle(EngineEvent("step_done", {"talent_id": "a", "text": "first"}))
    waiter = threading.Thread(target=lambda: (reader.drain(), drained.set()))
    try:
        assert synthesizing.wait(timeout=5)
        waiter.start()
        assert not drained.wait(timeout=0.1)
        release_synth.set()
        assert playing.wait(timeout=5)
        assert not drained.wait(timeout=0.1)
        release_play.set()
        assert drained.wait(timeout=5)
        reader.handle(EngineEvent("turn_start", {"turn": 2}))
        reader.handle(EngineEvent("step_done", {"talent_id": "a", "text": "second"}))
        reader.drain()
    finally:
        release_synth.set()
        release_play.set()
        if waiter.ident is not None:
            waiter.join(timeout=5)
        reader.close()
    audio = tmp_path / "sessions" / "audio" / "drain"
    assert (audio / "01_a.wav").exists() and (audio / "02_a.wav").exists()
    events = [json.loads(line) for line in (audio / "timeline.jsonl").read_text().splitlines()]
    assert [event["turn"] for event in events if event["kind"] == "turn_start"] == [1, 2]
    assert sum(event["kind"] == "end" for event in events) == 1


def test_cancel_stops_active_player_and_skips_queued_audio(tmp_path: Path, monkeypatch):
    import sys
    import threading
    import time

    started = threading.Event()
    progress = []
    monkeypatch.setattr(voice, "_find_player", lambda: [sys.executable, "-c", "import time; time.sleep(30)"])
    monkeypatch.setattr(voice, "synthesize", lambda *_args: _wav(b"\x01\x00"))
    reader = VoiceReader(tmp_path, {"a": {"speaker": 1}}, play=True)
    original = reader._register_player

    def register(process):
        original(process)
        started.set()

    monkeypatch.setattr(reader, "_register_player", register)
    reader.on_progress = progress.append
    closed = False
    try:
        reader.handle(EngineEvent("session_start", {"session_id": "cancel"}))
        reader.handle(EngineEvent("step_done", {"talent_id": "a", "text": "first"}))
        reader.handle(EngineEvent("step_done", {"talent_id": "a", "text": "second"}))
        assert started.wait(timeout=5)
        process = reader._player_process
        assert process is not None and process.poll() is None
        before = time.monotonic()
        reader.cancel()
        reader.close()
        closed = True
        assert time.monotonic() - before < 5
        assert process.poll() is not None
        assert len([event for event in progress if event.kind == "play_start"]) == 1
    finally:
        reader.cancel()
        if not closed:
            reader.close()


def test_cancel_does_not_wait_for_inflight_synthesis_or_write_after_end(tmp_path: Path, monkeypatch):
    import threading

    started, release = threading.Event(), threading.Event()

    def synthesize(*_args):
        started.set()
        assert release.wait(timeout=5)
        return _wav(b"\x01\x00")

    monkeypatch.setattr(voice, "synthesize", synthesize)
    reader = VoiceReader(tmp_path, {"a": {"speaker": 1}}, play=False)
    try:
        reader.handle(EngineEvent("session_start", {"session_id": "cancel-synth"}))
        reader.handle(EngineEvent("step_done", {"talent_id": "a", "text": "first"}))
        assert started.wait(timeout=5)
        reader.cancel()
        reader.close(wait=False)
        timeline = tmp_path / "sessions" / "audio" / "cancel-synth" / "timeline.jsonl"
        assert json.loads(timeline.read_text().splitlines()[-1])["kind"] == "end"
    finally:
        release.set()
        for worker in reader._workers:
            worker.join(timeout=5)
    assert all(not worker.is_alive() for worker in reader._workers)
    assert json.loads(timeline.read_text().splitlines()[-1])["kind"] == "end"


def test_voice_records_turns_and_speaker_chunks(tmp_path: Path, monkeypatch):
    from studio.session_report import read_jsonl

    monkeypatch.setattr(voice, "_find_player", lambda: ["fake-player"])
    monkeypatch.setattr(voice, "split_for_speech", lambda _text: ["first", "second"])
    monkeypatch.setattr(voice, "synthesize", lambda *_args: _wav(b"\x01\x00" * 240))
    outcomes = iter([True, False])
    monkeypatch.setattr(VoiceReader, "_play_one", lambda _self, _wav: next(outcomes))
    reader = VoiceReader(tmp_path, {"a": {"speaker": 1}}, play=True)
    reader.handle(EngineEvent("session_start", {"session_id": "turns"}))
    reader.handle(EngineEvent("turn_start", {"turn": 1}))
    reader.handle(EngineEvent("step_start", {"talent_id": "a"}))
    reader.handle(EngineEvent("step_done", {"talent_id": "a", "text": "first second"}))
    reader.mark_turn_end()
    reader.close()
    events = read_jsonl(tmp_path / "sessions" / "audio" / "turns" / "timeline.jsonl")
    assert all(e.get("turn") == 1 for e in events if e["kind"] in {"turn_start", "step_start", "step_done", "utterance_text", "turn_end"})
    plays = [e for e in events if e["kind"] == "speaker_play"]
    assert [(e["file"], e["chunk"], e["failed"]) for e in plays] == [
        ("01_a.wav", 1, False), ("01_a.wav", 2, True)
    ]
    assert plays[1]["offset"] > plays[0]["offset"]


def test_web_keeps_turn_number_when_voice_is_disabled(tmp_path: Path):
    from studio.session_report import read_jsonl
    from studio.web_ui import WebSession

    session = WebSession(root=tmp_path)
    session.voice = VoiceReader(tmp_path, {}, play=False)
    session.voice.begin_session("turns")
    session.voice_enabled = False
    session.feed_voice(EngineEvent("turn_start", {"turn": 2}))
    session.voice_enabled = True
    session.feed_voice(EngineEvent("step_start", {"talent_id": "a"}))
    session.mark_turn_end()
    session.voice.close()
    events = read_jsonl(tmp_path / "sessions" / "audio" / "turns" / "timeline.jsonl")
    assert [e["turn"] for e in events if e["kind"] in {"turn_start", "step_start", "turn_end"}] == [2, 2, 2]


def test_split_for_speech_groups_sentences_by_limit():
    text = "あああ。いいい。ううう。\nえええ"
    assert split_for_speech(text, limit=8) == ["あああ。いいい。", "ううう。", "えええ"]


def _wav(frames: bytes) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(frames)
    return buf.getvalue()


def test_join_wavs_concatenates_frames():
    joined = join_wavs([_wav(b"\x01\x00"), _wav(b"\x02\x00\x03\x00")])
    with wave.open(io.BytesIO(joined)) as r:
        assert r.readframes(r.getnframes()) == b"\x01\x00\x02\x00\x03\x00"


def test_voice_reader_skips_chunk_on_http_error(tmp_path: Path, monkeypatch, capsys):
    progress = []

    def flaky(text, entry, base_url=voice.DEFAULT_BASE_URL):
        if text == "bad。":
            raise urllib.error.HTTPError("u", 500, "Internal Server Error", {}, None)  # type: ignore[arg-type]
        return _wav(b"\x01\x00")

    monkeypatch.setattr(voice, "synthesize", flaky)
    monkeypatch.setattr(voice, "split_for_speech", lambda text: ["ok。", "bad。", "ok2。"])
    reader = VoiceReader(tmp_path, {"a": {"speaker": 1}}, play=False, on_progress=progress.append)
    reader.handle(EngineEvent("session_start", {"session_id": "s3"}))
    reader.handle(EngineEvent("step_done", {"talent_id": "a", "text": "x"}))
    reader.close()

    assert "一部を飛ばします" in capsys.readouterr().err
    assert [event.kind for event in progress] == ["synth_start", "synth_stop"] * 3
    with wave.open(str(tmp_path / "sessions" / "audio" / "s3" / "01_a.wav")) as r:
        assert r.getnframes() == 2


def test_voice_reader_stops_after_connection_failure(tmp_path: Path, monkeypatch, capsys):
    def fail(*args, **kwargs):
        raise OSError("refused")

    monkeypatch.setattr(voice, "synthesize", fail)
    reader = VoiceReader(tmp_path, {"a": {"speaker": 1}}, play=False)
    reader.handle(EngineEvent("session_start", {"session_id": "s2"}))
    reader.handle(EngineEvent("step_done", {"talent_id": "a", "text": "one"}))
    reader.handle(EngineEvent("step_done", {"talent_id": "a", "text": "two"}))
    reader.close()

    assert capsys.readouterr().err.count("VOICEVOX に接続できない") == 1
    assert not list((tmp_path / "sessions" / "audio").rglob("*.wav"))


def test_parse_voicevox_urls_splits_and_trims():
    assert voice.parse_voicevox_urls(" http://a:50021/ , http://b:50021,, ") == ["http://a:50021", "http://b:50021"]


def test_voice_reader_spreads_chunks_over_engines_in_order(tmp_path: Path, monkeypatch):
    import time

    used: set[str] = set()
    index = {"a。": 1, "b。": 2, "c。": 3, "d。": 4}

    def fake(text, entry, base_url=voice.DEFAULT_BASE_URL):
        used.add(base_url)
        if text == "a。":
            time.sleep(0.2)
        return _wav(bytes([index[text], 0]))

    monkeypatch.setattr(voice, "synthesize", fake)
    monkeypatch.setattr(voice, "split_for_speech", lambda text: ["a。", "b。", "c。", "d。"])
    reader = VoiceReader(tmp_path, {"a": {"speaker": 1}}, play=False, base_url=["http://e1", "http://e2"])
    reader.handle(EngineEvent("session_start", {"session_id": "m1"}))
    reader.handle(EngineEvent("step_done", {"talent_id": "a", "text": "x"}))
    reader.close()

    assert used == {"http://e1", "http://e2"}
    with wave.open(str(tmp_path / "sessions" / "audio" / "m1" / "01_a.wav")) as r:
        assert r.readframes(r.getnframes()) == b"\x01\x00\x02\x00\x03\x00\x04\x00"


def test_voice_reader_drops_unreachable_engine_and_continues(tmp_path: Path, monkeypatch, capsys):
    def fake(text, entry, base_url=voice.DEFAULT_BASE_URL):
        if base_url == "http://bad":
            raise OSError("refused")
        return _wav(b"\x01\x00")

    monkeypatch.setattr(voice, "synthesize", fake)
    monkeypatch.setattr(voice, "split_for_speech", lambda text: ["a。", "b。", "c。"])
    reader = VoiceReader(tmp_path, {"a": {"speaker": 1}}, play=False, base_url=["http://bad", "http://good"])
    reader.handle(EngineEvent("session_start", {"session_id": "m2"}))
    reader.handle(EngineEvent("step_done", {"talent_id": "a", "text": "x"}))
    reader.close()

    err = capsys.readouterr().err
    assert "http://bad に接続できない" in err
    assert "読み上げを中止" not in err
    with wave.open(str(tmp_path / "sessions" / "audio" / "m2" / "01_a.wav")) as r:
        assert r.getnframes() == 3


def test_apply_dictionary_prefers_longer_surface():
    assert voice.apply_dictionary("株探と株探の記事", {"株探": "カブタン", "株": "カブ"}) == "カブタンとカブタンの記事"


def test_dictionary_surface_with_odd_space_matches_cleaned_text(tmp_path: Path):
    org_dir = tmp_path / "organizations" / "x"
    org_dir.mkdir(parents=True)
    (org_dir / "voice_dictionary.json").write_text(
        json.dumps({"H\u202fII領域": "エイチツーリョウイキ"}, ensure_ascii=False), encoding="utf-8"
    )
    dictionary = voice.load_voice_dictionary(tmp_path, "x")
    cleaned = voice.clean_for_speech("H\u202fII領域は")
    assert voice.apply_dictionary(cleaned, dictionary) == "エイチツーリョウイキは"


def test_dictionary_plain_surface_ignores_space_variants():
    dictionary = {"H II領域": "エイチツー", "Pi Zero 2W": "パイゼロ", "51": "ゴジュウイチ"}
    for text in ("H II領域", "HII領域", "H II 領域", "HII 領域"):
        assert voice.apply_dictionary(text, dictionary) == "エイチツー"
    assert voice.apply_dictionary("PiZero2Wと Pi Zero2W", dictionary) == "パイゼロと パイゼロ"
    # 数字どうしの間の空白は吸収しない
    assert voice.apply_dictionary("5 1と51", dictionary) == "5 1とゴジュウイチ"


def test_dictionary_regex_entries_need_prefix_and_bad_ones_are_ignored(capsys):
    dictionary = {
        "re:H[ -]?II": "エイチツー",
        "re:(\\d+)分": "\\1フン",
        "re:(": "壊れた式",
        "re:x*": "空一致",
        "[ab]": "プレーン",
    }
    assert voice.apply_dictionary("H-IIと30分と[ab]と ab", dictionary) == "エイチツーと30フンとプレーンと ab"
    err = capsys.readouterr().err
    assert "re:(" in err and "re:x*" in err


def test_solo_dictionary_respects_numeric_boundaries():
    root = Path(__file__).resolve().parents[2]
    dictionary = voice.load_voice_dictionary(root, "solo")
    assert voice.apply_dictionary("5人と50歳以上と60歳層と70歳層と2 ～ 3人", dictionary) == (
        "ゴニンとゴジュウサイイジョウとロクジュッサイソウとナナジュッサイソウとニカラサン人"
    )
    assert voice.apply_dictionary("15人と150歳以上と160歳層と170歳層と12 ～ 3人", dictionary) == (
        "15人と150サイイジョウと160歳層と170歳層と12 ～ 3人"
    )
    assert voice.apply_dictionary("1.5人と2 ～ 30人", dictionary) == "1.5人と2 ～ 30人"
    assert voice.apply_dictionary("就職氷河期支援金", dictionary) == "シュウショクヒョウガキシエンキン"


def test_voice_reader_applies_dictionary(tmp_path: Path, monkeypatch):
    spoken: list[str] = []
    monkeypatch.setattr(voice, "synthesize", lambda text, entry, base_url=voice.DEFAULT_BASE_URL: spoken.append(text) or b"RIFF")
    reader = VoiceReader(tmp_path, {"a": {"speaker": 1}}, play=False, dictionary={"株探": "カブタン"})
    reader.handle(EngineEvent("session_start", {"session_id": "s3"}))
    reader.handle(EngineEvent("step_done", {"talent_id": "a", "text": "（株探、10月23日）"}))
    reader.close()
    assert spoken == ["（カブタン、10月23日）"]


def test_audio_relay_hands_out_one_at_a_time(tmp_path: Path):
    first, second = tmp_path / "a.wav", tmp_path / "b.wav"
    first.write_bytes(_wav(b"\x01\x00" * 10))
    second.write_bytes(_wav(b"\x02\x00" * 10))
    relay = voice.AudioRelay()
    assert relay.next_if_idle() is None
    relay.push(first)
    relay.push(second)
    assert relay.next_if_idle() == first
    assert relay.next_if_idle() is None
    relay.started()
    relay.finished()
    assert relay.next_if_idle() == second


def test_audio_relay_ignores_stop_before_playback_starts(tmp_path: Path):
    first, second = tmp_path / "a.wav", tmp_path / "b.wav"
    first.write_bytes(_wav(b"\x01\x00" * 10))
    second.write_bytes(_wav(b"\x02\x00" * 10))
    relay = voice.AudioRelay()
    relay.push(first)
    relay.push(second)
    assert relay.next_if_idle() == first
    relay.finished()
    assert relay.next_if_idle() is None


def test_audio_relay_exposes_tag_of_playing_audio(tmp_path: Path):
    path = tmp_path / "a.wav"
    path.write_bytes(_wav(b"\x01\x00" * 10))
    relay = voice.AudioRelay()
    relay.push(path, 3)
    assert relay.playing_tag is None
    assert relay.next_if_idle() == path
    assert relay.playing_tag == 3
    relay.started()
    assert relay.playing_tag == 3
    relay.finished()
    assert relay.playing_tag is None


def test_next_audio_update_publishes_playing_index(tmp_path: Path):
    from studio.web_ui import WebSession, audio_finished_update, audio_started_update, next_audio_update

    path = tmp_path / "a.wav"
    path.write_bytes(_wav(b"\x01\x00" * 10))
    session = WebSession(root=tmp_path, relay=voice.AudioRelay())
    session.voice_enabled = True
    session.renderer.messages = [{"role": "assistant", "content": "A"}, {"role": "assistant", "content": "B"}]
    session.relay.push(path, 1)

    _, playing = next_audio_update(session)
    assert playing == "1:1"

    assert not isinstance(audio_started_update(session), str)
    assert session.renderer.messages[1]["content"] == "B"

    _, playing = audio_finished_update(session)
    assert playing == "2:"


def test_audio_relay_reports_stop_arriving_before_audio_ends(tmp_path: Path, capsys):
    path = tmp_path / "a.wav"
    path.write_bytes(_wav(b"\x01\x00" * 24000 * 10))
    relay = voice.AudioRelay()
    relay.push(path)
    assert relay.next_if_idle() == path
    relay.started()
    relay.finished()
    assert "stop 通知が音声の長さより早く届きました" in capsys.readouterr().err


def test_load_wav_array_returns_rate_and_samples(tmp_path: Path):
    path = tmp_path / "a.wav"
    path.write_bytes(_wav(b"\x01\x00\x02\x00"))
    rate, data = voice.load_wav_array(path)
    assert rate == 24000
    assert data.tolist() == [1, 2]


def test_voice_reader_calls_on_utterance_with_saved_path(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(voice, "synthesize", lambda text, entry, base_url=voice.DEFAULT_BASE_URL: _wav(b"\x01\x00"))
    seen: list[Path] = []
    reader = VoiceReader(tmp_path, {"a": {"speaker": 1}}, play=False, on_utterance=seen.append)
    reader.begin_session("s9")
    reader.handle(EngineEvent("step_done", {"talent_id": "a", "text": "こんにちは"}))
    reader.close()
    assert seen == [tmp_path / "sessions" / "audio" / "s9" / "01_a.wav"]


def test_engine_monitor_reports_off_idle_busy():
    monitor = voice.EngineMonitor(["http://a", "http://b"], probe=lambda url: url == "http://a")
    assert monitor.states() == [("http://a", "off"), ("http://b", "off")]

    monitor.probe_once()
    assert monitor.states() == [("http://a", "idle"), ("http://b", "off")]

    monitor.set_busy("http://a", True)
    assert monitor.states()[0] == ("http://a", "busy")
    monitor.set_busy("http://a", False)
    assert monitor.states()[0] == ("http://a", "idle")


def test_engine_monitor_skips_probe_while_busy():
    monitor = voice.EngineMonitor(["http://a"], probe=lambda url: False)
    monitor.set_busy("http://a", True)
    monitor.probe_once()
    assert monitor.states() == [("http://a", "busy")]


def test_voice_reader_marks_engine_busy_while_synthesizing(tmp_path: Path, monkeypatch):
    monitor = voice.EngineMonitor(["http://e1"], probe=lambda url: True)
    seen: list[str] = []

    def fake(text, entry, base_url=voice.DEFAULT_BASE_URL):
        seen.append(monitor.states()[0][1])
        return _wav(b"\x01\x00")

    monkeypatch.setattr(voice, "synthesize", fake)
    reader = VoiceReader(tmp_path, {"a": {"speaker": 1}}, play=False, base_url=["http://e1"], monitor=monitor)
    reader.handle(EngineEvent("session_start", {"session_id": "led"}))
    reader.handle(EngineEvent("step_done", {"talent_id": "a", "text": "x"}))
    reader.close()

    assert seen == ["busy"]
    assert monitor.states() == [("http://e1", "idle")]


def test_voice_reader_uses_standby_engine_once_it_responds(tmp_path: Path, monkeypatch):
    import time

    monitor = voice.EngineMonitor(["http://e1", "http://e2"], probe=lambda url: True)
    monitor.probe_once()
    used: set[str] = set()

    def fake(text, entry, base_url=voice.DEFAULT_BASE_URL):
        used.add(base_url)
        time.sleep(0.2)
        return _wav(b"\x01\x00")

    monkeypatch.setattr(voice, "synthesize", fake)
    monkeypatch.setattr(voice, "split_for_speech", lambda text: ["a。", "b。", "c。", "d。"])
    reader = VoiceReader(
        tmp_path, {"a": {"speaker": 1}}, play=False, base_url=["http://e1"], monitor=monitor, standby=["http://e2"]
    )
    reader.handle(EngineEvent("session_start", {"session_id": "revive"}))
    reader.handle(EngineEvent("step_done", {"talent_id": "a", "text": "x"}))
    reader.close()

    assert used == {"http://e1", "http://e2"}


def test_voice_reader_starts_next_utterance_while_previous_is_synthesizing(tmp_path: Path, monkeypatch):
    import time

    started: dict[str, float] = {}
    finished: dict[str, float] = {}

    def fake(text, entry, base_url=voice.DEFAULT_BASE_URL):
        started[text] = time.monotonic()
        if text == "first":
            time.sleep(0.4)
        finished[text] = time.monotonic()
        return _wav(b"\x01\x00" if text == "first" else b"\x02\x00")

    monkeypatch.setattr(voice, "synthesize", fake)
    monkeypatch.setattr(voice, "split_for_speech", lambda text: [text])
    reader = VoiceReader(tmp_path, {"a": {"speaker": 1}}, play=False, base_url=["http://e1", "http://e2"])
    reader.handle(EngineEvent("session_start", {"session_id": "pipe"}))
    reader.handle(EngineEvent("step_done", {"talent_id": "a", "text": "first"}))
    reader.handle(EngineEvent("step_done", {"talent_id": "a", "text": "second"}))
    reader.close()

    assert started["second"] < finished["first"]
    audio = tmp_path / "sessions" / "audio" / "pipe"
    with wave.open(str(audio / "01_a.wav")) as r:
        assert r.readframes(r.getnframes()) == b"\x01\x00"
    with wave.open(str(audio / "02_a.wav")) as r:
        assert r.readframes(r.getnframes()) == b"\x02\x00"


def test_voice_reader_records_timeline_and_builds_replay(tmp_path: Path, monkeypatch):
    from studio.voice_timeline import build_replay
    from studio.session_report import read_jsonl

    monkeypatch.setattr(voice, "synthesize", lambda text, entry, base_url=voice.DEFAULT_BASE_URL: _wav(b"\x01\x00"))
    monkeypatch.setattr(voice, "split_for_speech", lambda text: [text])
    reader = VoiceReader(tmp_path, {"a": {"speaker": 1}}, play=False, base_url=["http://e1"])
    reader.handle(EngineEvent("session_start", {"session_id": "tl"}))
    reader.handle(EngineEvent("step_start", {"talent_id": "a"}))
    reader.handle(EngineEvent("step_done", {"talent_id": "a", "text": "hello", "elapsed": 1.5}))
    reader.close()

    audio_dir = tmp_path / "sessions" / "audio" / "tl"
    kinds = [r["kind"] for r in read_jsonl(audio_dir / "timeline.jsonl")]
    assert kinds == ["step_start", "step_done", "utterance_text", "synth_start", "synth", "utterance", "end"]
    synth_record = next(r for r in read_jsonl(audio_dir / "timeline.jsonl") if r["kind"] == "synth")
    assert synth_record["engine"] == "http://e1" and synth_record["end"] >= synth_record["t"]

    out = build_replay(tmp_path, "tl")
    assert out == audio_dir / "replay.html"
    html = out.read_text(encoding="utf-8")
    assert '"session_id": "tl"' in html and "__DATA__" not in html


def test_timeline_utterance_records_chunk_lengths_only_when_split(tmp_path: Path, monkeypatch):
    from studio.session_report import read_jsonl

    monkeypatch.setattr(voice, "synthesize", lambda text, entry, base_url=voice.DEFAULT_BASE_URL: _wav(b"\x01\x00"))
    monkeypatch.setattr(voice, "split_for_speech", lambda text: text.split("|"))
    reader = VoiceReader(tmp_path, {"a": {"speaker": 1}}, play=False, base_url=["http://e1"])
    reader.handle(EngineEvent("session_start", {"session_id": "ch"}))
    reader.handle(EngineEvent("step_done", {"talent_id": "a", "text": "ab|cde"}))
    reader.handle(EngineEvent("step_done", {"talent_id": "a", "text": "single"}))
    reader.close()

    records = [r for r in read_jsonl(tmp_path / "sessions" / "audio" / "ch" / "timeline.jsonl") if r["kind"] == "utterance"]
    first, second = sorted(records, key=lambda r: r["file"])
    assert [length for length, _ in first["chunks"]] == [2, 3]
    assert all(seconds >= 0 for _, seconds in first["chunks"])
    assert "chunks" not in second


def test_replay_page_estimates_reading_progress_from_chunks():
    html = (Path(voice.__file__).with_name("voice_replay.html")).read_text(encoding="utf-8")

    assert "function readingProgress" in html and "progress, instant, restart }, \"*\")" in html


def test_talents_markdown_shows_voicevox_character_when_labeled(tmp_path: Path):
    from types import SimpleNamespace

    from studio.web_ui import talents_markdown

    org_dir = tmp_path / "organizations" / "demo"
    org_dir.mkdir(parents=True)
    (org_dir / "voice_mapping.json").write_text(
        json.dumps({"a": {"label": "四国めたん", "speaker": 2}, "b": {"speaker": 3}}), encoding="utf-8"
    )
    ctx = SimpleNamespace(
        root=tmp_path,
        org_id="demo",
        org={"talent_ids": ["a", "b"]},
        talents={"a": {"name": "みどり"}, "b": {"name": "けんと"}},
        model_mapping={"a": {"assistant": "Gemini", "model": "m1"}, "b": {"assistant": "Groq"}},
        slot_bindings={"planner": ["a"], "_direct": ["b"]},
    )

    text = talents_markdown(ctx)
    assert (
        '- みどり (`a`)<br>　　planner<br>　　Gemini / m1'
        '<span class="studio-voice-credit"><br>　　VOICEVOX: 四国めたん</span>'
    ) in text
    assert '- けんと (`b`)<br>　　Groq<span class="studio-voice-credit"><br>　　VOICEVOX</span>' in text  # label なしは、エンジン名だけ

    ctx.org_id = "none"
    assert "VOICEVOX" not in talents_markdown(ctx)


def test_voice_credit_is_hidden_by_css_unless_reading_is_checked(tmp_path: Path):
    from types import SimpleNamespace

    import MultiRoleStudioWeb as web
    from studio.web_ui import talents_markdown

    assert ".studio-voice-credit" in web.STUDIO_WEB_CSS and "#studio-voice-cb input:checked" in web.STUDIO_WEB_CSS

    org_dir = tmp_path / "organizations" / "demo"
    org_dir.mkdir(parents=True)
    (org_dir / "voice_mapping.json").write_text(
        json.dumps({"a": {"label": "<b>x</b>", "speaker": 2}}), encoding="utf-8"
    )
    ctx = SimpleNamespace(
        root=tmp_path, org_id="demo", org={"talent_ids": ["a"]}, talents={}, model_mapping={"a": {"assistant": "G"}}
    )
    assert "<b>x</b>" not in talents_markdown(ctx) and "&lt;b&gt;x&lt;/b&gt;" in talents_markdown(ctx)


def test_timeline_is_not_written_before_session_activity(tmp_path: Path):
    from studio.voice_timeline import TimelineRecorder

    recorder = TimelineRecorder()
    recorder.begin(tmp_path / "sessions" / "audio" / "none", "none")
    assert not (tmp_path / "sessions").exists()
    recorder.add("step_start", talent_id="a")
    assert (tmp_path / "sessions" / "audio" / "none" / "timeline.jsonl").is_file()


def test_voice_reader_writes_step_start_with_display_name(tmp_path: Path):
    from studio.session_report import read_jsonl

    reader = VoiceReader(tmp_path, {"a": {"speaker": 1}}, play=False)
    reader.handle(EngineEvent("session_start", {"session_id": "live"}))
    reader.handle(EngineEvent("step_start", {"talent_id": "a", "display_name": "アリス"}))
    records = read_jsonl(tmp_path / "sessions" / "audio" / "live" / "timeline.jsonl")
    assert records[0]["kind"] == "step_start"
    assert records[0]["talent_id"] == "a" and records[0]["name"] == "アリス"
    reader.close()


def test_audio_relay_records_play_events(tmp_path: Path):
    from studio.voice_timeline import TimelineRecorder

    recorder = TimelineRecorder()
    recorder.begin(tmp_path, "relay")
    recorder.add("utterance", file="x.wav", duration=1.0)
    relay = voice.AudioRelay()
    relay.timeline = recorder
    path = tmp_path / "x.wav"
    path.write_bytes(_wav(b"\x01\x00" * 100))
    relay.push(path)
    assert relay.next_if_idle() == path
    relay.started()
    relay.finished()

    from studio.session_report import read_jsonl

    kinds = [r["kind"] for r in read_jsonl(tmp_path / "timeline.jsonl")]
    assert kinds == ["utterance", "play_start", "play_stop"]


def test_voice_reader_closes_failed_synthesis_in_timeline(tmp_path: Path, monkeypatch):
    from studio.session_report import read_jsonl

    def fail(*args, **kwargs):
        raise OSError("refused")

    monkeypatch.setattr(voice, "synthesize", fail)
    reader = VoiceReader(tmp_path, {"a": {"speaker": 1}}, play=False)
    reader.handle(EngineEvent("session_start", {"session_id": "fail"}))
    reader.handle(EngineEvent("step_done", {"talent_id": "a", "text": "one"}))
    reader.close()

    records = read_jsonl(tmp_path / "sessions" / "audio" / "fail" / "timeline.jsonl")
    assert [r["kind"] for r in records] == ["step_done", "utterance_text", "synth_start", "synth", "end"]
    assert records[3]["failed"] is True


def test_live_iframe_points_page_at_gradio_file_route(tmp_path: Path):
    from studio.voice_timeline import live_iframe_html

    html = live_iframe_html(
        "live1",
        tmp_path / "sessions" / "audio" / "live1",
        engines=["http://e1:50021", "http://e2:50021"],
    )
    assert html.startswith("<iframe srcdoc=")
    assert "/gradio_api/file=" in html and "live1/" in html
    assert "/studio/audio/live1/timeline.jsonl" in html
    assert "&quot;live&quot;: true" in html
    assert "&quot;play_lane&quot;: true" in html
    assert "http://e1:50021" in html and "http://e2:50021" in html


def test_timeline_snapshot_reads_current_bytes(tmp_path: Path):
    from studio.voice_timeline import timeline_snapshot_bytes

    audio = tmp_path / "sessions" / "audio" / "sess1"
    audio.mkdir(parents=True)
    (audio / "timeline.jsonl").write_bytes(b'{"kind":"end","t":1}\n')
    assert timeline_snapshot_bytes(tmp_path, "sess1") == b'{"kind":"end","t":1}\n'
    assert timeline_snapshot_bytes(tmp_path, "../sess1") is None
    assert timeline_snapshot_bytes(tmp_path, "missing") is None


def test_live_timing_update_publishes_once_per_session(tmp_path: Path, monkeypatch):
    from studio.web_ui import WebSession, live_timing_update

    session = WebSession(root=tmp_path)
    reader = VoiceReader(tmp_path, {"a": {"speaker": 1}}, play=False)
    reader.begin_session("t1")
    session.voice = reader
    session.voice_enabled = True

    first = live_timing_update(session)
    assert first["visible"] is True and "srcdoc" in first["value"]
    assert session.voicevox_url in first["value"]
    assert session.published_timing == "t1"
    assert "visible" not in live_timing_update(session)

    session.voice_enabled = False
    assert live_timing_update(session)["visible"] is False
    reader.close()


def test_mark_turn_end_records_turn_end(tmp_path: Path, monkeypatch):
    from studio.session_report import read_jsonl
    from studio.web_ui import WebSession

    monkeypatch.setattr(voice, "synthesize", lambda text, entry, base_url=voice.DEFAULT_BASE_URL: _wav(b"\x01\x00"))
    session = WebSession(root=tmp_path)
    reader = VoiceReader(tmp_path, {"a": {"speaker": 1}}, play=False)
    session.voice = reader
    session.voice_enabled = True
    reader.handle(EngineEvent("session_start", {"session_id": "turn"}))
    reader.handle(EngineEvent("step_done", {"talent_id": "a", "text": "x"}))
    reader.close(wait=True)
    session.mark_turn_end()

    kinds = [r["kind"] for r in read_jsonl(tmp_path / "sessions" / "audio" / "turn" / "timeline.jsonl")]
    assert kinds[-2:] == ["end", "turn_end"]


def test_replay_iframe_reads_timeline_and_points_audio_at_gradio(tmp_path: Path):
    import pytest

    from studio.voice_timeline import replay_iframe_html

    with pytest.raises(FileNotFoundError):
        replay_iframe_html(tmp_path, "nothing")

    audio_dir = tmp_path / "sessions" / "audio" / "saved"
    audio_dir.mkdir(parents=True)
    (audio_dir / "timeline.jsonl").write_text(
        json.dumps({"kind": "utterance", "t": 1.0, "file": "01_a.wav", "duration": 2.0}) + "\n", encoding="utf-8"
    )
    html = replay_iframe_html(tmp_path, "saved")
    assert "/gradio_api/file=" in html and "saved/" in html
    assert "&quot;events&quot;" in html and "01_a.wav" in html


def test_session_replay_iframe_fits_chart_and_utterances(tmp_path: Path):
    import pytest
    from playwright.sync_api import sync_playwright

    from studio.voice_timeline import replay_iframe_html

    audio_dir = tmp_path / "sessions" / "audio" / "saved"
    audio_dir.mkdir(parents=True)
    events = [
        {"kind": "synth", "t": 0, "end": 1, "engine": f"http://engine{i}:50021", "file": "01_a.wav"}
        for i in range(18)
    ]
    events += [
        {"kind": "utterance_text", "t": 1, "file": f"{i:02}_a.wav", "talent_id": "a", "text": "発言 " * 80}
        for i in range(4)
    ]
    (audio_dir / "timeline.jsonl").write_text(
        "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events), encoding="utf-8"
    )
    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium がインストールされていません")
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 900, "height": 800})
            page.set_content(replay_iframe_html(tmp_path, "saved"))
            replay = page.frame_locator("iframe")
            replay.locator("#stage canvas").first.wait_for()
            page.wait_for_timeout(200)
            initial_height = page.locator("iframe").evaluate("(el) => el.clientHeight")
            replay.locator("#seek").fill("1000")
            replay.locator("#script .line").first.wait_for()
            page.wait_for_function(
                "(height) => document.querySelector('iframe').clientHeight > height", arg=initial_height
            )
            assert replay.locator("#legend").evaluate(
                "(el) => el.getBoundingClientRect().bottom <= window.innerHeight"
            )
            assert replay.locator("#script").evaluate("(el) => el.clientHeight >= 200")
            replay.locator("#seek").fill("0")
            page.wait_for_function(
                "(height) => document.querySelector('iframe').clientHeight <= height", arg=initial_height
            )
            page.set_content(replay_iframe_html(tmp_path, "saved", compact=True))
            page.frame_locator("iframe").locator("#stage canvas").first.wait_for()
            assert page.locator("iframe").evaluate("(el) => el.clientHeight") == 400
        finally:
            browser.close()


def test_live_timing_update_shows_replay_of_resumed_session(tmp_path: Path):
    from studio.web_ui import WebSession, live_timing_update

    audio_dir = tmp_path / "sessions" / "audio" / "old"
    audio_dir.mkdir(parents=True)
    (audio_dir / "timeline.jsonl").write_text(
        json.dumps({"kind": "utterance", "t": 1.0, "file": "01_a.wav", "duration": 2.0}) + "\n", encoding="utf-8"
    )
    session = WebSession(root=tmp_path)
    assert "visible" not in live_timing_update(session)

    session.replay_session_id = "old"
    shown = live_timing_update(session)
    assert shown["visible"] is True and "old/" in shown["value"]
    assert session.published_timing == "replay:old"
    assert not session.live_chart_shown()

    session.reset_chat()
    assert session.published_timing == ""
    assert "visible" not in live_timing_update(session)


def test_live_timing_update_hides_chart_when_toggled_off(tmp_path: Path):
    from studio.web_ui import WebSession, live_timing_update

    reader = VoiceReader(tmp_path, {"a": {"speaker": 1}}, play=False)
    reader.begin_session("t2")
    session = WebSession(root=tmp_path)
    session.voice = reader
    session.voice_enabled = True

    assert live_timing_update(session)["visible"] is True
    assert session.live_chart_shown()
    assert live_timing_update(session, False)["visible"] is False
    assert not session.live_chart_shown()
    assert live_timing_update(session, True)["visible"] is True
    reader.close()


def test_studio_head_listens_for_playing_message_from_replay():
    import MultiRoleStudioWeb as web

    assert "studio-playing" in web.STUDIO_HEAD
    assert "__studioScrollToPlaying" in web.STUDIO_HEAD
    assert "__studioFollowReading" in web.STUDIO_HEAD
    assert "__studioQueueReadingScroll" in web.STUDIO_HEAD
    assert "e.data.instant === true" in web.STUDIO_HEAD
    assert "box.scrollTop = Math.min(" in web.STUDIO_HEAD
    assert web.STUDIO_HEAD.startswith("<script>") and web.STUDIO_HEAD.endswith("</script>")


def test_replay_navigation_matches_markdown_heading_inside_utterance():
    import pytest
    from playwright.sync_api import sync_playwright

    import MultiRoleStudioWeb as web

    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium がインストールされていません")
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content(
                web.STUDIO_HEAD
                + '<div id="studio-chatbot"><div id="box" style="height:100px;overflow:auto">'
                + '<div class="message-row" style="height:500px">前の発言</div>'
                + '<div class="message-row" style="height:500px">るい: # るい:「題名」です</div>'
                + '<div class="message-row" style="height:500px">次の発言</div>'
                + '</div></div>'
            )
            for snippet, index in (("次の発言", 2), ('るい:  るい:「題名」です', 1), ("前の発言", 0)):
                page.evaluate(
                    """snippet => window.postMessage(
                        {type: 'studio-playing', snippet, instant: true}, '*'
                    )""",
                    snippet,
                )
                page.wait_for_function(
                    "(index) => document.querySelectorAll('.message-row')[index].classList.contains('studio-playing')",
                    arg=index,
                    timeout=1000,
                )
                if index == 1:
                    assert page.locator("#box").evaluate("(el) => el.scrollTop") > 0
        finally:
            browser.close()


def test_replay_marks_button_navigation_for_instant_chat_scroll():
    from pathlib import Path

    replay = (Path(__file__).parents[2] / "studio" / "voice_replay.html").read_text(encoding="utf-8")

    assert "instantParentScrollPending = true" in replay
    assert "progress, instant" in replay


def test_chat_scrolls_immediately_between_utterances_but_slowly_within_one():
    import pytest
    from playwright.sync_api import sync_playwright

    import MultiRoleStudioWeb as web

    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium がインストールされていません")
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content(
                web.STUDIO_HEAD
                + '<div id="studio-chatbot"><div id="box" style="height:200px;width:200px;overflow:auto">'
                + '<div class="message-row" style="height:1000px"><div class="message">first</div></div>'
                + '<div class="message-row"><div class="message">'
                + ("second " * 500)
                + '</div></div><div class="message-row" style="height:1000px">'
                + '<div class="message">third</div></div></div></div>'
            )
            page.evaluate("window.__studioScrollToPlaying('1:1')")
            page.wait_for_function("document.querySelector('#box').scrollTop >= 900", timeout=1000)
            before = page.locator("#box").evaluate("(el) => el.scrollTop")
            page.evaluate("window.__studioFollowReading(1, 0.9)")
            page.wait_for_timeout(200)
            moved = page.locator("#box").evaluate("(el) => el.scrollTop") - before
            assert 0 < moved < 50
            page.evaluate("window.__studioScrollToPlaying('2:2')")
            page.wait_for_function(
                """() => {
                  const box = document.querySelector('#box');
                  const row = document.querySelectorAll('.message-row')[2];
                  return Math.abs(row.getBoundingClientRect().top - box.getBoundingClientRect().top - 40) < 2;
                }""",
                timeout=1000,
            )
            page.wait_for_timeout(100)
            assert page.locator("#box").evaluate("(el) => el.__studioFollowTarget") is None
            page.evaluate("""() => {
              document.querySelector('#box').__studioUserAt = Date.now();
              window.__studioScrollToPlaying('3:0');
            }""")
            page.wait_for_timeout(100)
            assert page.locator("#box").evaluate("(el) => el.scrollTop") > 900
            page.evaluate("window.__studioScrollToPlaying('4:0', true)")
            page.wait_for_function("document.querySelector('#box').scrollTop === 0")
        finally:
            browser.close()


def test_replay_restart_scrolls_chat_to_top_while_paused():
    import pytest
    from playwright.sync_api import sync_playwright

    import MultiRoleStudioWeb as web
    from studio.voice_timeline import _render_page

    replay = _render_page({
        "embedded": True,
        "events": [
            {"kind": "utterance_text", "t": 40, "file": "01_a.wav", "talent_id": "a", "text": "first"},
            {"kind": "utterance", "t": 45, "file": "01_a.wav", "duration": 10},
            {"kind": "play_start", "t": 50, "file": "01_a.wav"},
        ],
    })
    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium がインストールされていません")
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content(
                web.STUDIO_HEAD
                + '<div id="studio-chatbot"><div id="box" style="height:100px;overflow:auto">'
                + '<div class="message-row" style="height:2000px">first</div></div></div>'
                + '<iframe id="replay"></iframe>'
            )
            page.locator("#replay").evaluate("(el, html) => el.srcdoc = html", replay)
            page.frame_locator("#replay").locator("#restart").wait_for()
            page.evaluate("""() => {
              const box = document.querySelector('#box');
              box.scrollTop = 1000;
              window.__studioLastMatch = 7;
              window.__studioQueueReadingScroll(box, 1800);
              box.__studioUserAt = Date.now();
            }""")
            page.frame_locator("#replay").locator("#restart").click()
            page.wait_for_function("document.querySelector('#box').scrollTop === 0")
            page.wait_for_timeout(100)
            assert page.locator("#box").evaluate("(el) => el.scrollTop") == 0
            assert page.evaluate("window.__studioLastMatch") == 0
        finally:
            browser.close()


def test_replay_restart_scrolls_chat_to_top_while_playing():
    import pytest
    from playwright.sync_api import sync_playwright

    import MultiRoleStudioWeb as web
    from studio.voice_timeline import _render_page

    replay = _render_page({
        "embedded": True,
        "events": [
            {"kind": "utterance_text", "t": 0, "file": "u01_user.wav", "talent_id": "user", "text": "first"},
            {"kind": "utterance", "t": 0, "file": "u01_user.wav", "duration": 30},
            {"kind": "play_start", "t": 0, "file": "u01_user.wav"},
            {"kind": "utterance_text", "t": 30, "file": "01_a.wav", "talent_id": "a", "text": "second"},
            {"kind": "utterance", "t": 30, "file": "01_a.wav", "duration": 30},
            {"kind": "play_start", "t": 30, "file": "01_a.wav"},
        ],
    })
    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium がインストールされていません")
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content(
                web.STUDIO_HEAD
                + '<div id="studio-chatbot"><div id="box" style="height:200px;overflow:auto">'
                + '<div class="message-row" style="height:1000px"><div class="message">system note</div></div>'
                + '<div class="message-row" style="height:1800px"><div class="message">first</div></div>'
                + '<div class="message-row" style="height:1000px"><div class="message">second</div></div>'
                + '</div></div><iframe id="replay"></iframe>'
            )
            page.locator("#replay").evaluate("(el, html) => el.srcdoc = html", replay)
            replay_frame = page.frame_locator("#replay")
            replay_frame.locator("#sound").uncheck()
            replay_frame.locator("#play").click()
            replay_frame.locator("#next").click()
            page.wait_for_function("document.querySelector('#box').scrollTop > 1000")
            replay_frame.locator("#restart").click()
            page.wait_for_timeout(300)
            assert page.locator("#box").evaluate("(el) => el.scrollTop") == 0
            replay_frame.locator("#next").click()
            page.wait_for_function("document.querySelector('#box').scrollTop > 2000", timeout=1000)
        finally:
            browser.close()


def test_replay_first_play_scrolls_chat_to_top():
    import pytest
    from playwright.sync_api import sync_playwright

    import MultiRoleStudioWeb as web
    from studio.voice_timeline import _render_page

    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium がインストールされていません")
        browser = playwright.chromium.launch(headless=True)
        try:
            for start in (0, 50):
                replay = _render_page({
                    "embedded": True,
                    "events": [
                        {"kind": "utterance_text", "t": start, "file": "01_a.wav", "talent_id": "a", "text": "first"},
                        {"kind": "utterance", "t": start, "file": "01_a.wav", "duration": 30},
                        {"kind": "play_start", "t": start, "file": "01_a.wav"},
                    ],
                })
                page = browser.new_page()
                try:
                    page.set_content(
                        web.STUDIO_HEAD
                        + '<div id="studio-chatbot"><div id="box" style="height:200px;overflow:auto">'
                        + '<div class="message-row" style="height:1000px">system note</div>'
                        + '<div class="message-row" style="height:1800px"><div class="message">first</div></div>'
                        + '</div></div><iframe id="replay"></iframe>'
                    )
                    page.locator("#replay").evaluate("(el, html) => el.srcdoc = html", replay)
                    replay_frame = page.frame_locator("#replay")
                    replay_frame.locator("#sound").uncheck()
                    page.wait_for_timeout(100)
                    page.locator("#box").evaluate("(el) => el.scrollTop = el.scrollHeight")
                    replay_frame.locator("#play").click()
                    page.wait_for_timeout(200)
                    assert page.locator("#box").evaluate("(el) => el.scrollTop") == 0
                    if start == 0:
                        replay_frame.locator("#play").click()
                        page.evaluate("""() => {
                          const box = document.querySelector('#box');
                          box.scrollTop = 500;
                          box.__studioUserAt = Date.now();
                        }""")
                        replay_frame.locator("#play").click()
                        page.wait_for_timeout(100)
                        assert page.locator("#box").evaluate("(el) => el.scrollTop") == 500
                finally:
                    page.close()
        finally:
            browser.close()


def test_replay_backfills_utterance_text_from_session_log(tmp_path: Path):
    from studio.voice_timeline import replay_data

    org_dir = tmp_path / "organizations" / "org"
    org_dir.mkdir(parents=True)
    (org_dir / "voice_mapping.json").write_text(json.dumps({"a": {"speaker": 1}, "b": {"speaker": 2}}), encoding="utf-8")
    log = [
        {"type": "session_meta", "organization": "org", "workflow": "wf", "talents": {"a": "A", "b": "B", "c": "C"}},
        {"type": "step", "talent_id": "a", "action": "x", "text": "**one** first"},
        {"type": "step", "talent_id": "c", "action": "x", "text": "silent"},
        {"type": "step", "talent_id": "b", "action": "x", "text": "second"},
        {"type": "step", "talent_id": "a", "action": "x", "text": "third"},
    ]
    (tmp_path / "sessions").mkdir()
    (tmp_path / "sessions" / "s1.jsonl").write_text("\n".join(json.dumps(r) for r in log), encoding="utf-8")
    audio_dir = tmp_path / "sessions" / "audio" / "s1"
    audio_dir.mkdir(parents=True)
    timeline = [
        {"kind": "step_done", "t": 4.0, "talent_id": "a"},
        {"kind": "step_done", "t": 6.0, "talent_id": "c"},
        {"kind": "step_done", "t": 9.0, "talent_id": "b"},
        {"kind": "step_done", "t": 12.0, "talent_id": "a"},
        {"kind": "utterance", "t": 5.0, "file": "01_a.wav", "duration": 1.0},
        {"kind": "utterance", "t": 10.0, "file": "02_b.wav", "duration": 1.0},
        {"kind": "utterance", "t": 13.0, "file": "03_a.wav", "duration": 1.0},
    ]
    (audio_dir / "timeline.jsonl").write_text("\n".join(json.dumps(e) for e in timeline), encoding="utf-8")

    texts = [e for e in replay_data(tmp_path, "s1")["events"] if e["kind"] == "utterance_text"]
    assert [(e["file"], e["t"], e["text"]) for e in texts] == [
        ("01_a.wav", 4.0, "one first"),
        ("02_b.wav", 9.0, "second"),
        ("03_a.wav", 12.0, "third"),
    ]

    # 件数や話者が合わないときは、誤った本文を付けない
    (tmp_path / "sessions" / "s1.jsonl").write_text(
        "\n".join(json.dumps(r) for r in log[:-1]), encoding="utf-8"
    )
    assert not [e for e in replay_data(tmp_path, "s1")["events"] if e["kind"] == "utterance_text"]


def test_replay_injects_user_input_before_talent_audio(tmp_path: Path):
    from studio.voice_timeline import replay_data

    org_dir = tmp_path / "organizations" / "org"
    org_dir.mkdir(parents=True)
    (org_dir / "voice_mapping.json").write_text(json.dumps({"a": {"speaker": 1}}), encoding="utf-8")
    log = [
        {"type": "session_meta", "organization": "org", "workflow": "wf", "talents": {"a": "A"}},
        {"type": "user_input", "text": "秋キャンプの行き先"},
        {"type": "step", "talent_id": "a", "action": "x", "text": "山がいいです"},
        {"type": "user_input", "text": "予算は？"},
        {"type": "step", "talent_id": "a", "action": "x", "text": "一万円です"},
    ]
    (tmp_path / "sessions").mkdir()
    (tmp_path / "sessions" / "u1.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in log), encoding="utf-8")
    audio_dir = tmp_path / "sessions" / "audio" / "u1"
    audio_dir.mkdir(parents=True)
    timeline = [
        {"kind": "step_start", "t": 0.0, "talent_id": "a"},
        {"kind": "utterance_text", "t": 1.0, "file": "01_a.wav", "talent_id": "a", "text": "山がいいです"},
        {"kind": "utterance", "t": 1.2, "file": "01_a.wav", "duration": 1.0},
        {"kind": "play_start", "t": 1.2, "file": "01_a.wav"},
        {"kind": "turn_end", "t": 4.0},
        {"kind": "step_start", "t": 20.0, "talent_id": "a"},
        {"kind": "utterance_text", "t": 21.0, "file": "02_a.wav", "talent_id": "a", "text": "一万円です"},
        {"kind": "utterance", "t": 21.2, "file": "02_a.wav", "duration": 1.0},
        {"kind": "play_start", "t": 21.2, "file": "02_a.wav"},
    ]
    (audio_dir / "timeline.jsonl").write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in timeline), encoding="utf-8")
    (audio_dir / "u01_user.wav").write_bytes(_wav(b"\x01\x00" * 24000))
    (audio_dir / "u02_user.wav").write_bytes(_wav(b"\x02\x00" * 12000))

    data = replay_data(tmp_path, "u1")
    assert data["names"]["user"] == "あなた"
    texts = [e for e in data["events"] if e["kind"] == "utterance_text" and e["talent_id"] == "user"]
    assert [e["text"] for e in texts] == ["秋キャンプの行き先", "予算は？"]
    first_talent = next(e for e in data["events"] if e.get("file") == "01_a.wav" and e["kind"] == "play_start")
    first_user = next(e for e in data["events"] if e.get("file") == "u01_user.wav" and e["kind"] == "play_start")
    assert first_user["t"] < first_talent["t"]
    second_user = next(e for e in data["events"] if e.get("file") == "u02_user.wav" and e["kind"] == "play_start")
    second_talent = next(e for e in data["events"] if e.get("file") == "02_a.wav" and e["kind"] == "play_start")
    assert second_user["t"] < second_talent["t"]


def test_user_read_false_disables_user_audio_in_replay(tmp_path: Path):
    from studio.voice_regen import missing_audio_files
    from studio.voice_timeline import replay_data

    org_dir = tmp_path / "organizations" / "org"
    org_dir.mkdir(parents=True)
    (org_dir / "voice_mapping.json").write_text(
        json.dumps({"a": {"speaker": 1}, "user": {"read": False}}),
        encoding="utf-8",
    )
    (tmp_path / "sessions").mkdir()
    (tmp_path / "sessions" / "u-disabled.jsonl").write_text(
        json.dumps({"type": "session_meta", "organization": "org"})
        + "\n"
        + json.dumps({"type": "user_input", "text": "question"}),
        encoding="utf-8",
    )
    audio_dir = tmp_path / "sessions" / "audio" / "u-disabled"
    audio_dir.mkdir(parents=True)
    timeline = [
        {"kind": "utterance_text", "t": 0.0, "file": "u01_user.wav", "talent_id": "user", "text": "question"},
        {"kind": "play_start", "t": 0.0, "file": "u01_user.wav"},
        {"kind": "utterance_text", "t": 1.0, "file": "01_a.wav", "talent_id": "a", "text": "answer"},
    ]
    (audio_dir / "timeline.jsonl").write_text(
        "\n".join(json.dumps(event) for event in timeline),
        encoding="utf-8",
    )

    data = replay_data(tmp_path, "u-disabled")

    assert not any(event.get("talent_id") == "user" for event in data["events"])
    assert "u01_user.wav" not in missing_audio_files(tmp_path, "u-disabled")
    assert any(event.get("file") == "01_a.wav" for event in data["events"])


@pytest.mark.parametrize("recorded_turns", [True, False])
def test_replay_restores_three_turns_without_overlapping_prior_audio(tmp_path: Path, recorded_turns: bool):
    from studio.voice_timeline import replay_data

    session_dir = tmp_path / "sessions"
    audio_dir = session_dir / "audio" / "turns"
    audio_dir.mkdir(parents=True)
    log = [{"type": "session_meta", "organization": "org", "talents": {"a": "A"}}]
    timeline = []
    for turn in range(1, 4):
        log.extend([
            {"type": "user_input", "text": f"question {turn}"},
            {"type": "step", "talent_id": "a", "text": f"answer {turn}"},
        ])
        start = (turn - 1) * 2.0
        fields = {"turn": turn} if recorded_turns else {}
        if recorded_turns:
            timeline.append({"kind": "turn_start", "t": start, **fields})
        timeline.extend([
            {"kind": "step_start", "t": start, "talent_id": "a", **fields},
            {"kind": "step_done", "t": start + 0.1, "talent_id": "a", **fields},
            {"kind": "utterance_text", "t": start + 0.1, "talent_id": "a",
             "file": f"0{turn}_a.wav", "text": f"answer {turn}", **fields},
            {"kind": "utterance", "t": start + 0.2, "file": f"0{turn}_a.wav", "duration": 5.0},
        ])
        (audio_dir / f"u0{turn}_user.wav").write_bytes(_wav(b"\x01\x00" * 24000))
    (session_dir / "turns.jsonl").write_text("\n".join(json.dumps(r) for r in log), encoding="utf-8")
    (audio_dir / "timeline.jsonl").write_text("\n".join(json.dumps(r) for r in timeline), encoding="utf-8")

    data = replay_data(tmp_path, "turns")
    events = data["events"]
    for turn in range(1, 4):
        user = next(e for e in events if e.get("kind") == "play_start" and e.get("file") == f"u0{turn}_user.wav")
        start = next(e for e in events if e.get("kind") == "step_start" and e.get("turn") == turn)
        assert user["t"] + 1 <= start["t"]
        if turn > 1:
            prior = next(e for e in events if e.get("kind") == "utterance" and e.get("file") == f"0{turn - 1}_a.wav")
            assert user["t"] >= prior["t"] + prior["duration"]
    assert any("ターンの順序" in warning for warning in data["warnings"]) is not recorded_turns


def test_replay_warns_when_legacy_turns_cannot_be_matched(tmp_path: Path):
    from studio.voice_timeline import replay_data

    audio_dir = tmp_path / "sessions" / "audio" / "ambiguous"
    audio_dir.mkdir(parents=True)
    log = [
        {"type": "session_meta", "organization": "org"},
        {"type": "user_input", "text": "first"},
        {"type": "step", "talent_id": "a", "text": "answer"},
        {"type": "user_input", "text": "second"},
        {"type": "step", "talent_id": "b", "text": "answer"},
    ]
    (tmp_path / "sessions" / "ambiguous.jsonl").write_text("\n".join(json.dumps(r) for r in log), encoding="utf-8")
    (audio_dir / "timeline.jsonl").write_text(json.dumps({"kind": "step_start", "t": 0, "talent_id": "a"}), encoding="utf-8")
    data = replay_data(tmp_path, "ambiguous")
    assert any("復元できません" in warning for warning in data["warnings"])
    assert any(e.get("unresolved") and e.get("text") == "second" for e in data["events"])
    assert not any(e.get("kind") == "play_start" and e.get("file") == "u02_user.wav" for e in data["events"])


def test_replay_keeps_unvoiced_answer_without_regenerating_it(tmp_path: Path):
    from studio.voice_regen import missing_audio_files
    from studio.voice_timeline import replay_data

    audio_dir = tmp_path / "sessions" / "audio" / "silent"
    audio_dir.mkdir(parents=True)
    log = [
        {"type": "session_meta", "organization": "org"},
        {"type": "user_input", "text": "question"},
        {"type": "step", "talent_id": "a", "text": "silent answer"},
    ]
    events = [
        {"kind": "turn_start", "t": 0, "turn": 1},
        {"kind": "step_start", "t": 0.1, "turn": 1, "talent_id": "a"},
        {"kind": "step_done", "t": 1, "turn": 1, "talent_id": "a"},
    ]
    (tmp_path / "sessions" / "silent.jsonl").write_text("\n".join(json.dumps(r) for r in log), encoding="utf-8")
    (audio_dir / "timeline.jsonl").write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")
    data = replay_data(tmp_path, "silent")
    text = next(e for e in data["events"] if e.get("text") == "silent answer")
    assert text["text_only"] is True
    assert text["file"] not in missing_audio_files(tmp_path, "silent")


def test_replay_page_sorts_scripts_and_uses_speaker_chunk_offsets():
    from playwright.sync_api import sync_playwright
    from studio.voice_timeline import _render_page

    data = {
        "warnings": ["推定した箇所があります"],
        "names": {"user": "あなた", "a": "A"},
        "events": [
            {"kind": "utterance_text", "t": 2, "file": "01_a.wav", "talent_id": "a", "text": "answer"},
            {"kind": "utterance_text", "t": 0, "file": "u01_user.wav", "talent_id": "user", "text": "question"},
            {"kind": "utterance", "t": 2, "file": "01_a.wav", "duration": 2},
            {"kind": "speaker_play", "t": 3, "end": 4, "file": "01_a.wav", "offset": 0},
            {"kind": "speaker_play", "t": 5, "end": 6, "file": "01_a.wav", "offset": 1},
        ],
    }
    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium がインストールされていません")
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content(_render_page(data))
            assert page.locator("#warning").inner_text() == "推定した箇所があります"
            assert page.evaluate("model.scripts.map(s => s.text)") == ["question", "answer"]
            assert page.evaluate("model.plays.map(p => p.offset)") == [0, 1]
        finally:
            browser.close()


def test_live_segment_completion_and_replay_reading_progress():
    from playwright.sync_api import sync_playwright
    from studio.voice_timeline import _render_page, playback_model

    events = [
        {"kind": "step_start", "t": 0, "talent_id": "a"},
        {"kind": "step_done", "t": 1, "talent_id": "a"},
        {"kind": "turn_end", "t": 1.1},
        {"kind": "utterance_partial", "t": 2, "file": "01_a.wav", "duration": 1},
        {"kind": "play_start", "t": 2, "file": "01_a.wav", "offset": 0, "duration": 1},
        {"kind": "play_stop", "t": 3, "file": "01_a.wav"},
    ]
    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium がインストールされていません")
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content(_render_page({"live": True, "events": events}))
            assert page.evaluate("model.ready") is False
            events += [
                {"kind": "utterance", "t": 4, "file": "01_a.wav", "duration": 2, "chunks": [[6, 1], [4, 1]]},
                {"kind": "play_start", "t": 5, "file": "01_a.wav", "offset": 1, "duration": 1},
            ]
            assert page.evaluate("(events) => buildModel(events).ready", events) is False
            events.append({"kind": "play_stop", "t": 6.4, "file": "01_a.wav"})
            result = page.evaluate(
                "(events) => { const m = buildModel(events); now = 5.5; "
                "return [m.ready, m.plays.map(p => [p.start, p.end]), readingProgress(m.plays[1])]; }",
                events,
            )
            assert result[0] is True
            assert result[1] == [[2, 3], [5, 6]]
            assert result[2] == pytest.approx(0.8)
            assert [(p["start"], p["end"]) for p in playback_model(events)["plays"]] == [(2, 3), (5, 6)]
        finally:
            browser.close()


def test_playback_model_shifts_later_recorded_segments_after_missing_audio():
    from studio.voice_timeline import playback_model

    events = [
        {"kind": "utterance", "t": 2, "file": "01_missing.wav", "duration": 10},
        {"kind": "utterance", "t": 3, "file": "02_recorded.wav", "duration": 6},
        {"kind": "play_start", "t": 3, "file": "02_recorded.wav", "offset": 0, "duration": 2},
        {"kind": "play_stop", "t": 5, "file": "02_recorded.wav"},
        {"kind": "play_start", "t": 5.5, "file": "02_recorded.wav", "offset": 2, "duration": 4},
        {"kind": "play_stop", "t": 9.5, "file": "02_recorded.wav"},
        {"kind": "utterance", "t": 11, "file": "03_later.wav", "duration": 2},
        {"kind": "play_start", "t": 11, "file": "03_later.wav", "duration": 2},
        {"kind": "play_stop", "t": 13, "file": "03_later.wav"},
        {"kind": "speaker_play", "t": 14, "end": 15, "file": "04_unmapped.wav"},
    ]

    plays = playback_model(events)["plays"]
    assert [(play["file"], play["start"], play["end"]) for play in plays] == [
        ("01_missing.wav", 2, 12),
        ("02_recorded.wav", 12.3, 14.3),
        ("02_recorded.wav", 14.8, 18.8),
        ("03_later.wav", 20.3, 22.3),
        ("04_unmapped.wav", 23.3, 24.3),
    ]


def test_timeline_divides_playback_bars_without_changing_playback():
    from playwright.sync_api import sync_playwright
    from studio.voice_timeline import _render_page, playback_model

    events = [
        {"kind": "utterance", "t": 0, "file": "01_a.wav", "duration": 6, "chunks": [[3, 1], [4, 2], [5, 3]]},
        {"kind": "play_start", "t": 1, "file": "01_a.wav", "offset": 0, "duration": 1},
        {"kind": "play_stop", "t": 2, "file": "01_a.wav"},
        {"kind": "play_start", "t": 3, "file": "01_a.wav", "offset": 1, "duration": 5},
        {"kind": "play_stop", "t": 8, "file": "01_a.wav"},
        {"kind": "end", "t": 9},
    ]
    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium がインストールされていません")
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content(_render_page({"events": events, "names": {"a": "話者"}}))
            assert page.evaluate("model.plays.map(p => [p.start, p.end])") == [[1, 2], [3, 8]]
            assert page.evaluate("model.lanes.at(-1).bars.map(b => [b.start, b.end, b.label])") == [
                [1, 2, "話者"], [3, 5, "話者"], [5, 8, "話者"],
            ]
            assert playback_model(events)["utterance_starts"] == [1]
            assert page.evaluate("""() => {
                const calls = [];
                const original = CanvasRenderingContext2D.prototype.fillText;
                CanvasRenderingContext2D.prototype.fillText = function(text, ...args) {
                    if (text === "話者") calls.push(text);
                    return original.call(this, text, ...args);
                };
                now = 9; render();
                CanvasRenderingContext2D.prototype.fillText = original;
                return calls.length;
            }""") == 3
            assert page.evaluate("""() => playbackBars({
                start: 10, end: 12, offset: 2, chunks: [[3, 1], [4, 2], [5, 3]]
            }).map(b => [b.start, b.end])""") == [[10, 11], [11, 12]]
            assert page.evaluate("playbackBars({start: 1, end: 2}).length") == 1
        finally:
            browser.close()


def test_long_timeline_fits_and_scrolls_without_large_canvas():
    import shutil

    from playwright.sync_api import sync_playwright
    from studio.voice_timeline import _render_page

    events = [
        {"kind": "synth", "t": 10, "end": 20, "engine": "http://engine:50021", "file": "01_a.wav"},
        {"kind": "synth", "t": 5300, "end": 5310, "engine": "http://engine:50021", "file": "02_a.wav"},
        {"kind": "end", "t": 5400},
    ]
    with sync_playwright() as playwright:
        bundled = Path(playwright.chromium.executable_path)
        executable = str(bundled) if bundled.is_file() else shutil.which("chromium")
        if not executable:
            pytest.skip("Playwright Chromium がインストールされていません")
        browser = playwright.chromium.launch(headless=True, executable_path=executable)
        try:
            page = browser.new_page(viewport={"width": 800, "height": 600}, device_scale_factor=2)
            page.set_content(_render_page({"events": events, "names": {}}))
            initial = page.evaluate("""() => {
                now = total;
                $("scale").value = "20";
                render();
                return {canvas: chartCv.width, view: view.clientWidth, full: view.scrollWidth};
            }""")
            assert initial["full"] > 100_000
            assert initial["canvas"] <= initial["view"] * 2 + 1

            page.evaluate("view.scrollLeft = 5305 * 20 - 150")
            page.wait_for_function("drawnSig.includes(`|${view.scrollLeft}|`) && view.scrollLeft > 100000")
            visible = page.evaluate("""() => {
                const lane = model.lanes.find(l => l.label === "engine");
                const x = Math.round((5305 * 20 - view.scrollLeft) * devicePixelRatio);
                const y = Math.round((lane.y + 8) * devicePixelRatio);
                const pixel = Array.from(chartCv.getContext("2d").getImageData(x, y, 1, 1).data);
                return {pixel, chartLeft: chartCv.getBoundingClientRect().left,
                        viewLeft: view.getBoundingClientRect().left};
            }""")
            assert visible["pixel"][0] > visible["pixel"][2]
            assert abs(visible["chartLeft"] - visible["viewLeft"]) < 1

            following = page.evaluate("""() => {
                view.scrollLeft = 0;
                now = 5305;
                playing = true;
                render();
                playing = false;
                return view.scrollLeft;
            }""")
            assert following > 100_000

            fit = page.evaluate("""() => {
                $("scale").value = "fit";
                now = total;
                render();
                const lane = model.lanes.find(l => l.label === "engine");
                const x = Math.round((model.map(5300) * pxPerSec() + 1) * devicePixelRatio);
                const y = Math.round((lane.y + 8) * devicePixelRatio);
                return {scale: pxPerSec(), full: view.scrollWidth, view: view.clientWidth,
                        canvas: chartCv.width,
                        pixel: Array.from(chartCv.getContext("2d").getImageData(x, y, 1, 1).data)};
            }""")
            assert fit["scale"] < 1
            assert fit["full"] == fit["view"]
            assert fit["canvas"] <= fit["view"] * 2 + 1
            assert fit["pixel"][0] > fit["pixel"][2]

            for regeneration in (False, True):
                live = browser.new_page(viewport={"width": 800, "height": 600}, device_scale_factor=2)
                live.set_content(_render_page({
                    "live": True, "regeneration": regeneration, "events": events[:-1], "names": {},
                }))
                metrics = live.evaluate("""() => {
                    now = 5400;
                    total = 5410;
                    render();
                    return {canvas: chartCv.width, view: view.clientWidth, scroll: view.scrollLeft};
                }""")
                assert metrics["canvas"] <= metrics["view"] * 2 + 1
                assert metrics["scroll"] > 100_000
                live.close()
        finally:
            browser.close()


def test_live_timeline_omits_unused_engine_lanes():
    from playwright.sync_api import sync_playwright
    from studio.voice_timeline import _render_page

    events = [
        {"kind": "step_start", "t": 0, "talent_id": "a", "turn": 1},
        {"kind": "synth_start", "t": 0.1, "engine": "http://active.test:50021", "file": "01_a.wav"},
        {"kind": "play_start", "t": 0.2, "file": "01_a.wav", "duration": 1},
    ]
    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium がインストールされていません")
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content(_render_page({
                "live": True,
                "play_lane": True,
                "engines": ["http://active.test:50021", "http://disabled.test:50021"],
                "events": events,
                "names": {"a": "話者"},
            }))
            labels = page.evaluate("model.lanes.map(lane => lane.label)")
            assert any("active.test" in label for label in labels)
            assert not any("disabled.test" in label for label in labels)
            assert labels[-1] == "ブラウザ再生"
        finally:
            browser.close()


def test_shared_replay_navigation_in_browser_and_terminal(tmp_path: Path):
    from playwright.sync_api import sync_playwright
    from studio.terminal_replay import ReplayPlan, ReplayPlay
    from studio.voice_timeline import _render_page, jump_utterance, playback_model

    events = [
        {"kind": "utterance", "t": 0, "file": "u01_user.wav", "duration": 1},
        {"kind": "play_start", "t": 0, "file": "u01_user.wav"},
        {"kind": "play_stop", "t": 1, "file": "u01_user.wav"},
        {"kind": "speaker_play", "t": 3, "end": 4, "file": "01_a.wav", "offset": 0},
        {"kind": "speaker_play", "t": 5, "end": 6, "file": "01_a.wav", "offset": 1},
        {"kind": "speaker_play", "t": 7, "end": 8, "file": "02_a.wav", "offset": 0},
        {"kind": "speaker_play", "t": 9, "end": 10, "file": "03_a.wav", "failed": True},
        {"kind": "utterance", "t": 10, "file": "04_a.wav", "duration": 1},
    ]
    shared = playback_model(events)
    assert shared["utterance_starts"] == [0, 3, 7, 10]
    assert [(p["start"], p["offset"]) for p in shared["plays"]] == [(0, 0), (3, 0), (5, 1), (7, 0), (10, 0)]
    plan = ReplayPlan("s", "", tmp_path, [], [], [ReplayPlay(**p) for p in shared["plays"]],
                      [], [], 11, True, {}, playback=shared)
    cases = [(0, -1, 0), (0, 1, 3), (3.1, 1, 7), (5, -1, 0),
             (5.01, -1, 3), (7.1, -1, 3), (10.1, 1, 10.1)]
    for position, direction, expected in cases:
        assert jump_utterance(shared, position, direction) == expected
        assert plan.jump(position, direction) == expected
    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium がインストールされていません")
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content(_render_page({"events": events, "playback": shared}))
            assert page.evaluate("model.plays.map(p => [p.start, p.end, p.file, p.offset])") == [
                [p["start"], p["end"], p["file"], p["offset"]] for p in shared["plays"]
            ]
            for position, direction, expected in cases:
                assert page.evaluate(
                    "([position, direction]) => { now = position; jumpUtterance(direction); return now; }",
                    [position, direction],
                ) == expected
        finally:
            browser.close()


def test_continuous_replay_skips_same_silence_in_browser_and_terminal():
    from playwright.sync_api import sync_playwright
    from studio.voice_timeline import _render_page, playback_model, skip_silence

    events = [
        {"kind": "speaker_play", "t": 2, "end": 4, "file": "01_a.wav"},
        {"kind": "speaker_play", "t": 3, "end": 6, "file": "02_b.wav"},
        {"kind": "speaker_play", "t": 6.2, "end": 7, "file": "03_c.wav"},
        {"kind": "speaker_play", "t": 10, "end": 11, "file": "04_d.wav"},
        {"kind": "end", "t": 13},
    ]
    shared = playback_model(events)
    cases = [(0, 1.7), (1.8, 1.8), (2, 2), (4.5, 4.5), (6.1, 6.1),
             (7, 9.7), (9.8, 9.8), (10.5, 10.5), (11, 14)]
    for position, expected in cases:
        assert skip_silence(shared, position, 14) == pytest.approx(expected)
    assert skip_silence(playback_model([]), 5, 14) == 5
    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium がインストールされていません")
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content(_render_page({"events": events, "playback": shared}))
            assert page.locator("#mode").input_value() == "continuous"
            for position, expected in cases:
                assert page.evaluate("(t) => skipSilence(t)", position) == pytest.approx(expected)
            page.set_content(_render_page({"events": [], "playback": playback_model([])}))
            assert page.evaluate("skipSilence(5)") == 5
        finally:
            browser.close()


def test_live_timeline_warns_when_only_raw_fallback_is_available():
    from playwright.sync_api import sync_playwright
    from studio.voice_timeline import _render_page

    executable = Path("/usr/bin/chromium")
    if not executable.is_file():
        pytest.skip("システム Chromium がありません")
    available = {"merged": False, "raw": True}

    def respond(route):
        merged = "/merged" in route.request.url
        if available["merged" if merged else "raw"]:
            route.fulfill(status=200, body='{"kind":"step_start","t":0,"talent_id":"test"}\n',
                          headers={"Access-Control-Allow-Origin": "*"})
        else:
            route.fulfill(status=404, headers={"Access-Control-Allow-Origin": "*"})

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, executable_path=str(executable))
        try:
            page = browser.new_page()
            page.route("http://example.test/**", respond)
            page.set_content(_render_page({
                "live": True, "timeline_url": "http://example.test/merged",
                "base": "http://example.test/raw/",
            }))
            page.evaluate("refresh()")
            assert "Call 先が表示されない" in page.locator("#warning").inner_text()
            available["merged"] = True
            page.evaluate("refresh()")
            assert page.locator("#warning").inner_text() == ""
            available["merged"] = False
            available["raw"] = False
            page.evaluate("refresh()")
            assert "タイムラインを取得できません" in page.locator("#warning").inner_text()
        finally:
            browser.close()


def test_live_replay_uses_snapshot_and_reports_fetch_failure(tmp_path: Path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from playwright.sync_api import sync_playwright
    from studio.voice_timeline import _render_page, mount_timeline_route, playback_model

    events = [
        {"kind": "speaker_play", "t": 1, "end": 2, "file": "01_a.wav", "offset": 0},
        {"kind": "speaker_play", "t": 3, "end": 4, "file": "01_a.wav", "offset": 1},
        {"kind": "speaker_play", "t": 5, "end": 6, "file": "02_a.wav", "offset": 0},
        {"kind": "end", "t": 6},
    ]
    audio = tmp_path / "sessions" / "audio" / "s"
    audio.mkdir(parents=True)
    timeline = audio / "timeline.jsonl"
    timeline.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    app = FastAPI()
    mount_timeline_route(app, tmp_path)
    mount_timeline_route(app, tmp_path)
    client = TestClient(app)
    response = client.get("/studio/audio/s/playback.json")
    assert response.status_code == 200
    snapshot = response.json()
    assert snapshot == {"events": events, "playback": playback_model(events)}
    assert client.get("/studio/audio/missing/playback.json").status_code == 404
    timeline.write_text("{", encoding="utf-8")
    assert client.get("/studio/audio/s/playback.json").status_code == 422
    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium がインストールされていません")
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.route("**/playback.json?*", lambda route: route.fulfill(json=snapshot))
            page.set_content(_render_page({"live": True, "playback_url": "http://example.test/playback.json"}))
            page.evaluate("toReplay()")
            page.evaluate("pause()")
            assert page.evaluate("LIVE") is False
            assert page.evaluate("DATA.playback.utterance_starts") == [1, 5]
            assert page.evaluate("skipSilence(0)") == pytest.approx(0.7)
            assert page.evaluate("() => { now = 1.1; jumpUtterance(1); return now; }") == 5
            page.close()
            page = browser.new_page()
            page.route("**/playback.json?*", lambda route: route.fulfill(status=404))
            page.set_content(_render_page({
                "live": True, "events": events,
                "playback_url": "http://example.test/playback.json",
            }))
            page.evaluate("toReplay()")
            page.evaluate("pause()")
            assert page.evaluate("LIVE") is False
            assert "ライブ記録から再生します" in page.locator("#warning").inner_text()
            assert page.evaluate("DATA.playback.utterance_starts") == [1, 5]
            assert page.evaluate("skipSilence(0)") == pytest.approx(0.7)
            page.close()
            page = browser.new_page()
            page.route("**/playback.json?*", lambda route: route.fulfill(status=503))
            page.set_content(_render_page({"live": True, "playback_url": "http://example.test/playback.json"}))
            page.evaluate("toReplay()")
            assert page.evaluate("LIVE") is True
            assert "HTTP 503" in page.locator("#warning").inner_text()
        finally:
            browser.close()


def test_missing_audio_includes_user_input(tmp_path: Path):
    from studio.voice_regen import missing_audio_files

    org_dir = tmp_path / "organizations" / "org"
    org_dir.mkdir(parents=True)
    (org_dir / "voice_mapping.json").write_text(json.dumps({"a": {"speaker": 1}}), encoding="utf-8")
    log = [
        {"type": "session_meta", "organization": "org", "talents": {"a": "A"}},
        {"type": "user_input", "text": "こんにちは"},
        {"type": "step", "talent_id": "a", "text": "はい"},
    ]
    (tmp_path / "sessions").mkdir()
    (tmp_path / "sessions" / "u2.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in log), encoding="utf-8")
    audio_dir = tmp_path / "sessions" / "audio" / "u2"
    audio_dir.mkdir(parents=True)
    (audio_dir / "timeline.jsonl").write_text(
        json.dumps({"kind": "utterance_text", "t": 1.0, "file": "01_a.wav", "talent_id": "a", "text": "はい"}) + "\n",
        encoding="utf-8",
    )
    missing = missing_audio_files(tmp_path, "u2")
    assert "u01_user.wav" in missing
    assert "01_a.wav" in missing


def _regen_session(tmp_path: Path) -> Path:
    org_dir = tmp_path / "organizations" / "org"
    org_dir.mkdir(parents=True)
    (org_dir / "voice_mapping.json").write_text(json.dumps({"a": {"speaker": 1}}), encoding="utf-8")
    (tmp_path / "voice_dictionary.json").write_text(json.dumps({"株探": "カブタン"}), encoding="utf-8")
    (tmp_path / "sessions").mkdir()
    (tmp_path / "sessions" / "r1.jsonl").write_text(
        json.dumps({"type": "session_meta", "organization": "org", "workflow": "wf", "talents": {"a": "A"}}),
        encoding="utf-8",
    )
    audio_dir = tmp_path / "sessions" / "audio" / "r1"
    audio_dir.mkdir(parents=True)
    events = [
        {"kind": "utterance_text", "t": 1.0, "file": "01_a.wav", "talent_id": "a", "text": "株探です。二文目。"},
        {"kind": "utterance_text", "t": 5.0, "file": "02_a.wav", "talent_id": "a", "text": "続きです。"},
        {"kind": "utterance", "t": 2.0, "file": "01_a.wav", "duration": 1.0},
        {"kind": "utterance", "t": 6.0, "file": "02_a.wav", "duration": 1.0},
    ]
    (audio_dir / "timeline.jsonl").write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in events), encoding="utf-8")
    return audio_dir


def test_unrecorded_session_reconstructs_audio_and_reuses_it(tmp_path: Path, monkeypatch):
    from threading import Event
    from studio.terminal_replay import load_replay
    from studio.voice_regen import missing_audio_files, regenerate_audio
    from studio.voice_stats import collect_synth_stats
    from studio.voice_timeline import replay_data, replay_iframe_html

    org = tmp_path / "organizations" / "org"
    org.mkdir(parents=True)
    (org / "voice_mapping.json").write_text(json.dumps({
        "a": {"speaker": 1, "variants": [{"when_action": "判定", "speaker": 9}]},
        "b": {"speaker": 2, "when_action": "読む"},
        "_roles": {"moderator": {"speed": 0.8}},
    }), encoding="utf-8")
    (tmp_path / "voice_dictionary.json").write_text(json.dumps({"株探": "カブタン"}), encoding="utf-8")
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    records = [
        {"type": "session_meta", "organization": "org", "talents": {"a": "A", "b": "B", "c": "C"}},
        {"type": "user_input", "text": "質問"},
        {"type": "step", "talent_id": "a", "action": "判定", "slot": "moderator", "text": "**株探**"},
        {"type": "step", "talent_id": "b", "action": "休み", "text": "非対象"},
        {"type": "step", "talent_id": "c", "text": "声なし"},
        {"type": "user_input", "text": "次"},
        {"type": "step", "talent_id": "a", "action": "通常", "text": "回答"},
        {"type": "step", "talent_id": "b", "action": "読む", "text": "最後"},
        {"type": "step", "talent_id": "a", "text": ""},
    ]
    log = sessions / "saved.jsonl"
    log.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records), encoding="utf-8")
    original = log.read_bytes()
    audio = sessions / "audio" / "saved"
    audio.mkdir(parents=True)
    (audio / "01_a.wav").write_bytes(b"existing unrelated audio")
    expected = ["u01_user.wav", "01_a.wav", "u02_user.wav", "04_a.wav", "05_b.wav"]
    assert missing_audio_files(tmp_path, "saved", allow_unrecorded=True) == expected

    cancelled = Event()
    cancelled.set()
    assert "中止" in regenerate_audio(
        tmp_path, "saved", urls=["http://e1"], cancel=cancelled, allow_unrecorded=True,
    ).message
    monkeypatch.setattr(voice, "engine_available", lambda _url: False)
    assert "接続できない" in regenerate_audio(
        tmp_path, "saved", urls=["http://e1"], allow_unrecorded=True,
    ).message
    assert missing_audio_files(tmp_path, "saved", allow_unrecorded=True) == expected

    calls = {}
    failing = True
    def fake(text, entry, _url):
        calls[text] = dict(entry)
        if failing and text == "回答":
            raise OSError("合成失敗")
        return _wav(b"\x01\x00" * 2400)

    monkeypatch.setattr(voice, "engine_available", lambda _url: True)
    monkeypatch.setattr(voice, "synthesize", fake)
    result = regenerate_audio(tmp_path, "saved", urls=["http://e1"], allow_unrecorded=True)
    assert result.created == [filename for filename in expected if filename != "04_a.wav"]
    assert result.failed == ["04_a.wav"]
    assert missing_audio_files(tmp_path, "saved", allow_unrecorded=True) == ["04_a.wav"]
    failing = False
    assert regenerate_audio(tmp_path, "saved", urls=["http://e1"], allow_unrecorded=True).created == ["04_a.wav"]
    assert calls["カブタン"]["speaker"] == 9 and calls["カブタン"]["speed"] == 0.8
    assert calls["回答"]["speaker"] == 1 and calls["最後"]["speaker"] == 2
    assert calls["質問"]["speaker"] == 8
    assert "非対象" not in calls and "声なし" not in calls
    assert not missing_audio_files(tmp_path, "saved", allow_unrecorded=True)
    assert (audio / "01_a.wav").read_bytes() == b"existing unrelated audio"
    assert not (audio / "timeline.jsonl").exists() and log.read_bytes() == original
    data = replay_data(tmp_path, "saved", allow_unrecorded=True)
    assert [p["file"] for p in data["playback"]["plays"]] == expected
    assert any("実際のタイミング記録がない" in w for w in data["warnings"])
    assert any("役割の記録がない" in w for w in data["warnings"])
    assert any("声設定がない" in w for w in data["warnings"])
    plan = load_replay(tmp_path, "saved")
    assert [p.file for p in plan.plays] == expected
    assert [t.text for t in plan.texts] == ["質問", "**株探**", "非対象", "声なし", "次", "回答", "最後", ""]
    assert plan.jump(0, 1) == pytest.approx(data["playback"]["plays"][1]["start"])
    assert "reconstructed/" in replay_iframe_html(tmp_path, "saved", allow_unrecorded=True)
    stats, count = collect_synth_stats(tmp_path)
    assert count == 1 and sum(stat.regenerated for stat in stats) == 5
    assert sum(stat.failed for stat in stats) == 1

    calls.clear()
    assert not regenerate_audio(tmp_path, "saved", urls=["http://e1"], allow_unrecorded=True).created
    assert not calls
    result = regenerate_audio(tmp_path, "saved", urls=["http://e1"], force=True, allow_unrecorded=True)
    assert result.created == expected and len(calls) == 5
    assert (audio / "01_a.wav").read_bytes() == b"existing unrelated audio"
    assert not (audio / "timeline.jsonl").exists() and log.read_bytes() == original


def test_regenerate_audio_creates_only_missing_files(tmp_path: Path, monkeypatch):
    from studio.voice_regen import missing_audio_files, regenerate_audio

    audio_dir = _regen_session(tmp_path)
    (audio_dir / "01_a.wav").write_bytes(_wav(b"\x09\x00"))
    spoken: list[str] = []

    def fake(text, entry, base_url=voice.DEFAULT_BASE_URL):
        spoken.append(text)
        return _wav(b"\x01\x00")

    monkeypatch.setattr(voice, "synthesize", fake)
    monkeypatch.setattr(voice, "engine_available", lambda url=None: True)
    assert missing_audio_files(tmp_path, "r1") == ["02_a.wav"]

    result = regenerate_audio(tmp_path, "r1", urls=["http://e1"])
    assert result.created == ["02_a.wav"] and not result.failed
    assert spoken == ["続きです。"]
    assert (audio_dir / "02_a.wav").is_file()
    assert audio_dir.joinpath("01_a.wav").read_bytes() == _wav(b"\x09\x00")
    assert missing_audio_files(tmp_path, "r1") == []
    assert regenerate_audio(tmp_path, "r1", urls=["http://e1"]).message == "再生成が必要な音声はありません"


def test_regenerate_audio_force_applies_dictionary_and_overwrites(tmp_path: Path, monkeypatch):
    from studio.voice_regen import regenerate_audio

    audio_dir = _regen_session(tmp_path)
    (audio_dir / "01_a.wav").write_bytes(_wav(b"\x09\x00"))
    (audio_dir / "02_a.wav").write_bytes(_wav(b"\x09\x00"))
    spoken: list[str] = []

    def fake(text, entry, base_url=voice.DEFAULT_BASE_URL):
        spoken.append(text)
        return _wav(b"\x01\x00")

    monkeypatch.setattr(voice, "synthesize", fake)
    monkeypatch.setattr(voice, "engine_available", lambda url=None: True)
    result = regenerate_audio(tmp_path, "r1", urls=["http://e1", "http://e2"], force=True)

    assert sorted(result.created) == ["01_a.wav", "02_a.wav"]
    assert "カブタンです。二文目。" in spoken
    assert audio_dir.joinpath("01_a.wav").read_bytes() == _wav(b"\x01\x00")


def test_regenerate_audio_reports_when_engine_unreachable(tmp_path: Path, monkeypatch):
    from studio.voice_regen import regenerate_audio

    _regen_session(tmp_path)
    monkeypatch.setattr(voice, "engine_available", lambda url=None: False)
    result = regenerate_audio(tmp_path, "r1", urls=["http://e1"])
    assert result.failed == ["01_a.wav", "02_a.wav"] and "接続できない" in result.message


def test_regeneration_timeline_records_real_concurrent_synthesis(tmp_path: Path, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from studio.voice_regen import regenerate_audio
    from studio.voice_timeline import RegenerationTimeline

    audio = _regen_session(tmp_path)
    original = (audio / "timeline.jsonl").read_bytes()
    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(voice, "engine_available", lambda _url: True)

    def synthesize(*_args):
        entered.set()
        assert release.wait(5)
        return _wav(b"\x01\x00")

    monkeypatch.setattr(voice, "synthesize", synthesize)
    progress = RegenerationTimeline()
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(regenerate_audio, tmp_path, "r1", urls=["http://e1"], progress=progress)
            assert entered.wait(5)
            active = progress.snapshot()
            assert len(active) == 1 and active[0]["kind"] == "synth_start"
            assert active[0]["file"] == "01_a.wav" and active[0]["engine"] == "http://e1"
            release.set()
            result = future.result(timeout=5)
    finally:
        release.set()
    events = progress.snapshot()
    starts = {event["job"]: event for event in events if event["kind"] == "synth_start"}
    done = {event["job"]: event for event in events if event["kind"] == "synth"}
    assert len(starts) == 2 and starts.keys() == done.keys()
    assert all(done[job]["end"] >= start["t"] and not done[job]["failed"] for job, start in starts.items())
    assert len(result.created) == 2 and (audio / "timeline.jsonl").read_bytes() == original


def test_regeneration_saves_each_run_and_aggregates_measurements(tmp_path: Path, monkeypatch):
    from datetime import datetime
    from studio.voice_regen import regenerate_audio
    from studio.voice_stats import REGENERATION_DIR, collect_synth_stats

    audio = _regen_session(tmp_path)
    original = (audio / "timeline.jsonl").read_bytes()
    monkeypatch.setattr(voice, "engine_available", lambda _url: True)
    monkeypatch.setattr(voice, "engine_names_by_url", lambda _root: {"http://e1": "engine-one"})
    monkeypatch.setattr(voice, "split_for_speech", lambda _text: ["first", "second"])

    def synthesize(text, *_args):
        if text == "second":
            raise OSError("test failure")
        return _wav(b"\x01\x00")

    monkeypatch.setattr(voice, "synthesize", synthesize)
    for _ in range(2):
        result = regenerate_audio(tmp_path, "r1", urls=["http://e1"], force=True)
        assert len(result.failed) == 2 and not result.log_error
    paths = sorted((audio / REGENERATION_DIR).glob("*.jsonl"))
    assert len(paths) == 2
    for path in paths:
        contents = path.read_text(encoding="utf-8")
        assert "first" not in contents and "second" not in contents
        events = [json.loads(line) for line in contents.splitlines()]
        assert events[0]["kind"] == "regeneration_start" and events[0]["force"]
        assert events[-1] == {"kind": "regeneration_end", "cancelled": False}
        synths = [event for event in events if event["kind"] == "synth"]
        assert len(synths) == 4 and sum(event["failed"] for event in synths) == 2
        assert all(event["engine_name"] == "engine-one" and event["engine"] == "http://e1" for event in synths)
        assert all(event["end"] >= event["t"] and event["chars"] in (5, 6) for event in synths)
        assert all(datetime.fromisoformat(event["started_at"]).utcoffset() is not None for event in synths)
    assert (audio / "timeline.jsonl").read_bytes() == original
    stats, count = collect_synth_stats(tmp_path)
    assert count == 1
    stat = next(stat for stat in stats if stat.name == "engine-one")
    assert stat.calls == stat.regenerated == stat.with_chars == 4 and stat.failed == 4


@pytest.mark.parametrize("fail_mode", ["x", "a"])
def test_regeneration_reports_measurement_write_error(tmp_path: Path, monkeypatch, fail_mode):
    from studio.voice_regen import regenerate_audio
    from studio.voice_stats import REGENERATION_DIR

    audio = _regen_session(tmp_path)
    original_open = Path.open

    def failing_open(path, mode="r", *args, **kwargs):
        if path.parent.name == REGENERATION_DIR and mode == fail_mode:
            raise OSError("measurement disk error")
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", failing_open)
    monkeypatch.setattr(voice, "engine_available", lambda _url: True)
    monkeypatch.setattr(voice, "synthesize", lambda *_args: _wav(b"\x01\x00"))
    result = regenerate_audio(tmp_path, "r1", urls=["http://e1"])
    assert len(result.created) == 2 and (audio / "01_a.wav").is_file()
    assert "measurement disk error" in result.log_error and result.log_error in result.message


@pytest.mark.parametrize("regenerate", [False, True])
def test_synthesis_assigns_next_chunk_to_free_engine(tmp_path: Path, monkeypatch, regenerate):
    import threading
    from studio.voice_regen import regenerate_audio

    slow_started, release_slow, fast_finished = threading.Event(), threading.Event(), threading.Event()
    lock = threading.Lock()
    active = {"http://slow": 0, "http://fast": 0}
    calls = {"http://slow": 0, "http://fast": 0}
    overlaps = []
    errors = []
    monkeypatch.setattr(voice, "engine_available", lambda _url: True)
    monkeypatch.setattr(voice, "split_for_speech", lambda _text: ["one", "two", "three", "four"])

    def synthesize(text, _entry, url):
        with lock:
            active[url] += 1
            calls[url] += 1
            if active[url] > 1:
                overlaps.append(url)
        try:
            if url == "http://slow":
                slow_started.set()
                assert release_slow.wait(5)
            else:
                assert slow_started.wait(5)
                with lock:
                    if calls[url] >= 3:
                        fast_finished.set()
            return _wav(bytes([{"one": 1, "two": 2, "three": 3, "four": 4}[text], 0]))
        finally:
            with lock:
                active[url] -= 1

    monkeypatch.setattr(voice, "synthesize", synthesize)
    if regenerate:
        _regen_session(tmp_path)

    def run():
        try:
            if regenerate:
                result = regenerate_audio(tmp_path, "r1", urls=["http://slow", "http://fast"])
                assert not result.failed and len(result.created) == 2
            else:
                reader = VoiceReader(tmp_path, {"a": {"speaker": 1}}, play=False,
                                     base_url=["http://slow", "http://fast"])
                reader.begin_session("live")
                reader.handle(EngineEvent("step_done", {"talent_id": "a", "text": "test"}))
                reader.close()
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert slow_started.wait(5)
        assert fast_finished.wait(3), "空いている ENGINE に後続の文が割り振られません"
        with lock:
            assert calls["http://slow"] == 1
            assert not overlaps
    finally:
        release_slow.set()
        worker.join(timeout=10)
    assert not worker.is_alive() and not errors
    assert not overlaps
    wav_path = tmp_path / "sessions" / "audio" / ("r1" if regenerate else "live") / "01_a.wav"
    with wave.open(str(wav_path), "rb") as wav:
        assert wav.readframes(wav.getnframes()) == b"\x01\x00\x02\x00\x03\x00\x04\x00"


@pytest.mark.parametrize("regenerate", [False, True])
def test_synthesis_uses_past_speeds_to_keep_long_chunks_off_slow_engine(tmp_path: Path, monkeypatch, regenerate):
    import threading
    from studio.voice_regen import regenerate_audio

    if regenerate:
        _regen_session(tmp_path)
    history = tmp_path / "sessions" / "audio" / "history"
    history.mkdir(parents=True)
    (history / "timeline.jsonl").write_text("\n".join(json.dumps(r) for r in [
        {"kind": "synth", "engine": "http://fast", "t": 0, "end": 3, "chars": 100},
        {"kind": "synth", "engine": "http://slow", "t": 0, "end": 20, "chars": 100},
    ]), encoding="utf-8")
    fast_started, release, second_lease, slow_started = (threading.Event() for _ in range(4))
    lock = threading.Lock()
    attempts = 0
    calls = []
    errors = []
    original_lease = voice.EnginePool.lease

    def track_lease(pool, *args, **kwargs):
        nonlocal attempts
        with lock:
            attempts += 1
            if attempts >= 2:
                second_lease.set()
        return original_lease(pool, *args, **kwargs)

    def synthesize(text, _entry, url):
        with lock:
            calls.append((text, url))
            first = len(calls) == 1
        if url == "http://slow":
            slow_started.set()
        if first:
            fast_started.set()
            assert release.wait(5)
        return _wav(b"\x01\x00" * 24)

    monkeypatch.setattr(voice.EnginePool, "lease", track_lease)
    monkeypatch.setattr(voice, "engine_available", lambda _url: True)
    monkeypatch.setattr(voice, "split_for_speech", lambda _text: ["a" * 100, "b" * 110])
    monkeypatch.setattr(voice, "synthesize", synthesize)

    def run():
        try:
            if regenerate:
                result = regenerate_audio(tmp_path, "r1", urls=["http://slow", "http://fast"])
                assert not result.failed
            else:
                reader = VoiceReader(tmp_path, {"a": {"speaker": 1}}, play=False,
                                     base_url=["http://slow", "http://fast"])
                reader.begin_session("live")
                reader.handle(EngineEvent("step_done", {"talent_id": "a", "text": "test"}))
                reader.close()
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert fast_started.wait(5) and second_lease.wait(5)
        assert not slow_started.wait(0.3)
    finally:
        release.set()
        worker.join(timeout=10)
    assert not worker.is_alive() and not errors
    assert len(calls) >= 2 and all(url == "http://fast" for _, url in calls)


def test_engine_pool_uses_idle_slow_engine_for_short_work():
    import threading

    pool = voice.EnginePool(["slow", "fast"], {"slow": 0.2, "fast": 0.03})
    first = pool.lease(chars=100)
    assert first.url == "fast"
    waiting = threading.Event()
    assigned = []

    def long_work():
        waiting.set()
        with pool.lease(timeout=3, chars=100) as lease:
            assigned.append(lease.url)

    thread = threading.Thread(target=long_work)
    thread.start()
    try:
        assert waiting.wait(1)
        with pool.lease(timeout=1, chars=1) as short:
            assert short.url == "slow"
    finally:
        first.__exit__(None, None, None)
        thread.join(timeout=5)
    assert not thread.is_alive() and assigned == ["fast"]


def test_engine_pool_reassigns_waiting_work_when_engine_is_retired():
    import threading

    pool = voice.EnginePool(["slow", "fast"], {"slow": 0.2, "fast": 0.03})
    first = pool.lease(chars=100)
    entered, done = threading.Event(), threading.Event()
    assigned = []

    def long_work():
        entered.set()
        with pool.lease(timeout=3, chars=100) as lease:
            assigned.append(lease.url)
        done.set()

    thread = threading.Thread(target=long_work)
    thread.start()
    try:
        assert entered.wait(1)
        first.retired = True
        first.__exit__(None, None, None)
        assert done.wait(3)
    finally:
        thread.join(timeout=5)
    assert not thread.is_alive() and assigned == ["slow"]
    pool.add("fast")
    with pool.lease(timeout=1, chars=100) as lease:
        assert lease.url == "fast"


def test_engine_pool_timeout_releases_waiting_reservation():
    import queue

    pool = voice.EnginePool(["slow", "fast"], {"slow": 0.2, "fast": 0.03})
    first = pool.lease(chars=100)
    try:
        with pytest.raises(queue.Empty):
            pool.lease(timeout=0.01, chars=100)
    finally:
        first.__exit__(None, None, None)
    with pool.lease(timeout=1, chars=100) as lease:
        assert lease.url == "fast"


def test_regeneration_prioritizes_long_chunks_but_joins_in_original_order(tmp_path: Path, monkeypatch):
    from studio.voice_regen import regenerate_audio

    audio = _regen_session(tmp_path)
    history = tmp_path / "sessions" / "audio" / "history"
    history.mkdir()
    (history / "timeline.jsonl").write_text(json.dumps({
        "kind": "synth", "engine": "http://e1", "t": 0, "end": 1, "chars": 100,
    }), encoding="utf-8")
    calls = []
    monkeypatch.setattr(voice, "engine_available", lambda _url: True)
    monkeypatch.setattr(voice, "split_for_speech", lambda _text: ["a", "bbbb", "cc"])
    monkeypatch.setattr(
        voice, "synthesize", lambda text, *_args: calls.append(text) or _wav(bytes([ord(text[0]), 0])),
    )
    result = regenerate_audio(tmp_path, "r1", urls=["http://e1"])
    assert not result.failed and len(result.created) == 2
    assert calls[:2] == ["bbbb", "bbbb"]
    with wave.open(str(audio / "01_a.wav"), "rb") as wav:
        assert wav.readframes(wav.getnframes()) == b"a\x00b\x00c\x00"


def test_regeneration_cancels_workers_waiting_for_faster_engine(tmp_path: Path, monkeypatch):
    import threading
    from studio.voice_regen import regenerate_audio

    _regen_session(tmp_path)
    history = tmp_path / "sessions" / "audio" / "history"
    history.mkdir()
    (history / "timeline.jsonl").write_text("\n".join(json.dumps(r) for r in [
        {"kind": "synth", "engine": "http://fast", "t": 0, "end": 3, "chars": 100},
        {"kind": "synth", "engine": "http://slow", "t": 0, "end": 20, "chars": 100},
    ]), encoding="utf-8")
    entered, release, second_lease, cancel = (threading.Event() for _ in range(4))
    calls, results = [], []
    lock = threading.Lock()
    attempts = 0
    original_lease = voice.EnginePool.lease

    def track_lease(pool, *args, **kwargs):
        nonlocal attempts
        with lock:
            attempts += 1
            if attempts >= 2:
                second_lease.set()
        return original_lease(pool, *args, **kwargs)

    def synthesize(_text, _entry, url):
        calls.append(url)
        entered.set()
        assert release.wait(5)
        return _wav(b"\x01\x00")

    monkeypatch.setattr(voice.EnginePool, "lease", track_lease)
    monkeypatch.setattr(voice, "engine_available", lambda _url: True)
    monkeypatch.setattr(voice, "split_for_speech", lambda _text: ["a" * 100, "b" * 110])
    monkeypatch.setattr(voice, "synthesize", synthesize)
    thread = threading.Thread(target=lambda: results.append(
        regenerate_audio(tmp_path, "r1", urls=["http://slow", "http://fast"], cancel=cancel)
    ))
    thread.start()
    try:
        assert entered.wait(5) and second_lease.wait(5)
        cancel.set()
    finally:
        release.set()
        thread.join(timeout=10)
    assert not thread.is_alive() and len(calls) == 1
    assert "中止" in results[0].message


@pytest.mark.parametrize("regenerate", [False, True])
def test_synthesis_deduplicates_engine_urls(tmp_path: Path, monkeypatch, regenerate):
    import threading
    from studio.voice_regen import regenerate_audio

    entered, release, overlap = threading.Event(), threading.Event(), threading.Event()
    lock = threading.Lock()
    active = 0
    errors = []
    monkeypatch.setattr(voice, "engine_available", lambda _url: True)
    monkeypatch.setattr(voice, "split_for_speech", lambda _text: ["one", "two"])

    def synthesize(_text, _entry, _url):
        nonlocal active
        with lock:
            active += 1
            if active > 1:
                overlap.set()
        try:
            entered.set()
            assert release.wait(5)
            return _wav(b"\x01\x00")
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(voice, "synthesize", synthesize)
    if regenerate:
        _regen_session(tmp_path)

    def run():
        try:
            if regenerate:
                result = regenerate_audio(tmp_path, "r1", urls=["http://engine", "http://engine"])
                assert not result.failed
            else:
                reader = VoiceReader(tmp_path, {"a": {"speaker": 1}}, play=False,
                                     base_url=["http://engine", "http://engine"])
                reader.begin_session("live")
                reader.handle(EngineEvent("step_done", {"talent_id": "a", "text": "test"}))
                reader.close()
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert entered.wait(5)
        assert not overlap.wait(0.2)
    finally:
        release.set()
        worker.join(timeout=10)
    assert not worker.is_alive() and not errors and not overlap.is_set()


def test_regeneration_web_timeline_keeps_overlapping_jobs_separate():
    from playwright.sync_api import sync_playwright
    from studio.voice_timeline import RegenerationTimeline, _render_page

    progress = RegenerationTimeline()
    first = progress.begin("http://engine", "01_a.wav")
    progress.begin("http://engine", "02_b.wav")
    progress.finish(first, failed=True)
    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium がインストールされていません")
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content(_render_page({
                "live": True, "regeneration": True, "engines": ["http://engine"],
                "names": {"a": "A", "b": "B"}, "events": progress.snapshot(),
            }))
            assert page.evaluate("model.lanes.map(lane => lane.label)") == ["engine"]
            assert page.evaluate("model.lanes[0].bars.map(bar => !!bar.open).sort()") == [False, True]
        finally:
            browser.close()


@pytest.mark.parametrize("force", [False, True])
def test_regenerate_audio_does_not_save_partial_speech(tmp_path: Path, monkeypatch, force):
    from studio.voice_regen import regenerate_audio
    from studio.voice_timeline import RegenerationTimeline

    audio_dir = _regen_session(tmp_path)
    (audio_dir / "02_a.wav").write_bytes(_wav(b"\x09\x00"))
    monkeypatch.setattr(voice, "engine_available", lambda _url: True)
    monkeypatch.setattr(voice, "split_for_speech", lambda _text: ["first", "second"])

    def synthesize(text, *_args):
        if text == "second":
            raise OSError("音声合成失敗")
        return _wav(b"\x01\x00")

    monkeypatch.setattr(voice, "synthesize", synthesize)
    progress = RegenerationTimeline()
    result = regenerate_audio(tmp_path, "r1", urls=["http://e1"], force=force, progress=progress)
    assert result.failed == (["01_a.wav", "02_a.wav"] if force else ["01_a.wav"])
    assert not result.created
    assert "作れませんでした" in result.message
    assert not (audio_dir / "01_a.wav").exists()
    assert (audio_dir / "02_a.wav").read_bytes() == _wav(b"\x09\x00")
    assert any(event.get("failed") for event in progress.snapshot() if event["kind"] == "synth")


def test_regenerate_audio_cancels_queued_jobs(tmp_path: Path, monkeypatch):
    import threading
    from concurrent.futures import Future, ThreadPoolExecutor
    from studio.voice_regen import regenerate_audio

    audio_dir = _regen_session(tmp_path)
    entered, release, submitted, queued_cancelled, cancel = (threading.Event() for _ in range(5))
    calls = []
    results = []
    monkeypatch.setattr(voice, "engine_available", lambda _url: True)
    monkeypatch.setattr(voice, "split_for_speech", lambda text: [text])

    def synthesize(text, *_args):
        calls.append(text)
        entered.set()
        assert release.wait(5)
        return _wav(b"\x01\x00")

    original_cancel = Future.cancel
    original_submit = ThreadPoolExecutor.submit
    submitted_count = 0

    def capture_submit(pool, *args, **kwargs):
        nonlocal submitted_count
        future = original_submit(pool, *args, **kwargs)
        submitted_count += 1
        if submitted_count == 2:
            submitted.set()
        return future

    def capture_cancel(future):
        value = original_cancel(future)
        if value:
            queued_cancelled.set()
        return value

    monkeypatch.setattr(voice, "synthesize", synthesize)
    monkeypatch.setattr(ThreadPoolExecutor, "submit", capture_submit)
    monkeypatch.setattr(Future, "cancel", capture_cancel)
    worker = threading.Thread(target=lambda: results.append(
        regenerate_audio(tmp_path, "r1", urls=["http://e1"], cancel=cancel)
    ))
    worker.start()
    try:
        assert entered.wait(5)
        assert submitted.wait(5)
        cancel.set()
        assert queued_cancelled.wait(5)
    finally:
        release.set()
        worker.join(timeout=10)
    assert not worker.is_alive()
    assert len(calls) == 1
    assert "中止" in results[0].message
    assert not (audio_dir / "01_a.wav").exists()
    assert not (audio_dir / "02_a.wav").exists()
    paths = list((audio_dir / "regeneration").glob("*.jsonl"))
    assert len(paths) == 1
    events = [json.loads(line) for line in paths[0].read_text(encoding="utf-8").splitlines()]
    assert len([event for event in events if event["kind"] == "synth"]) == 1
    assert events[-1] == {"kind": "regeneration_end", "cancelled": True}


def test_voice_cleanup_deletes_only_regenerable_old_wavs(tmp_path: Path):
    import os
    import time
    from datetime import datetime

    from studio import voice_cleanup

    org_dir = tmp_path / "organizations" / "org"
    org_dir.mkdir(parents=True)
    (tmp_path / "sessions").mkdir()

    def make(session_id: str, *, texts: bool, timeline: bool = True) -> Path:
        audio = tmp_path / "sessions" / "audio" / session_id
        audio.mkdir(parents=True)
        (audio / "01_a.wav").write_bytes(b"x" * 100)
        if timeline:
            events = [{"kind": "utterance", "t": 1.0, "file": "01_a.wav", "duration": 1.0}]
            if texts:
                events.append({"kind": "utterance_text", "t": 1.0, "file": "01_a.wav", "talent_id": "a", "text": "t"})
            (audio / "timeline.jsonl").write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")
        old = time.time() - 86400 * 30
        for path in audio.iterdir():
            os.utime(path, (old, old))
        return audio

    make("20261001_100000", texts=True)
    make("20261002_100000", texts=False)
    make("20261003_100000", texts=True, timeline=False)
    make("20261026_100000", texts=True)

    items = {i.session_id: i for i in voice_cleanup.plan(tmp_path, older_than_days=3, now=datetime(2026, 10, 27))}
    assert items["20261001_100000"].action == "delete"
    assert items["20261002_100000"].action == "skip" and "本文" in items["20261002_100000"].reason
    assert items["20261003_100000"].action == "skip" and "記録がない" in items["20261003_100000"].reason
    assert items["20261026_100000"].action == "keep"

    kept = {i.session_id: i.action for i in voice_cleanup.plan(tmp_path, keep_latest=1, now=datetime(2026, 10, 27))}
    assert kept["20261026_100000"] == "keep" and kept["20261001_100000"] == "delete"

    forced = voice_cleanup.plan(
        tmp_path, older_than_days=3, include_unregenerable=True, now=datetime(2026, 10, 27)
    )
    assert {i.session_id: i.action for i in forced}["20261003_100000"] == "delete"

    assert voice_cleanup.apply(list(items.values())) == 100
    base = tmp_path / "sessions" / "audio"
    assert not (base / "20261001_100000" / "01_a.wav").exists()
    assert (base / "20261001_100000" / "timeline.jsonl").exists()
    assert (base / "20261002_100000" / "01_a.wav").exists()


def test_engine_led_html_shows_state_per_engine():
    from studio.web_ui import engine_led_html

    html = engine_led_html([("http://a:50021", "off"), ("http://b:50021", "idle"), ("http://c:50021", "busy")])
    assert html.count("border-radius:50%") == 3
    assert "http://b:50021: 待機" in html
    assert "#ff4136" in html
    assert engine_led_html([]) == ""


def test_web_session_voice_pushes_utterance_to_relay(studio_root: Path, monkeypatch):
    import time

    from studio import web_ui
    from studio.loader import load_session_context
    from studio.web_ui import WebSession, handle_chat_submit

    talent_id = load_session_context("solo", studio_root).org["talent_ids"][0]
    (studio_root / "organizations" / "solo" / "voice_mapping.json").write_text(
        json.dumps({talent_id: {"speaker": 1}}), encoding="utf-8"
    )
    monkeypatch.setattr(voice, "synthesize", lambda text, entry, base_url=voice.DEFAULT_BASE_URL: _wav(b"\x01\x00"))
    monkeypatch.setattr(web_ui, "engine_available", lambda url=None: True)

    session = WebSession(root=studio_root)
    list(
        handle_chat_submit(
            session, "こんにちは", org_id="solo", workflow_value="", stream=False, temperature=0.7, voice=True
        )
    )
    path = None
    for _ in range(100):
        path = session.relay.next_if_idle()
        if path:
            break
        time.sleep(0.05)
    session.close_voice()

    assert isinstance(path, voice.AudioSegment)
    assert path.path.parent.name == session.engine.state.logger.session_id


def test_web_session_reloads_configured_engines_after_settings_change(tmp_path: Path, monkeypatch):
    from studio import web_ui
    from studio.web_ui import WebSession

    config = tmp_path / "voicevox_engines.json"
    config.write_text(json.dumps({
        "engines": [
            {"name": "old", "url": "http://old:50021", "enabled": False},
            {"name": "new", "url": "http://new:50021", "enabled": True},
        ],
    }), encoding="utf-8")
    monkeypatch.setattr(web_ui, "load_voice_mapping", lambda *_args: {"talent": {"speaker": 1}})
    monkeypatch.setattr(web_ui, "engine_available", lambda _url: True)

    class Monitor:
        def start(self):
            pass

    monitor = Monitor()
    monkeypatch.setattr(web_ui, "engine_monitor", lambda _urls: monitor)

    class Reader:
        def __init__(self):
            self.updated = None

        def update_engine_urls(self, urls, *, standby, monitor):
            self.updated = (urls, standby, monitor)

    reader = Reader()
    session = WebSession(
        root=tmp_path,
        org_id="test",
        voicevox_url="http://old:50021",
        voicevox_url_from_config=True,
        voice_engine_configured=("http://old:50021",),
        voice=reader,
    )

    session.configure_voice(True)

    assert session.voicevox_url == "http://new:50021"
    assert reader.updated == (["http://new:50021"], [], monitor)
    assert session.voice_engine_configured == ("http://new:50021",)


def test_web_session_voice_without_mapping_adds_note(studio_root: Path):
    from studio.web_ui import WebSession, handle_chat_submit

    talent_path = studio_root / "talents" / "solo_bot.json"
    talent = json.loads(talent_path.read_text(encoding="utf-8"))
    talent.pop("voice", None)  # 人材に既定の声があると、組織のマッピングがなくても読み上げる
    talent_path.write_text(json.dumps(talent, ensure_ascii=False), encoding="utf-8")
    session = WebSession(root=studio_root)
    updates = list(
        handle_chat_submit(
            session, "こんにちは", org_id="solo", workflow_value="", stream=False, temperature=0.7, voice=True
        )
    )
    assert any("voice_mapping.json" in m["content"] for m in updates[-1][0])
    assert session.voice is None


def test_clean_for_speech_keeps_underscores_inside_words():
    assert clean_for_speech("raw_live_stack.py と _強調_ と __init__") == "raw_live_stack.py と 強調 と init"


def test_clean_for_speech_normalizes_odd_spaces_and_hyphens():
    assert clean_for_speech("Raspberry\u202fPi\u00a0Zero\u20092W と Wi\u2011Fi") == "Raspberry Pi Zero 2W と Wi-Fi"


def test_clean_for_speech_skips_code_blocks():
    text = "実装します。\n\n## index.html\n\n```html\n<p>こんにちは</p>\n```\n\n完成です。"
    assert clean_for_speech(text) == "実装します。\n index.html\n完成です。"
    assert clean_for_speech("説明です。\n```python\nprint('x')") == "説明です。"
    assert clean_for_speech("`inline` は残します。") == "inline は残します。"


def test_clean_for_speech_drops_backstage_notes():
    assert clean_for_speech("本文です。\n\n（進行メモ）前の発言で日曜日とありました。\n続き") == "本文です。"
    assert clean_for_speech("本文です。\n\n**ディレクター点検**\n- 未確認です") == "本文です。"
    assert clean_for_speech("進行メモという言葉を含む本文です。") == "進行メモという言葉を含む本文です。"


def test_clean_for_speech_drops_operation_and_research_memos():
    note = "本文です。\n\n（番組運用メモ・読み上げ対象外）前の発言の確認状況：未確認です。"
    assert clean_for_speech(note) == "本文です。"
    memo = "本文です。\n\n**ディレクター・リサーチメモ（放送用ではありません）**\n- 未確認"
    assert clean_for_speech(memo) == "本文です。"
    assert clean_for_speech("運用メモの見直しを話します。") == "運用メモの見直しを話します。"


def test_process_events_stops_after_new_chat(tmp_path: Path):
    from studio.web_ui import WebSession, process_events

    session = WebSession(root=tmp_path)
    closed = []

    def gen():
        try:
            yield EngineEvent("chunk", {"text": "b"})
            yield EngineEvent("chunk", {"text": "c"})
        finally:
            closed.append(True)

    run = process_events(session, gen(), first_event=EngineEvent("chunk", {"text": "a"}))
    next(run)
    session.reset_chat()
    assert list(run) == []
    assert closed
    assert session.renderer.copy_messages() == []


def test_stop_reading_update_drops_queue_and_voice(tmp_path: Path):
    from studio.voice import AudioRelay
    from studio.web_ui import WebSession, stop_reading_update

    session = WebSession(root=tmp_path)
    session.relay = AudioRelay()
    session.relay.push(tmp_path / "a.wav", 1)
    session.voice = VoiceReader(tmp_path, {"a": {"speaker": 1}}, play=False)
    session.voice_enabled = True

    audio, _playing = stop_reading_update(session)

    assert "visible" not in audio and audio["value"][1].size == 1
    assert session.voice is None and not session.voice_enabled
    assert session.relay.next_if_idle() is None


def test_chat_replay_waits_for_user_audio_then_includes_it(tmp_path: Path):
    from studio.web_ui import WebSession, _regenerate_quietly, live_timing_update

    org_dir = tmp_path / "organizations" / "org"
    org_dir.mkdir(parents=True)
    (org_dir / "voice_mapping.json").write_text(json.dumps({"a": {"speaker": 1}}), encoding="utf-8")
    log = [
        {"type": "session_meta", "organization": "org", "talents": {"a": "A"}},
        {"type": "user_input", "text": "議題はこれです"},
        {"type": "step", "talent_id": "a", "text": "了解です"},
    ]
    (tmp_path / "sessions").mkdir()
    (tmp_path / "sessions" / "old.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in log), encoding="utf-8"
    )
    audio_dir = tmp_path / "sessions" / "audio" / "old"
    audio_dir.mkdir(parents=True)
    (audio_dir / "timeline.jsonl").write_text(
        json.dumps({"kind": "utterance_text", "t": 1.0, "file": "01_a.wav", "talent_id": "a", "text": "了解です"})
        + "\n",
        encoding="utf-8",
    )
    session = WebSession(root=tmp_path)
    session.replay_session_id = "old"
    session.replay_audio_ready = False
    waiting = live_timing_update(session)
    assert waiting["visible"] is True
    assert "準備" in waiting["value"]
    assert session.published_timing == "replay-wait:old"

    (audio_dir / "u01_user.wav").write_bytes(_wav(b"\x01\x00" * 24000))
    _regenerate_quietly(tmp_path, "old", [], session)
    assert session.replay_audio_ready is True
    assert session.published_timing == ""

    shown = live_timing_update(session)
    assert shown["visible"] is True
    assert "u01_user.wav" in shown["value"]
    assert "議題はこれです" in shown["value"]


def test_chat_replay_shows_regeneration_timeline(tmp_path: Path):
    from studio.voice_timeline import RegenerationTimeline, register_regeneration_timeline, unregister_regeneration_timeline
    from studio.web_ui import WebSession, live_timing_update

    sessions = tmp_path / "sessions"
    audio = sessions / "audio" / "old"
    audio.mkdir(parents=True)
    (sessions / "old.jsonl").write_text(
        json.dumps({"type": "session_meta", "organization": "org", "talents": {"a": "話者"}}) + "\n",
        encoding="utf-8",
    )
    (audio / "timeline.jsonl").write_text('{"kind":"turn_start","t":0,"turn":1}\n', encoding="utf-8")
    progress = RegenerationTimeline()
    token = register_regeneration_timeline(progress)
    try:
        session = WebSession(root=tmp_path, replay_session_id="old", replay_audio_ready=False,
                             replay_regeneration_token=token)
        update = live_timing_update(session)
        assert update["visible"] is True
        assert f"/studio/regeneration/{token}/timeline.jsonl" in update["value"]
    finally:
        unregister_regeneration_timeline(token)


def test_call_replay_keeps_child_audio_distinct_and_skips_internal_request(tmp_path: Path):
    from studio.voice_timeline import replay_audio_file, replay_data

    sessions = tmp_path / "sessions"
    audio = sessions / "audio"
    parent = [
        {"type": "session_meta", "organization": "assistant_desk"},
        {"type": "user_input", "text": "相談"},
        {"type": "secretary_handoff", "operation": "call", "child_session_id": "c1"},
        {"type": "secretary_handoff", "operation": "call", "child_session_id": "c2"},
        {"type": "user_input", "text": "呼び出し先からの結果を、利用者の依頼に沿って整理してください。\n\n長い結果"},
    ]
    for session_id, start in (("parent", 100), ("c1", 101), ("c2", 103)):
        directory = audio / session_id
        directory.mkdir(parents=True)
        (directory / "timeline_meta.json").write_text(json.dumps({"started_at": start}), encoding="utf-8")
        if session_id == "parent":
            records = parent
            events = [{"kind": "turn_start", "t": 0, "turn": 1},
                      {"kind": "turn_start", "t": 5, "turn": 2}]
        else:
            records = [{"type": "session_meta", "organization": "solo", "talents": {"a": "話者"}}]
            events = [
                {"kind": "utterance_text", "t": 0, "file": "01_a.wav", "talent_id": "a", "text": session_id},
                {"kind": "utterance", "t": 0, "file": "01_a.wav", "duration": 1},
                {"kind": "play_start", "t": 0, "file": "01_a.wav", "duration": 1},
                {"kind": "play_stop", "t": 1, "file": "01_a.wav"},
                {"kind": "end", "t": 1},
            ]
            (directory / "01_a.wav").write_bytes(_wav(b"\x01\x00" * 24000))
        (sessions / f"{session_id}.jsonl").write_text(
            "\n".join(json.dumps(record, ensure_ascii=False) for record in records) + "\n", encoding="utf-8"
        )
        (directory / "timeline.jsonl").write_text(
            "\n".join(json.dumps(event, ensure_ascii=False) for event in events) + "\n", encoding="utf-8"
        )
    data = replay_data(tmp_path, "parent")
    scripts = [event for event in data["events"] if event["kind"] == "utterance_text"]
    assert {event["file"] for event in scripts if event.get("call_session_id")} == {
        "c1::01_a.wav", "c2::01_a.wav",
    }
    assert not any("長い結果" in event["text"] for event in scripts)
    assert [play["file"] for play in data["playback"]["plays"]] == ["c1::01_a.wav", "c2::01_a.wav"]
    assert replay_audio_file(audio / "parent", "c1::01_a.wav") != replay_audio_file(audio / "parent", "c2::01_a.wav")


def test_reading_ui_is_hidden_while_timing_replay_is_shown(tmp_path: Path):
    import gradio as gr

    from studio.web_ui import WebSession, reading_ui_toggle_update, voice_tick_update

    audio_dir = tmp_path / "sessions" / "audio" / "old"
    audio_dir.mkdir(parents=True)
    (audio_dir / "timeline.jsonl").write_text(
        json.dumps({"kind": "utterance", "t": 1.0, "file": "01_a.wav", "duration": 2.0}) + "\n", encoding="utf-8"
    )
    session = WebSession(root=tmp_path)
    states = lambda: [("http://x", "idle")]  # noqa: E731

    assert [u["visible"] for u in reading_ui_toggle_update(session, True)] == [True] * 3

    session.replay_session_id = "old"
    _timing, led, player, stop, _playing = voice_tick_update(session, True, True, states)
    assert led["visible"] is player["visible"] is stop["visible"] is False

    # 表示が変わらなければ、部品は更新しない
    _timing, led, player, stop, _playing = voice_tick_update(session, True, True, states)
    assert led == player == stop == gr.skip()

    # 新規チャット後も、次の周期でプレーヤーの表示を合わせ直す（隠れたままにしない）
    session.reset_chat()
    _timing, led, player, stop, _playing = voice_tick_update(session, True, True, states)
    assert led["visible"] is player["visible"] is stop["visible"] is True


def test_voice_tick_sends_led_only_when_changed(tmp_path: Path):
    import gradio as gr

    from studio.web_ui import WebSession, voice_tick_update

    session = WebSession(root=tmp_path)
    states = [("http://x", "idle")]
    voice_tick_update(session, True, True, lambda: states)
    _t, led, _p, _s, _pl = voice_tick_update(session, True, True, lambda: states)
    assert led == gr.skip()
    states = [("http://x", "busy")]
    _t, led, _p, _s, _pl = voice_tick_update(session, True, True, lambda: states)
    assert "合成中" in led


def test_reading_toggle_clears_player_so_autoplay_cannot_replay(tmp_path: Path):
    from studio.web_ui import WebSession, reading_ui_toggle_update

    session = WebSession(root=tmp_path)
    hidden = reading_ui_toggle_update(session, False)
    assert hidden[1]["visible"] is False
    assert hidden[1]["value"][1].size == 1
    shown = reading_ui_toggle_update(session, True)
    assert shown[1]["visible"] is True
    assert shown[1]["value"][1].size == 1


def test_cli_voicevox_url_alone_enables_reading():
    import argparse

    from MultiRoleStudio import voice_requested

    assert voice_requested(argparse.Namespace(voice=False, voicevox_url="http://pc:50021"))
    assert voice_requested(argparse.Namespace(voice=True, voicevox_url=None))
    assert not voice_requested(argparse.Namespace(voice=False, voicevox_url=None))


def test_playback_survives_a_failed_clip(tmp_path: Path, monkeypatch):
    calls: list[bytes] = []

    class FakeWinsound:
        SND_MEMORY = 4

        @staticmethod
        def PlaySound(wav, flags):
            calls.append(wav)
            if wav == b"bad":
                raise RuntimeError("Failed to play sound")

    monkeypatch.setattr(voice, "winsound", FakeWinsound)
    monkeypatch.setattr(voice.time, "sleep", lambda _s: None)
    reader = VoiceReader(tmp_path, {"a": {"speaker": 1}}, play=True)
    assert reader._play

    reader._play_one(b"bad")
    reader._play_one(b"good")

    assert calls == [b"bad", b"bad", b"good"]
    reader.close(wait=False)
