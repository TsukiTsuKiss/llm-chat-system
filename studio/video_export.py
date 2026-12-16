"""Playwright video capture and session audio-track assembly."""

from __future__ import annotations

import math
import re
import shutil
import subprocess
import threading
import time
import wave
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Sequence
from urllib.parse import unquote, urlsplit

import numpy as np

_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


@dataclass(frozen=True)
class AudioClip:
    start: float
    path: Path
    offset: float = 0.0
    duration: float | None = None


@dataclass(frozen=True)
class SessionTimeline:
    session_id: str
    offset: float = 0.0


def mix_audio_clips(clips: Sequence[AudioClip], out_wav: Path) -> bool:
    """Place mono/stereo 16-bit wav clips on a shared timeline."""
    loaded: list[tuple[float, np.ndarray]] = []
    sample_rate: int | None = None

    for clip in clips:
        if not clip.path.is_file():
            continue
        with wave.open(str(clip.path), "rb") as reader:
            rate = reader.getframerate()
            channels = reader.getnchannels()
            if reader.getsampwidth() != 2:
                raise ValueError(f"16-bit WAV が必要です: {clip.path}")
            samples = np.frombuffer(reader.readframes(reader.getnframes()), dtype=np.int16).astype(np.float32)
        if channels > 1:
            samples = samples.reshape(-1, channels).mean(axis=1)
        begin = max(0, round(clip.offset * rate))
        end = begin + round(clip.duration * rate) if clip.duration is not None else len(samples)
        samples = samples[begin:end]
        if not len(samples):
            continue
        if sample_rate is None:
            sample_rate = rate
        elif rate != sample_rate:
            positions = np.linspace(0, len(samples) - 1, int(len(samples) * sample_rate / rate))
            samples = np.interp(positions, np.arange(len(samples)), samples).astype(np.float32)
        start = clip.start
        if start < 0:
            skipped = min(len(samples), round(-start * sample_rate))
            samples = samples[skipped:]
            start = 0
        if len(samples):
            loaded.append((start, samples / 32768))

    if not loaded or sample_rate is None:
        return False

    total = max(round(start * sample_rate) + len(samples) for start, samples in loaded) + sample_rate
    mix = np.zeros(total, dtype=np.float32)
    for start, samples in loaded:
        begin = round(start * sample_rate)
        mix[begin : begin + len(samples)] += samples
    pcm = (np.clip(mix, -1.0, 1.0) * 32767).astype(np.int16)
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(out_wav), "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(sample_rate)
        writer.writeframes(pcm.tobytes())
    return True


def compose_mp4(video: Path, voice: Path | None, out: Path, loudness: float = 0.0) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg が見つかりません（PATH に通してください）")
    command = [ffmpeg, "-y", "-i", str(video)]
    if voice is not None:
        command += ["-i", str(voice)]
    command += ["-c:v", "libx264", "-crf", "23", "-preset", "medium", "-pix_fmt", "yuv420p"]
    if voice is not None:
        if loudness:
            if not math.isfinite(loudness):
                raise ValueError("ラウドネスは有限値で指定してください")
            command += ["-af", f"loudnorm=I={loudness}:TP=-1.5:LRA=11"]
        command += ["-c:a", "aac", "-b:a", "192k"]
    command.append(str(out))
    result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if result.returncode:
        raise RuntimeError(f"ffmpeg が失敗しました:\n{result.stderr[-800:]}")


def session_audio_clips(
    root: Path,
    sessions: Sequence[SessionTimeline],
    *,
    mode: str,
    include_user: bool = True,
) -> list[AudioClip]:
    if mode not in {"realtime", "continuous"}:
        raise ValueError(f"不明な再生方式です: {mode}")

    from studio.voice_timeline import replay_audio_dir, replay_audio_file, replay_data

    clips: list[AudioClip] = []
    for session in sessions:
        data = replay_data(root, session.session_id, allow_unrecorded=True)
        user_files = {
            event["file"] for event in data["events"]
            if event.get("kind") == "utterance_text"
            and event.get("talent_id") == "user"
            and isinstance(event.get("file"), str)
        }
        unresolved = [
            event for event in data["events"]
            if event.get("kind") == "utterance_text" and event.get("unresolved")
            and event.get("talent_id") == "user"
        ] if include_user else []
        if unresolved:
            raise ValueError(
                f"セッション {session.session_id} の質問と回答の対応を復元できず、"
                "質問音声を正しい位置に挿入できません"
            )
        audio_dir = replay_audio_dir(root, session.session_id, data)
        skips = data["playback"].get("silence_skips", []) if mode == "continuous" else []
        for play in data["playback"]["plays"]:
            filename = play["file"]
            if not include_user and filename in user_files:
                continue
            path = replay_audio_file(audio_dir, filename)
            if not path.is_file():
                raise FileNotFoundError(
                    f"音声ファイルがありません: {path}。不足音声を作るには --regenerate-missing を指定してください"
                )
            start = float(play["start"])
            if skips:
                start -= sum(float(end) - float(begin) for begin, end in skips if float(end) <= start)
            clips.append(AudioClip(
                start=session.offset + start,
                path=path,
                offset=float(play.get("offset", 0.0)),
                duration=max(0.0, float(play["end"]) - float(play["start"])),
            ))
    return clips


class PageRecorder:
    """Capture a browser page with Playwright without desktop/screen capture."""

    def __init__(
        self,
        url: str,
        video_dir: Path,
        size: tuple[int, int],
        *,
        headless: bool,
    ) -> None:
        self.url = url
        self.video_dir = video_dir
        self.size = size
        self.headless = headless
        self.page: Any = None
        self.video_path: Path | None = None
        self.started_at_wall = 0.0
        self._playwright: Any = None
        self._browser: Any = None
        self._context: Any = None

    def __enter__(self) -> PageRecorder:
        from playwright.sync_api import sync_playwright

        self.video_dir.mkdir(parents=True, exist_ok=True)
        self._playwright = sync_playwright().start()
        try:
            width, height = self.size
            self._browser = self._playwright.chromium.launch(
                headless=self.headless,
                args=["--autoplay-policy=no-user-gesture-required", f"--window-size={width},{height}"],
            )
            self.started_at_wall = time.time()
            self._context = self._browser.new_context(
                viewport={"width": width, "height": height},
                record_video_dir=str(self.video_dir),
                record_video_size={"width": width, "height": height},
            )
            self.page = self._context.new_page()
            self.page.goto(self.url, wait_until="domcontentloaded")
            return self
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        try:
            if self._context is not None:
                self._context.close()
                if self.page is not None and self.page.video is not None:
                    self.video_path = Path(self.page.video.path())
        finally:
            try:
                if self._browser is not None:
                    self._browser.close()
            finally:
                if self._playwright is not None:
                    self._playwright.stop()

    def __exit__(self, _exc_type, _exc, _traceback) -> bool:
        self.close()
        return False


class _ReplayHandler(BaseHTTPRequestHandler):
    server_version = "MultiRoleStudioVideo/1"

    def do_GET(self) -> None:
        request_path = urlsplit(self.path).path
        if request_path == "/":
            body = self.server.page_html.encode("utf-8")  # type: ignore[attr-defined]
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if request_path.startswith("/audio/"):
            from studio.voice_timeline import replay_audio_file

            try:
                path = replay_audio_file(self.server.audio_dir, unquote(request_path.removeprefix("/audio/")))  # type: ignore[attr-defined]
                body = path.read_bytes()
            except (OSError, ValueError):
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_error(404)

    def log_message(self, _format: str, *args: Any) -> None:
        return


class ReplayServer:
    def __init__(self, data: dict[str, Any], audio_dir: Path) -> None:
        from studio.voice_timeline import _render_page

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _ReplayHandler)
        self.server.daemon_threads = True
        host, port = self.server.server_address
        data = {**data, "base": f"http://{host}:{port}/audio/"}
        self.server.page_html = _render_page(data)  # type: ignore[attr-defined]
        self.server.audio_dir = audio_dir  # type: ignore[attr-defined]
        self.url = f"http://{host}:{port}/"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> ReplayServer:
        self.thread.start()
        return self

    def __exit__(self, _exc_type, _exc, _traceback) -> bool:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        return False


def _playback_timeout_ms(data: dict[str, Any], mode: str) -> int:
    horizon = max(
        (max(float(event.get("t", 0.0)), float(event.get("end", 0.0))) for event in data["events"]),
        default=0.0,
    )
    duration = horizon + 3.0
    if mode == "continuous":
        duration -= sum(float(end) - float(start) for start, end in data["playback"].get("silence_skips", []))
    return max(30_000, round(max(0.0, duration) * 2_000))


def prepare_session_audio(
    root: Path,
    sessions: Sequence[SessionTimeline],
    *,
    regenerate_missing: bool,
    voicevox_url: str | None,
) -> None:
    from studio.voice import DEFAULT_BASE_URL, parse_voicevox_urls
    from studio.voice_engines import expand_engine_spec
    from studio.voice_regen import missing_audio_files, regenerate_audio

    for session in sessions:
        missing = missing_audio_files(root, session.session_id, allow_unrecorded=True)
        if not missing:
            continue
        if not regenerate_missing:
            raise FileNotFoundError(
                f"セッション {session.session_id} の不足音声 {len(missing)} 件。"
                "VOICEVOX で補うには --regenerate-missing を指定してください"
            )
        print(f"セッション {session.session_id}: 不足音声 {len(missing)} 件を VOICEVOX で補完します。", flush=True)
        url_spec = expand_engine_spec(voicevox_url, root, DEFAULT_BASE_URL)
        result = regenerate_audio(
            root,
            session.session_id,
            urls=parse_voicevox_urls(url_spec),
            allow_unrecorded=True,
        )
        if result.failed or missing_audio_files(root, session.session_id, allow_unrecorded=True):
            raise RuntimeError(f"セッション {session.session_id} の音声を補えませんでした: {result.message}")


def export_session_video(
    root: Path,
    session_id: str,
    out_dir: Path,
    *,
    mode: str = "continuous",
    size: tuple[int, int] = (1920, 1300),
    loudness: float = -16.0,
    regenerate_missing: bool = False,
    voicevox_url: str | None = None,
) -> Path:
    from studio.voice_timeline import replay_audio_dir, replay_data

    if not _SESSION_ID_RE.fullmatch(session_id):
        raise ValueError(f"不正なセッション ID です: {session_id!r}")
    if mode not in {"continuous", "realtime"}:
        raise ValueError(f"不明な再生方式です: {mode}")
    session = SessionTimeline(session_id)
    prepare_session_audio(root, [session], regenerate_missing=regenerate_missing, voicevox_url=voicevox_url)
    data = replay_data(root, session_id, allow_unrecorded=True)
    audio_dir = replay_audio_dir(root, session_id, data)
    clips = session_audio_clips(root, [session], mode=mode)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    output = out_dir / f"session_{session_id}_{stamp}.mp4"
    if output.exists():
        raise FileExistsError(output)

    with TemporaryDirectory(prefix="studio_video_") as temporary:
        video_dir = Path(temporary) / "video"
        video_dir.mkdir()
        with ReplayServer(data, audio_dir) as server:
            with PageRecorder(server.url, video_dir, size, headless=True) as recording:
                page = recording.page
                page.wait_for_selector("#play")
                page.locator("#mode").select_option(mode)
                page.locator("#scale").select_option("fit")
                page.wait_for_function("() => document.querySelector('#chart').height > 0")
                page.evaluate(
                    "() => { const h = document.documentElement.scrollHeight; "
                    "if (h > innerHeight) document.body.style.zoom = String(innerHeight / h); }"
                )
                page.locator("#play").click()
                page.wait_for_function("() => typeof playing !== 'undefined' && playing", timeout=10_000)
                page.wait_for_function(
                    "() => typeof playing !== 'undefined' && !playing",
                    timeout=_playback_timeout_ms(data, mode),
                )
        raw_video = recording.video_path
        if raw_video is None:
            raise RuntimeError("Playwright が録画ファイルを作成しませんでした")
        return finalize_recording(raw_video, clips, output, loudness=loudness)


def parse_video_size(value: str) -> tuple[int, int]:
    try:
        width_text, height_text = value.lower().split("x", maxsplit=1)
        width, height = int(width_text), int(height_text)
    except (ValueError, AttributeError) as exc:
        raise ValueError("サイズは幅x高さで指定してください（例: 1920x1300）") from exc
    if width < 2 or height < 2 or width % 2 or height % 2:
        raise ValueError("幅と高さは2以上の偶数で指定してください")
    return width, height


def finalize_recording(
    raw_video: Path,
    clips: Sequence[AudioClip],
    output: Path,
    *,
    loudness: float,
) -> Path:
    if output.exists():
        raise FileExistsError(output)
    with TemporaryDirectory(prefix="studio_video_") as temporary:
        audio_path = Path(temporary) / "session.wav"
        try:
            has_audio = mix_audio_clips(clips, audio_path)
            compose_mp4(raw_video, audio_path if has_audio else None, output, loudness)
        except Exception as exc:
            kept_video = preserve_raw_video(raw_video, output)
            raise RuntimeError(f"{exc}\n未加工の映像を保存しました: {kept_video}") from exc
    return output


def preserve_raw_video(raw_video: Path, output: Path) -> Path:
    kept_video = output.with_suffix(".webm")
    suffix = 2
    while kept_video.exists():
        kept_video = output.with_name(f"{output.stem}_{suffix}.webm")
        suffix += 1
    shutil.copy2(raw_video, kept_video)
    return kept_video
