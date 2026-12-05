"""Keyboard-operated review of the shared voice-check candidates."""

from __future__ import annotations

import curses
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from studio.voice import DEFAULT_BASE_URL, parse_voicevox_urls
from studio.voice_check import (
    adopt_pending,
    is_katakana_reading,
    list_pending,
    reject_pending,
    session_org,
    suggest_for_session,
)
from studio.voice_engines import EngineConfigError, expand_engine_spec


def _edit_reading(screen: curses.window, reserved: int, surface: str, reading: str) -> tuple[str | None, bool]:
    from studio.terminal_replay import _draw_lines, _key
    from studio.terminal_ui import wrap_cells

    text, cursor, notice = reading, len(reading), ""
    while True:
        width = max(1, screen.getmaxyx()[1] - 1)
        lines = [
            f"[読みを修正] {surface}",
            "左右: カーソル  Enter: 確定  Esc: 取消  Ctrl-Q: 終了",
            *wrap_cells(text[:cursor] + "│" + text[cursor:], width),
            notice,
        ]
        _draw_lines(screen, lines, reserved)
        key = _key(screen)
        if key in ("\x11", "\x03"):
            return None, True
        if key == "\x1b":
            return None, False
        if key in ("\n", "\r", curses.KEY_ENTER):
            value = text.strip()
            if not is_katakana_reading(value):
                notice = "読みはカタカナで入力してください（長音「ー」可）"
            else:
                return value, False
        elif key == curses.KEY_LEFT:
            cursor = max(0, cursor - 1)
        elif key == curses.KEY_RIGHT:
            cursor = min(len(text), cursor + 1)
        elif key == "\x01":
            cursor = 0
        elif key == "\x05":
            cursor = len(text)
        elif key in (curses.KEY_BACKSPACE, "\b", "\x7f"):
            if cursor:
                text = text[:cursor - 1] + text[cursor:]
                cursor -= 1
        elif key == curses.KEY_DC:
            text = text[:cursor] + text[cursor + 1:]
        elif key == "\x15":
            text, cursor = text[cursor:], 0
        elif isinstance(key, str) and key.isprintable():
            if len(text) + len(key) > 8000:
                notice = "入力上限は 8000 文字です"
            else:
                text = text[:cursor] + key + text[cursor:]
                cursor += len(key)


def _run_check(
    screen: curses.window, root: Path, session_id: str, reserved: int, voicevox_url: str | None,
) -> tuple[str, bool, bool]:
    from studio.terminal_replay import _draw_lines, _key

    try:
        urls = parse_voicevox_urls(expand_engine_spec(voicevox_url, root, DEFAULT_BASE_URL))
    except EngineConfigError as exc:
        return f"音声の生成設定が不正です: {exc}", False, False
    leave = quit_requested = False
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(suggest_for_session, root, session_id, urls=urls)
        while not future.done():
            status = (
                "点検は中断できません。通信の終了を待って戻ります。"
                if leave else "VOICEVOX と LLM で読みを点検しています…"
            )
            _draw_lines(screen, ["[読みを点検]", status, "Esc: 終了後に戻る  Ctrl-Q: 終了後に終了"], reserved)
            key = _key(screen)
            if key in ("\x1b", "\x11", "\x03"):
                leave = True
                quit_requested = quit_requested or key in ("\x11", "\x03")
        try:
            _org, model, entries = future.result()
        except Exception as exc:  # 外部サービスの失敗を操作画面に表示する
            return f"読みの点検に失敗しました: {type(exc).__name__}: {exc}", False, False
    note = f"{len(entries)} 件の誤読候補を未承認辞書へ追記しました" if entries else "新しい誤読候補はありません"
    return f"{note}（{model}）", leave, quit_requested


def show_voice_check(
    screen: curses.window, root: Path, session_id: str, reserved: int, voicevox_url: str | None = None,
) -> bool:
    """候補を閲覧し、明示操作で点検・編集・本登録・却下する。Ctrl-Q なら True。"""
    from studio.terminal_replay import _draw_lines, _key
    from studio.terminal_ui import wrap_cells

    org = session_org(root, session_id)
    if not org:
        while True:
            _draw_lines(screen, ["組織を特定できません。", "Esc: 戻る  Ctrl-Q: 終了"], reserved)
            key = _key(screen)
            if key in ("\x11", "\x03"):
                return True
            if key == "\x1b":
                return False
    selected: set[str] = set()
    edited: dict[str, str] = {}
    index = 0
    notice = "C: 点検を実行（VOICEVOX・LLM を使用）"
    while True:
        candidates = list_pending(root, org)
        selected.intersection_update(surface for surface, *_ in candidates)
        index = max(0, min(index, len(candidates) - 1))
        height = max(1, screen.getmaxyx()[0] - reserved)
        width = max(1, screen.getmaxyx()[1] - 1)
        header = [
            f"[読みの点検] {session_id} / {org}",
            "上下/PgUp/PgDn: 移動  Space: 選択  E: 読み修正",
            "C: 点検（LLM使用） A: 本登録  D: 却下  Esc: 戻る  Ctrl-Q: 終了",
            "英字候補は未承認でも読み上げに適用されます",
            notice,
        ]
        body: list[str] = []
        current_line = 0
        for i, (surface, reading, review, heard) in enumerate(candidates):
            if i == index:
                current_line = len(body)
            marker = ("▶" if i == index else " ") + ("[x]" if surface in selected else "[ ]")
            value = edited.get(surface, reading)
            label = f"{marker} {surface}: {heard + ' → ' if heard else '→ '}{value}"
            if review:
                label += "（要確認・承認まで未適用）"
            body.extend(wrap_cells(label, width))
        if not body:
            body.append("未承認の候補はありません")
        count = max(1, height - len(header))
        top = max(0, min(current_line, len(body) - count))
        _draw_lines(screen, header + body[top:top + count], reserved)
        key = _key(screen)
        if key in ("\x11", "\x03"):
            return True
        if key == "\x1b":
            return False
        if key in (curses.KEY_UP, curses.KEY_DOWN, curses.KEY_PPAGE, curses.KEY_NPAGE, "\x10", "\x0e"):
            delta = {
                curses.KEY_UP: -1, curses.KEY_DOWN: 1, curses.KEY_PPAGE: -count,
                curses.KEY_NPAGE: count, "\x10": -count, "\x0e": count,
            }[key]
            index = max(0, min(len(candidates) - 1, index + delta))
        elif key == " " and candidates:
            surface = candidates[index][0]
            if surface in selected:
                selected.remove(surface)
            else:
                selected.add(surface)
            edited.clear()
        elif key in ("e", "E"):
            if len(selected) != 1:
                notice = "読みを修正する候補を1件選択してください"
                continue
            surface = next(iter(selected))
            reading = next(reading for name, reading, _review, _heard in candidates if name == surface)
            value, quit_requested = _edit_reading(screen, reserved, surface, edited.get(surface, reading))
            if quit_requested:
                return True
            if value is not None:
                edited = {surface: value}
                notice = "修正した読みは本登録時に保存します"
        elif key in ("c", "C"):
            notice, leave, quit_requested = _run_check(screen, root, session_id, reserved, voicevox_url)
            if quit_requested:
                return True
            if leave:
                return False
            selected.clear()
            edited.clear()
        elif key in ("a", "A", "d", "D"):
            if not selected:
                notice = "候補を選択してください"
                continue
            surfaces = [surface for surface, *_ in candidates if surface in selected]
            try:
                if key in ("a", "A"):
                    done = adopt_pending(root, org, surfaces, readings_override=edited)
                    action = "辞書へ本登録"
                else:
                    done = reject_pending(root, org, surfaces)
                    action = "候補を却下"
            except (OSError, ValueError) as exc:
                notice = f"候補の処理に失敗しました: {exc}"
                continue
            notice = f"{action}: {len(done)} 件（{', '.join(done)}）"
            selected.clear()
            edited.clear()
