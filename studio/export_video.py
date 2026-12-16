"""Export a saved session's replay as an MP4."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

from studio.video_export import export_session_video, parse_video_size

_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="保存済みセッションを MP4 に書き出す")
    parser.add_argument("--session", required=True, help="sessions/<ID>.jsonl のセッション ID")
    parser.add_argument("--root", default=".", help="プロジェクトルート")
    parser.add_argument("--out", default=None, help="出力先ディレクトリ（既定: <root>/exports）")
    parser.add_argument("--size", type=parse_video_size, default=(1920, 1300), help="動画サイズ（既定: 1920x1300）")
    parser.add_argument(
        "--mode",
        choices=("continuous", "realtime"),
        default="continuous",
        help="連続再生（無音待ちを飛ばす）または実時間再生",
    )
    parser.add_argument("--loudness", type=float, default=-16.0, help="音声の目標ラウドネス LUFS（0 で調整なし）")
    parser.add_argument(
        "--regenerate-missing",
        action="store_true",
        help="不足音声を VOICEVOX で再生成する（明示指定時のみ）",
    )
    parser.add_argument("--voicevox-url", default=None, help="再生成に使う VOICEVOX URL またはエンジン名")
    args = parser.parse_args(argv)
    if not _SESSION_ID_RE.fullmatch(args.session):
        parser.error("不正なセッション ID です")

    root = Path(args.root).resolve()
    out_dir = Path(args.out).resolve() if args.out else root / "exports"
    try:
        output = export_session_video(
            root,
            args.session,
            out_dir,
            mode=args.mode,
            size=args.size,
            loudness=args.loudness,
            regenerate_missing=args.regenerate_missing,
            voicevox_url=args.voicevox_url,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"動画を書き出せませんでした: {exc}", file=sys.stderr)
        return 1
    print(f"作成しました: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
