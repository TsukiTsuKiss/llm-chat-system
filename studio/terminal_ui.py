"""Lightweight curses renderer; only the UI thread touches the terminal."""

from __future__ import annotations

import argparse
import curses
import io
import queue
import threading
import unicodedata
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from typing import Callable

from studio.display import format_session_end_lines, format_step_metrics_line
from studio.engine import EngineEvent, SessionEngine
from studio.loader import SessionContext
from studio.voice import VoiceProgress, VoiceReader

HISTORY_CHARS = 100_000
UIEvent = EngineEvent | VoiceProgress

# 色を付けない進行用ラベル（話者名を引き立てる）
SYSTEM_NAMES = frozenset({"セッション", "計測", "通知", "エラー", "確認", "終了"})


class TerminalSessionError(RuntimeError):
    pass


def cell_width(text: str) -> int:
    return sum(
        0 if unicodedata.combining(ch) else 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        for ch in text
    )


def wrap_cells(text: str, width: int) -> list[str]:
    lines: list[str] = []
    for paragraph in text.expandtabs(4).split("\n"):
        line, used = "", 0
        for ch in paragraph:
            if unicodedata.category(ch).startswith("C"):
                continue
            size = cell_width(ch)
            if size == 0:
                if line:
                    line += ch
                continue
            if size > width:
                ch, size = "?", 1
            if used + size > width:
                lines.append(line)
                line, used = "", 0
            line += ch
            used += size
        lines.append(line)
    return lines


@dataclass
class Message:
    name: str
    text: str = ""
    _width: int = 0
    _text: str = ""
    _lines: list[str] = field(default_factory=list)

    def lines(self, width: int) -> list[str]:
        if width != self._width or self.text != self._text or not self._lines:
            self._lines = wrap_cells(f"{self.name}: {self.text}", width)
            self._width, self._text = width, self.text
        return self._lines


class TerminalModel:
    def __init__(self) -> None:
        self.messages: list[Message] = []
        self.active: dict[str, Message] = {}
        self.generating: dict[str, str] = {}
        self.synthesizing: dict[str, str] = {}
        self.playing = ""
        self.spoken = ""
        self.busy = False
        self.awaiting = ""
        self.prompt = "入力 /quit 終了"
        self.closing = False
        self.failed = False
        self.errors: list[str] = []
        self.stopped = False
        self.follow = True
        self.top = 0
        self.speaker_order: dict[str, int] = {}

    def add(self, name: str, text: str) -> Message:
        if name not in SYSTEM_NAMES and name not in self.speaker_order:
            self.speaker_order[name] = len(self.speaker_order)
        message = Message(name, text)
        self.messages.append(message)
        self.trim()
        return message

    def trim(self) -> None:
        total = sum(len(m.text) + len(m.name) for m in self.messages)
        while total > HISTORY_CHARS and len(self.messages) > 1:
            removed = self.messages.pop(0)
            total -= len(removed.text) + len(removed.name)
            self.top = max(0, self.top - len(removed._lines))
        if self.messages and len(self.messages[0].text) > HISTORY_CHARS:
            self.messages[0].text = self.messages[0].text[-HISTORY_CHARS:]

    def apply(self, event: UIEvent) -> None:
        if isinstance(event, VoiceProgress):
            if event.kind == "synth_start":
                self.synthesizing[event.engine] = event.name
            elif event.kind == "synth_stop":
                self.synthesizing.pop(event.engine, None)
            elif event.kind == "play_start":
                self.playing, self.spoken = event.name, event.text
            elif event.kind == "play_stop":
                self.playing, self.spoken = "", ""
            return
        p = event.payload
        kind = event.type
        if kind == "session_start":
            self.add("セッション", f"{p['session_id']} / {p['org']} / {p.get('workflow') or '直接送信'}")
        elif kind == "step_start":
            tid = p["talent_id"]
            self.active[tid] = self.add(p["display_name"], "")
            self.generating[tid] = f"{p['display_name']}（回答待ち）"
        elif kind == "chunk":
            tid = p["talent_id"]
            if tid in self.active:
                self.active[tid].text += p["text"]
                self.generating[tid] = f"{self.active[tid].name}（回答受信中）"
                self.trim()
        elif kind == "step_done":
            tid = p["talent_id"]
            message = self.active.pop(tid, None)
            if message is None:
                message = self.add(p.get("display_name", tid), "")
            message.text = p["text"]
            self.add("計測", format_step_metrics_line(p) + "\n")
            self.generating.pop(tid, None)
            self.trim()
        elif kind == "step_error":
            tid = p["talent_id"]
            self.active.pop(tid, None)
            self.generating.pop(tid, None)
            self.add("エラー", f"{tid}: {p['error']}")
        elif kind in ("await_text", "await_choice"):
            self.awaiting = kind
            self.prompt = "続けますか？ y=続行 / n=終了" if kind == "await_choice" else "回答を入力してください"
            for key in ("prior_text", "briefing", "prompt"):
                if p.get(key):
                    self.add("確認", p[key])
        elif kind == "notice":
            self.add("通知", p.get("text", ""))
        elif kind == "session_done":
            self.add("終了", "\n".join(format_session_end_lines(p)))
        elif kind == "ui_turn_done":
            self.busy, self.awaiting = False, ""
            self.generating.clear()
            self.prompt = "入力 /quit 終了"
        elif kind == "ui_error":
            self.failed = True
            self.errors.append(p["text"])
            self.add("エラー", p["text"])
        elif kind == "ui_stopped":
            self.stopped = True

    def conversation(self, width: int) -> list[str]:
        return [line for message in self.messages for line in message.lines(width)]

    def visible(self, width: int, height: int) -> list[str]:
        lines = self.conversation(width)
        last_top = max(0, len(lines) - height)
        self.top = last_top if self.follow else min(self.top, last_top)
        return lines[self.top:self.top + height]

    def scroll(self, delta: int, width: int, height: int) -> None:
        self.visible(width, height)
        last_top = max(0, len(self.conversation(width)) - height)
        self.top = max(0, min(last_top, self.top + delta))
        self.follow = self.top == last_top


class OutputToEvents(io.TextIOBase):
    """Keep warnings and diagnostic prints out of the curses screen."""

    def __init__(self, post: Callable[[UIEvent], None]) -> None:
        self.post = post
        self.pending = ""
        self.lock = threading.Lock()

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        with self.lock:
            self.pending += text
            while "\n" in self.pending or len(self.pending) >= 4096:
                newline = self.pending.find("\n")
                if 0 <= newline < 4096:
                    line, self.pending = self.pending.split("\n", 1)
                else:
                    line, self.pending = self.pending[:4096], self.pending[4096:]
                if line.strip():
                    self.post(EngineEvent("notice", {"text": line}))
        return len(text)

    def flush(self) -> None:
        with self.lock:
            if self.pending:
                self.post(EngineEvent("notice", {"text": self.pending}))
                self.pending = ""


class TerminalSession:
    def __init__(self, ctx: SessionContext, args: argparse.Namespace) -> None:
        self.ctx, self.args = ctx, args
        self.events: queue.Queue[UIEvent] = queue.Queue(maxsize=256)
        self.requests: queue.Queue[str | None] = queue.Queue()
        self.replies: queue.Queue[str | None] = queue.Queue()
        self.stopping = threading.Event()
        self.worker = threading.Thread(target=self._run, name="studio-terminal")

    def stop(self) -> None:
        self.stopping.set()
        self.requests.put(None)
        self.replies.put(None)

    def _run(self) -> None:
        engine = SessionEngine(self.ctx)
        voice: VoiceReader | None = None
        try:
            if self.args.voice or self.args.voicevox_url is not None:
                from MultiRoleStudio import create_voice_reader

                voice = create_voice_reader(self.args, self.ctx)
                if voice:
                    voice.on_progress = self.events.put
            while not self.stopping.is_set():
                text = self.requests.get()
                if text is None:
                    break
                gen = engine.run_turn(
                    text, stream=self.args.stream, no_user_context=self.args.no_user_context,
                    no_user_context_rag=self.args.no_user_context_rag, web_search=self.args.web_search,
                )
                reply = None
                try:
                    while not self.stopping.is_set():
                        try:
                            event = gen.send(reply)
                        except StopIteration:
                            break
                        reply = None
                        if voice:
                            voice.handle(event)
                        self.events.put(event)
                        if event.type in ("await_text", "await_choice"):
                            reply = self.replies.get()
                finally:
                    gen.close()
                if voice:
                    voice.mark_turn_end()
                self.events.put(EngineEvent("ui_turn_done", {}))
        except Exception as exc:
            self.events.put(EngineEvent("ui_error", {"text": f"{type(exc).__name__}: {exc}"}))
        finally:
            try:
                if engine.state and engine.state.started:
                    self.events.put(engine.finish())
            except Exception as exc:
                self.events.put(EngineEvent("ui_error", {"text": f"セッション終了処理: {type(exc).__name__}: {exc}"}))
            finally:
                try:
                    if voice:
                        voice.close()
                except Exception as exc:
                    self.events.put(EngineEvent("ui_error", {"text": f"音声終了処理: {type(exc).__name__}: {exc}"}))
                finally:
                    self.events.put(EngineEvent("ui_stopped", {}))


@dataclass(frozen=True)
class Layout:
    height: int
    width: int
    conversation_height: int
    voice_height: int


def layout(rows: int, columns: int, voice: bool, reserved: int) -> Layout:
    height, width = max(0, rows - reserved), max(1, columns - 1)
    voice_height = 3 if voice else 0
    status_height = 2 if voice else 1
    return Layout(height, width, max(1, height - 4 - voice_height - status_height), voice_height)


def initialize_heading_color(model: TerminalModel) -> int:
    if not curses.has_colors():
        return 0
    try:
        curses.start_color()
        if curses.COLORS < 8 or curses.COLOR_PAIRS < 2:
            return 0
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_CYAN, -1)
        return curses.color_pair(1)
    except curses.error as exc:
        model.add("通知", f"見出しの色を設定できないため、太字のみで表示します: {exc}")
        return 0


# 話者名に初出順で割り当てる色（色ペア 2〜 を使う。1 は見出し）
NAME_COLOR_SOURCES = (
    curses.COLOR_YELLOW,
    curses.COLOR_GREEN,
    curses.COLOR_MAGENTA,
    curses.COLOR_BLUE,
    curses.COLOR_RED,
    curses.COLOR_WHITE,
)


def initialize_name_colors() -> tuple[int, ...]:
    """話者名用の色属性。使えない端末では空（名前は従来どおり無装飾）。"""
    if not curses.has_colors():
        return ()
    try:
        curses.start_color()
        if curses.COLORS < 8 or curses.COLOR_PAIRS < 2 + len(NAME_COLOR_SOURCES):
            return ()
        curses.use_default_colors()
        attrs = []
        for index, color in enumerate(NAME_COLOR_SOURCES):
            curses.init_pair(2 + index, color, -1)
            attrs.append(curses.color_pair(2 + index))
        return tuple(attrs)
    except curses.error:
        return ()  # 見出し側で通知済みのため黙って無効化する


def draw(
    screen: curses.window, model: TerminalModel, size: Layout, text: str, cursor: int,
    heading_color: int = 0, name_colors: tuple[int, ...] = (),
) -> None:
    headings: dict[int, str] = {}
    names: dict[int, tuple[str, int]] = {}
    if size.height < 10 or size.width < 39:
        lines = ["端末を広げてください（推奨 80桁 x 20行）", "/quit または Ctrl-Q で終了"]
        cursor_y, cursor_x = 0, 0
    else:
        title = "MultiRoleStudioCLI | PgUp/PgDn 履歴 / End 最新 / Ctrl-Q 終了"
        if model.closing:
            title = "終了準備中（応答・音声再生の終了を待っています）"
        lines = [title, "[会話]" + ("" if model.follow else " 過去を閲覧中 / End で追従")]
        headings[1] = "[会話]"
        conversation = model.visible(size.width, size.conversation_height)
        if name_colors:
            # 各メッセージ先頭行の「名前:」を初出順の色で上書きする
            first_lines: dict[int, str] = {}
            index = 0
            for message in model.messages:
                first_lines[index] = message.name
                index += len(message.lines(size.width))
            for offset in range(len(conversation)):
                name = first_lines.get(model.top + offset)
                if name in model.speaker_order:
                    attr = name_colors[model.speaker_order[name] % len(name_colors)]
                    names[len(lines) + offset] = (f"{name}:", attr)
        lines += conversation + [""] * (size.conversation_height - len(conversation))
        if size.voice_height:
            headings[len(lines)] = "[読み上げ]"
            lines.append(f"[読み上げ] {model.playing or '待機'}")
            spoken = wrap_cells(model.spoken, size.width)[:2]
            lines += spoken + [""] * (2 - len(spoken))
        lines.append("回答: " + (" / ".join(model.generating.values()) or ("処理中" if model.busy else "待機")))
        if size.voice_height:
            synth_names = list(dict.fromkeys(model.synthesizing.values()))
            synth = " / ".join(synth_names) or "待機"
            lines.append(f"合成: {synth} ({len(model.synthesizing)}台) | 再生: {model.playing or '待機'}")
        input_heading = "[" + model.prompt + "]"
        headings[len(lines)] = input_heading
        lines.append(input_heading)
        start = cursor
        while start > 0 and cell_width(text[start - 1:cursor]) < size.width - 3:
            start -= 1
        lines.append(wrap_cells("> " + text[start:], size.width)[0])
        cursor_y, cursor_x = len(lines) - 1, 2 + cell_width(text[start:cursor])
    heading_attr = heading_color | (curses.termattrs() & curses.A_BOLD)
    bold = curses.termattrs() & curses.A_BOLD
    for y in range(size.height):
        screen.move(y, 0)
        screen.clrtoeol()
        if y < len(lines):
            screen.addstr(y, 0, wrap_cells(lines[y], size.width)[0])
            if heading_attr and y in headings:
                screen.addstr(y, 0, wrap_cells(headings[y], size.width)[0], heading_attr)
            if y in names:
                prefix, attr = names[y]
                screen.addstr(y, 0, wrap_cells(prefix, size.width)[0], attr | bold)
    if size.height:
        screen.move(min(cursor_y, size.height - 1), min(cursor_x, size.width - 1))
    screen.noutrefresh()
    curses.doupdate()


def run_terminal(screen: curses.window, ctx: SessionContext, args: argparse.Namespace) -> int:
    curses.raw()
    screen.keypad(True)
    screen.timeout(100)
    model = TerminalModel()
    heading_color = initialize_heading_color(model)
    name_colors = initialize_name_colors()
    session = TerminalSession(ctx, args)
    output = OutputToEvents(session.events.put)
    text, cursor = "", 0
    dirty = True
    previous_size = None
    voice = args.voice or args.voicevox_url is not None
    with redirect_stdout(output), redirect_stderr(output):
        session.worker.start()
        try:
            while not model.stopped:
                for _ in range(256):
                    try:
                        event = session.events.get_nowait()
                    except queue.Empty:
                        break
                    model.apply(event)
                    dirty = True
                current_size = layout(*screen.getmaxyx(), voice, args.reserve_lines)
                if dirty or current_size != previous_size:
                    draw(screen, model, current_size, text, cursor, heading_color, name_colors)
                    dirty, previous_size = False, current_size
                try:
                    key = screen.get_wch()
                except curses.error:
                    continue
                except KeyboardInterrupt:
                    key = "\x11"
                dirty = True
                if key in ("\x11", "\x03"):
                    model.closing = True
                    session.stop()
                elif key in ("\n", "\r", curses.KEY_ENTER) and not model.closing:
                    submitted = text.strip()
                    if submitted == "/quit":
                        model.closing = True
                        session.stop()
                    elif submitted and (not model.busy or model.awaiting):
                        model.add("あなた", submitted)
                        if model.awaiting:
                            reply = submitted
                            if model.awaiting == "await_choice":
                                reply = "exit" if submitted.lower() in ("n", "no", "exit", "終了") else "continue"
                            session.replies.put(reply)
                            model.awaiting = ""
                            model.prompt = "入力 /quit 終了"
                        else:
                            model.busy = True
                            session.requests.put(submitted)
                        text, cursor = "", 0
                    elif submitted:
                        model.add("通知", "回答処理中です。次の入力は編集できますが、送信は終了までお待ちください")
                elif key in (curses.KEY_PPAGE, curses.KEY_NPAGE, curses.KEY_UP, curses.KEY_DOWN):
                    delta = {
                        curses.KEY_PPAGE: -current_size.conversation_height,
                        curses.KEY_NPAGE: current_size.conversation_height,
                        curses.KEY_UP: -1, curses.KEY_DOWN: 1,
                    }[key]
                    model.scroll(delta, current_size.width, current_size.conversation_height)
                elif key == curses.KEY_END:
                    model.follow = True
                elif key == curses.KEY_HOME:
                    model.follow, model.top = False, 0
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
                elif key == "\x0c":
                    screen.redrawwin()
                elif isinstance(key, str) and key.isprintable():
                    if len(text) >= 8000:
                        model.add("通知", "入力上限は 8000 文字です")
                    else:
                        text = text[:cursor] + key + text[cursor:]
                        cursor += len(key)
        finally:
            session.stop()
            while session.worker.is_alive():
                try:
                    model.apply(session.events.get(timeout=0.1))
                except queue.Empty:
                    continue
            session.worker.join()
            output.flush()
    if model.failed:
        raise TerminalSessionError("\n".join(model.errors))
    return 0
