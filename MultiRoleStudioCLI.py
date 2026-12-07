#!/usr/bin/env python3
"""MultiRoleStudio interactive terminal interface."""

from __future__ import annotations

import argparse
import locale
import sys
from pathlib import Path

VERSION = "0.3.0"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="MultiRoleStudioCLI: 可変レイアウトのターミナル版")
    parser.add_argument("--root", type=Path, default=Path("."), help="プロジェクトルート")
    parser.add_argument("--org", default="solo", help="組織 ID")
    parser.add_argument("--workflow", help="ワークフロー ID（省略時は直接送信）")
    parser.add_argument("--mapping", help="モデル割当の名前")
    parser.add_argument("--stream", choices=("on", "off"), help="ストリーミング表示")
    parser.add_argument("--voice", action="store_true", help="VOICEVOX で読み上げる")
    parser.add_argument("--voicevox-url", help="VOICEVOX 接続先（指定時は読み上げ有効）")
    web_search = parser.add_mutually_exclusive_group()
    web_search.add_argument(
        "--web-search",
        dest="web_search",
        action="store_const",
        const=True,
        default=None,
        help="ワークフロー既定を上書きしてウェブ検索を有効にする",
    )
    web_search.add_argument(
        "--no-web-search",
        dest="web_search",
        action="store_const",
        const=False,
        help="ワークフロー既定を上書きしてウェブ検索を無効にする",
    )
    parser.add_argument("--no-user-context", action="store_true", help="ユーザーコンテキストを注入しない")
    parser.add_argument("--no-user-context-rag", action="store_true", help="RAG を注入しない")
    parser.add_argument("--reserve-lines", type=int, default=1, help="入力メソッド用に空ける最下部の行数（既定: 1）")
    parser.add_argument("--version", action="version", version=f"MultiRoleStudioCLI {VERSION}")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.reserve_lines < 0:
        parser.error("--reserve-lines は 0 以上にしてください")
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        parser.error("対話端末が必要です。パイプ・バッチ実行には MultiRoleStudio.py を使ってください")
    locale.setlocale(locale.LC_ALL, "")
    try:
        import curses
    except ImportError:
        print("この Python には curses がありません。curses 対応の Python を使ってください", file=sys.stderr)
        return 1

    from studio.loader import load_session_context
    from studio.terminal_ui import TerminalSessionError, run_terminal
    from studio.validation import StudioValidationError

    args.stream = None if args.stream is None else args.stream == "on"
    try:
        ctx = load_session_context(args.org, args.root, workflow_id=args.workflow, mapping_profile=args.mapping)
    except StudioValidationError as exc:
        print(exc.format_all(), file=sys.stderr)
        return 1
    try:
        return curses.wrapper(run_terminal, ctx, args)
    except curses.error as exc:
        print(f"端末の初期化・描画に失敗しました。TERM と terminfo を確認してください: {exc}", file=sys.stderr)
        return 1
    except TerminalSessionError as exc:
        print(f"ターミナル版の実行に失敗しました: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
