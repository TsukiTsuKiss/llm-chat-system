"""Record the live MultiRoleStudio Web UI to an MP4."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from studio.video_export import (
    PageRecorder,
    SessionTimeline,
    finalize_recording,
    parse_video_size,
    preserve_raw_video,
    session_audio_clips,
)

_SESSION_TIMESTAMP_RE = re.compile(r"^(\d{8}_\d{6})(?:_\d+)?$")


def _session_start_epoch(session_id: str) -> float | None:
    match = _SESSION_TIMESTAMP_RE.fullmatch(session_id)
    if not match:
        return None
    return datetime.strptime(match.group(1), "%Y%m%d_%H%M%S").timestamp()


def _new_sessions(root: Path, started_at: float) -> list[SessionTimeline]:
    audio_root = root / "sessions" / "audio"
    if not audio_root.is_dir():
        return []
    sessions: list[SessionTimeline] = []
    for session_dir in sorted(audio_root.iterdir()):
        timeline = session_dir / "timeline.jsonl"
        if not session_dir.is_dir() or not timeline.is_file():
            continue
        metadata_path = session_dir / "timeline_meta.json"
        if metadata_path.is_file():
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            if metadata.get("session_id") != session_dir.name:
                raise ValueError(f"タイムラインのセッション ID が一致しません: {metadata_path}")
            session_start = metadata.get("started_at")
            if not isinstance(session_start, (int, float)) or not math.isfinite(session_start):
                raise ValueError(f"タイムラインの開始時刻が不正です: {metadata_path}")
        else:
            session_start = _session_start_epoch(session_dir.name)
        if session_start is not None and session_start >= started_at - 3:
            sessions.append(SessionTimeline(session_dir.name, session_start - started_at))
    return sessions


def main(argv: list[str] | None = None) -> int:
    default_port = int(os.environ.get("MULTIROLESTUDIOWEB_PORT", "7862"))
    parser = argparse.ArgumentParser(description="MultiRoleStudio Web のライブ画面を MP4 録画する")
    parser.add_argument("--root", default=".", help="プロジェクトルート")
    parser.add_argument("--url", default=f"http://127.0.0.1:{default_port}/", help="起動済み Studio Web の URL")
    parser.add_argument("--out", default=None, help="出力先ディレクトリ（既定: <root>/exports）")
    parser.add_argument("--size", type=parse_video_size, default=(1920, 1300), help="動画サイズ（既定: 1920x1300）")
    parser.add_argument("--loudness", type=float, default=-16.0, help="音声の目標ラウドネス LUFS（0 で調整なし）")
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    out_dir = Path(args.out).resolve() if args.out else root / "exports"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    output = out_dir / f"live_{stamp}.mp4"
    if output.exists():
        print(f"出力ファイルが既にあります: {output}", file=sys.stderr)
        return 1

    try:
        with TemporaryDirectory(prefix="studio_live_video_") as temporary:
            with PageRecorder(args.url, Path(temporary) / "video", args.size, headless=False) as recording:
                print("録画中です。管理ブラウザーで操作し、終了時にこの端末で Enter を押してください。", flush=True)
                input()
            if recording.video_path is None:
                raise RuntimeError("Playwright が録画ファイルを作成しませんでした")
            sessions = _new_sessions(root, recording.started_at_wall)
            if not sessions:
                print("録画中に音声タイムラインを持つセッションがありません。MP4 は無音で作成します。")
            try:
                clips = session_audio_clips(root, sessions, mode="realtime", include_user=False)
            except (OSError, RuntimeError, ValueError) as exc:
                kept_video = preserve_raw_video(recording.video_path, output)
                raise RuntimeError(f"{exc}\n未加工の映像を保存しました: {kept_video}") from exc
            finalize_recording(recording.video_path, clips, output, loudness=args.loudness)
    except (EOFError, KeyboardInterrupt):
        print("録画を中止しました。", file=sys.stderr)
        return 130
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"ライブ録画に失敗しました: {exc}", file=sys.stderr)
        return 1
    print(f"作成しました: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
