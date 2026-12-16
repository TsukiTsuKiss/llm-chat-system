import json
import shutil
import subprocess
import time
import wave
from pathlib import Path

import numpy as np
import pytest

from studio.video_export import (
    AudioClip,
    PageRecorder,
    SessionTimeline,
    finalize_recording,
    mix_audio_clips,
    parse_video_size,
    session_audio_clips,
    export_session_video,
)


def _write_wav(path: Path, samples: list[int], rate: int = 100) -> None:
    with wave.open(str(path), "wb") as writer:
        writer.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        writer.writeframes(np.asarray(samples, dtype=np.int16).tobytes())


@pytest.mark.parametrize(
    ("text", "expected"),
    [("1920x1300", (1920, 1300)), ("640X480", (640, 480))],
)
def test_parse_video_size(text, expected):
    assert parse_video_size(text) == expected


@pytest.mark.parametrize("text", ["0x480", "641x480", "wide", "640x"])
def test_parse_video_size_rejects_invalid_sizes(text):
    with pytest.raises(ValueError):
        parse_video_size(text)


def test_mix_audio_clips_respects_offset_duration_and_start(tmp_path):
    audio = tmp_path / "voice.wav"
    _write_wav(audio, [1000, 2000, 3000, 4000])
    output = tmp_path / "mixed.wav"

    assert mix_audio_clips([AudioClip(0.01, audio, offset=0.01, duration=0.02)], output)

    with wave.open(str(output), "rb") as reader:
        samples = np.frombuffer(reader.readframes(reader.getnframes()), dtype=np.int16)
    assert samples[0] == 0
    assert samples[1] == pytest.approx(2000, abs=1)
    assert samples[2] == pytest.approx(3000, abs=1)
    assert samples[3] == 0


def test_session_audio_clips_shifts_continuous_timeline(tmp_path, monkeypatch):
    from studio import voice_timeline

    audio = tmp_path / "voice.wav"
    audio.touch()
    playback = {
        "silence_skips": [[1.0, 3.0]],
        "plays": [{"start": 4.0, "end": 5.0, "file": "voice.wav", "offset": 0.0}],
    }
    monkeypatch.setattr(voice_timeline, "replay_data", lambda *_args, **_kwargs: {
        "events": [],
        "playback": playback,
    })
    monkeypatch.setattr(voice_timeline, "replay_audio_dir", lambda *_args: tmp_path)
    monkeypatch.setattr(voice_timeline, "replay_audio_file", lambda _directory, _filename: audio)
    session = SessionTimeline("session", offset=10.0)

    continuous = session_audio_clips(tmp_path, [session], mode="continuous")
    realtime = session_audio_clips(tmp_path, [session], mode="realtime")

    assert continuous[0].start == 12.0
    assert realtime[0].start == 14.0


def test_live_audio_clips_exclude_missing_user_input_audio(tmp_path, monkeypatch):
    from studio import voice_timeline

    assistant_audio = tmp_path / "01_speaker.wav"
    assistant_audio.touch()
    playback = {
        "silence_skips": [],
        "plays": [
            {"start": 0.0, "end": 1.0, "file": "u01_user.wav", "offset": 0.0},
            {"start": 1.0, "end": 2.0, "file": "01_speaker.wav", "offset": 0.0},
        ],
    }
    monkeypatch.setattr(voice_timeline, "replay_data", lambda *_args, **_kwargs: {
        "events": [
            {"kind": "utterance_text", "talent_id": "user", "file": "u01_user.wav", "unresolved": True},
            {"kind": "utterance_text", "talent_id": "speaker", "file": "01_speaker.wav"},
        ],
        "playback": playback,
    })
    monkeypatch.setattr(voice_timeline, "replay_audio_dir", lambda *_args: tmp_path)
    monkeypatch.setattr(
        voice_timeline,
        "replay_audio_file",
        lambda _directory, filename: tmp_path / filename,
    )

    clips = session_audio_clips(tmp_path, [SessionTimeline("session")], mode="realtime", include_user=False)

    assert [clip.path for clip in clips] == [assistant_audio]


def test_timeline_recorder_persists_wallclock_start(tmp_path):
    from studio.voice_timeline import TimelineRecorder

    before = time.time()
    recorder = TimelineRecorder()
    recorder.begin(tmp_path, "session")
    recorder.add("step_start")
    after = time.time()

    metadata = json.loads((tmp_path / "timeline_meta.json").read_text(encoding="utf-8"))
    assert metadata["session_id"] == "session"
    assert before <= metadata["started_at"] <= after


def test_live_session_offsets_use_timeline_metadata(tmp_path):
    from studio.record_live import _new_sessions

    audio = tmp_path / "sessions" / "audio" / "not-a-timestamp"
    audio.mkdir(parents=True)
    (audio / "timeline.jsonl").write_text("", encoding="utf-8")
    (audio / "timeline_meta.json").write_text(
        json.dumps({"session_id": audio.name, "started_at": 103.5}),
        encoding="utf-8",
    )

    sessions = _new_sessions(tmp_path, started_at=100.0)

    assert sessions == [SessionTimeline(audio.name, offset=3.5)]


def test_live_recording_preserves_webm_when_audio_is_missing(tmp_path, monkeypatch, capsys):
    from studio import record_live

    live_audio_requests = []

    class FakeRecorder:
        def __init__(self, _url, video_dir, _size, *, headless):
            assert headless is False
            self.started_at_wall = 100.0
            self.video_dir = video_dir
            self.video_path = None

        def __enter__(self):
            self.video_dir.mkdir(parents=True)
            self.video_path = self.video_dir / "capture.webm"
            self.video_path.write_bytes(b"recorded video")
            return self

        def __exit__(self, *_args):
            return False

    def fail_audio_mix(_root, _sessions, *, mode, include_user):
        live_audio_requests.append((mode, include_user))
        raise FileNotFoundError("missing audio")

    monkeypatch.setattr(record_live, "PageRecorder", FakeRecorder)
    monkeypatch.setattr(record_live, "_new_sessions", lambda *_args: [SessionTimeline("session")])
    monkeypatch.setattr(record_live, "session_audio_clips", fail_audio_mix)
    monkeypatch.setattr("builtins.input", lambda: "")
    output_dir = tmp_path / "exports"

    result = record_live.main(["--root", str(tmp_path), "--out", str(output_dir), "--size", "640x480"])

    assert result == 1
    assert live_audio_requests == [("realtime", False)]
    saved_webm = next(output_dir.glob("live_*.webm"))
    assert saved_webm.read_bytes() == b"recorded video"
    assert "未加工の映像を保存しました" in capsys.readouterr().err


def test_page_recording_can_be_muxed_into_mp4(tmp_path):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file() or not shutil.which("ffmpeg"):
            pytest.skip("Playwright Chromium と ffmpeg が必要です")

    raw_dir = tmp_path / "raw"
    with PageRecorder(
        "data:text/html,<html><body style='background: coral'>recording smoke test</body></html>",
        raw_dir,
        (640, 480),
        headless=True,
    ) as recorder:
        recorder.page.wait_for_timeout(1200)

    assert recorder.video_path is not None
    output = tmp_path / "recording.mp4"
    finalize_recording(recorder.video_path, [], output, loudness=0)

    assert output.is_file()
    assert output.stat().st_size > 0
    probe = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(output), "-f", "null", "-"],
        capture_output=True,
        text=True,
    )
    assert probe.returncode == 0, probe.stderr


def test_saved_session_replay_exports_video_and_audio(tmp_path):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file() or not shutil.which("ffmpeg"):
            pytest.skip("Playwright Chromium と ffmpeg が必要です")

    root = tmp_path / "project"
    session_id = "20261212_120000"
    audio_dir = root / "sessions" / "audio" / session_id
    audio_dir.mkdir(parents=True)
    _write_wav(audio_dir / "01_speaker.wav", [1000] * 22_050, rate=22_050)
    events = [
        {"kind": "utterance", "t": 0.0, "file": "01_speaker.wav", "duration": 1.0},
        {"kind": "utterance_text", "t": 0.0, "file": "01_speaker.wav", "talent_id": "speaker", "text": "Test"},
        {"kind": "play_start", "t": 0.0, "file": "01_speaker.wav", "offset": 0.0, "duration": 1.0},
        {"kind": "play_stop", "t": 1.0, "file": "01_speaker.wav"},
        {"kind": "end", "t": 1.0},
    ]
    (audio_dir / "timeline.jsonl").write_text(
        "\n".join(json.dumps(event) for event in events) + "\n",
        encoding="utf-8",
    )

    output = export_session_video(root, session_id, root / "exports", size=(640, 480), loudness=0)

    assert output.is_file()
    probe = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(output), "-f", "null", "-"],
        capture_output=True,
        text=True,
    )
    assert probe.returncode == 0, probe.stderr
    assert output.stat().st_size > 0
