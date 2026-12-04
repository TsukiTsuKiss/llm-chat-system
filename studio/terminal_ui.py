"""Lightweight curses renderer; only the UI thread touches the terminal."""

from __future__ import annotations

import argparse
import curses
import io
import queue
import shlex
import threading
import unicodedata
import uuid
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from typing import Callable, Literal

from studio.call_context import CallTranscript, ContextMode, call_input, format_call_messages, returned_input
from studio.display import format_session_end_lines, format_step_metrics_line
from studio.engine import EngineEvent, SessionEngine
from studio.loader import SessionContext, list_organizations, list_workflows, load_session_context
from studio.validation import StudioValidationError
from studio.voice import VoiceProgress, VoiceReader

HISTORY_CHARS = 100_000
UIEvent = EngineEvent | VoiceProgress

# 色を付けない進行用ラベル（話者名を引き立てる）
SYSTEM_NAMES = frozenset({"セッション", "計測", "通知", "エラー", "確認", "終了"})

COMMAND_HELP = (
    "コマンド一覧\n"
    "/help: この一覧\n"
    "F2 / F3 / /select: 組織・ワークフロー切替\n"
    "/cancel-switch: 切替予約を取り消す\n"
    "/call [組織ID ワークフローID]: 呼び出し\n"
    "/jump [組織ID ワークフローID]: 移動\n"
    "  IDを省略すると一覧、直接送信はワークフローIDに -\n"
    "  引き継ぐ文脈とトピックを選び、確認して実行\n"
    "/return: 呼び出し元に戻る\n"
    "/quit / Ctrl-Q: 終了\n"
    "PgUp / PgDn、Ctrl-P / Ctrl-N: 履歴、End: 最新へ"
)


class TerminalSessionError(RuntimeError):
    pass


@dataclass(frozen=True)
class PauseRequest:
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
        self.requests: queue.Queue[str | PauseRequest | None] = queue.Queue()
        self.replies: queue.Queue[str | None] = queue.Queue()
        self.stopping = threading.Event()
        self.cancel_voice = threading.Event()
        self.voice_lock = threading.Lock()
        self.voice: VoiceReader | None = None
        self.engine = SessionEngine(ctx)
        self.jump_arrival: dict[str, str] | None = None
        self.worker = threading.Thread(target=self._run, name="studio-terminal")

    def stop(self, *, interrupt_voice: bool = False) -> None:
        if interrupt_voice:
            self.cancel_voice.set()
        self.stopping.set()
        self.requests.put(None)
        self.replies.put(None)
        if interrupt_voice:
            with self.voice_lock:
                voice = self.voice
            if voice:
                voice.cancel()

    def _run(self) -> None:
        engine = self.engine
        voice: VoiceReader | None = None
        voice_drain_failed = False
        try:
            if self.args.voice or self.args.voicevox_url is not None:
                from MultiRoleStudio import create_voice_reader

                voice = create_voice_reader(self.args, self.ctx)
                if voice:
                    voice.on_progress = self.events.put
                    with self.voice_lock:
                        self.voice = voice
                        cancel_voice = self.cancel_voice.is_set()
                    if cancel_voice:
                        voice.cancel()
            while not self.stopping.is_set():
                text = self.requests.get()
                if text is None:
                    break
                if isinstance(text, PauseRequest):
                    if voice:
                        try:
                            voice.drain()
                        except RuntimeError:
                            voice_drain_failed = True
                            raise
                    self.events.put(EngineEvent("ui_paused", {}))
                    continue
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
                        if event.type == "turn_start" and self.jump_arrival is not None:
                            if engine.state is None or engine.state.logger is None:
                                raise RuntimeError("移動先のセッション記録がありません")
                            engine.state.logger.write_line({"type": "jump_arrival", **self.jump_arrival})
                            self.jump_arrival = None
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
                        if self.cancel_voice.is_set():
                            voice.cancel()
                            voice.close(wait=False)
                        elif voice_drain_failed:
                            voice.close(wait=False)
                        else:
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


@dataclass
class SessionSelector:
    organizations: list[str]
    workflows: list[str]
    index: int
    stage: str = "organization"
    org_id: str = ""

    @classmethod
    def open(cls, ctx: SessionContext) -> SessionSelector:
        organizations = list_organizations(ctx.root)
        workflows = [""] + list_workflows(ctx.root)
        index = organizations.index(ctx.org_id) if ctx.org_id in organizations else 0
        return cls(organizations, workflows, index)

    @property
    def choices(self) -> list[str]:
        return self.organizations if self.stage == "organization" else self.workflows

    def move(self, delta: int) -> None:
        if self.choices:
            self.index = max(0, min(len(self.choices) - 1, self.index + delta))

    def choose(self, ctx: SessionContext) -> tuple[str, str | None] | None:
        if not self.choices:
            return None
        if self.stage == "organization":
            self.org_id = self.organizations[self.index]
            self.stage = "workflow"
            previous = (ctx.workflow_id or "") if self.org_id == ctx.org_id else ""
            self.index = self.workflows.index(previous) if previous in self.workflows else 0
            return None
        return self.org_id, self.workflows[self.index] or None


@dataclass
class CallFrame:
    ctx: SessionContext
    session: TerminalSession
    transcript: CallTranscript = field(default_factory=CallTranscript)
    session_id: str = ""
    returned: list[str] = field(default_factory=list)
    call_id: str = ""
    call_topic: str = ""
    context_mode: ContextMode = "none"
    call_logged: bool = False
    jump_id: str = ""


@dataclass
class CallForm:
    ctx: SessionContext
    operation: Literal["call", "jump"] = "call"
    stage: str = "context"
    index: int = 0
    topic: str = ""
    context: str = ""
    preview_top: int = 0

    @property
    def mode(self) -> ContextMode:
        return ("none", "recent", "all")[self.index]


def record_call(frame: CallFrame, record: dict[str, object]) -> None:
    state = frame.session.engine.state
    if state is None or state.logger is None or not state.started:
        raise RuntimeError("呼び出し元のセッションが開始されていません")
    state.logger.write_line(record)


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
    heading_color: int = 0, name_colors: tuple[int, ...] = (), ctx: SessionContext | None = None,
    switch_stopping: bool = False,
) -> None:
    headings: dict[int, str] = {}
    names: dict[int, tuple[str, int]] = {}
    if size.height < 10 or size.width < 39:
        lines = ["端末を広げてください（推奨 80桁 x 20行）", "/quit または Ctrl-Q で終了"]
        cursor_y, cursor_x = 0, 0
    else:
        title = "MultiRoleStudioCLI | F2/F3 /select 切替 | PgUp/PgDn Ctrl-P/N | Ctrl-Q 終了"
        if model.closing:
            title = ("切替準備中" if switch_stopping else "終了準備中") + "（応答・音声再生の終了を待っています）"
        current = f" {ctx.org_id} / {ctx.workflow_id or '直接送信'}" if ctx else ""
        lines = [title, "[会話]" + current + ("" if model.follow else " 過去を閲覧中 / End で追従")]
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
        normal_prompt = model.prompt == "入力 /quit 終了"
        input_heading = "[入力]" if normal_prompt else "[" + model.prompt + "]"
        headings[len(lines)] = input_heading
        hint = " /help /call /jump /return /quit" if normal_prompt else ""
        lines.append(input_heading + hint)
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


def draw_selector(screen: curses.window, selector: SessionSelector, size: Layout) -> None:
    if size.height < 6 or size.width < 39:
        lines = ["端末を広げてください", "Esc: 戻る / Ctrl-Q: 終了"]
    else:
        label = "組織" if selector.stage == "organization" else f"ワークフロー（{selector.org_id}）"
        lines = [f"[{label}を選択]", "上下: 選択  Enter: 決定  Esc: 戻る"]
        choices = selector.choices
        if not choices:
            lines.append("選択できる組織がありません")
        else:
            visible_count = size.height - 3
            top = max(0, selector.index - visible_count + 1)
            for index in range(top, min(len(choices), top + visible_count)):
                choice = choices[index] or "直接送信（全ロール）"
                lines.append(("> " if index == selector.index else "  ") + choice)
            if top or top + visible_count < len(choices):
                lines.append(f"{selector.index + 1} / {len(choices)}")
    for y in range(size.height):
        screen.move(y, 0)
        screen.clrtoeol()
        if y < len(lines):
            screen.addstr(y, 0, wrap_cells(lines[y], size.width)[0])
    if size.height:
        screen.move(0, 0)
    screen.noutrefresh()
    curses.doupdate()


def draw_call_form(screen: curses.window, form: CallForm, size: Layout) -> None:
    if size.height < 6 or size.width < 39:
        lines = ["端末を広げてください", "Esc: 取り消し / Ctrl-Q: 終了"]
    elif form.stage == "context":
        lines = [
            f"[{form.operation}: {form.ctx.org_id} / {form.ctx.workflow_id or '直接送信'}]",
            "引き継ぐ文脈を選択（上下 / Enter、Esc: 取り消し）",
        ]
        labels = ("引き継がない", "直近の質問と回答", "会話全体")
        lines.extend(("> " if index == form.index else "  ") + label for index, label in enumerate(labels))
    else:
        header = [
            f"[受け渡す会話・質問を確認: {form.ctx.org_id} / {form.ctx.workflow_id or '直接送信'}]",
            "Enter: 呼び出し  Esc: 取消  上下/PgUp/PgDn/Ctrl-P/N: 内容を確認",
        ]
        models = ", ".join(
            f"{talent}: {entry.get('assistant', '')}/{entry.get('model', '')}"
            for talent, entry in form.ctx.model_mapping.items()
        )
        body = (
            f"送信先: {models}\n"
            "組織の指示・ユーザーコンテキスト・RAG は設定に従い別途付加されます。\n"
            f"文字数: {len(call_input(form.topic, form.context, operation=form.operation))}\n\n"
            f"{call_input(form.topic, form.context, operation=form.operation)}"
        )
        wrapped = wrap_cells(body, size.width)
        height = size.height - len(header)
        form.preview_top = max(0, min(form.preview_top, max(0, len(wrapped) - height)))
        lines = header + wrapped[form.preview_top:form.preview_top + height]
    for y in range(size.height):
        screen.move(y, 0)
        screen.clrtoeol()
        if y < len(lines):
            screen.addstr(y, 0, wrap_cells(lines[y], size.width)[0])
    if size.height:
        screen.move(0, 0)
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
    frame = CallFrame(ctx, session)
    stack: list[CallFrame] = []
    output = OutputToEvents(session.events.put)
    text, cursor = "", 0
    dirty = True
    previous_size = None
    voice = args.voice or args.voicevox_url is not None
    selector: SessionSelector | None = None
    selector_operation: Literal["select", "call", "jump"] = "select"
    call_form: CallForm | None = None
    pending_call: CallForm | None = None
    pending_return = False
    return_stopping = False
    pending_context: SessionContext | None = None
    switch_stopping = False

    def load_target(org_id: str, workflow_id: str | None) -> SessionContext | None:
        try:
            return load_session_context(org_id, ctx.root, workflow_id=workflow_id, mapping_profile=args.mapping)
        except (StudioValidationError, OSError) as exc:
            model.add("エラー", f"切り替えできません:\n{exc}")
            return None

    def log_call(parent: CallFrame, record: dict[str, object]) -> bool:
        try:
            record_call(parent, record)
            return True
        except (OSError, RuntimeError) as exc:
            model.failed = True
            message = f"移動の記録に失敗しました: {exc}"
            model.errors.append(message)
            model.add("エラー", message)
            return False

    def start_destination(target: CallForm, *, jump_id: str = "", source_id: str = "") -> None:
        nonlocal ctx, session, frame
        ctx = target.ctx
        session = TerminalSession(ctx, args)
        if jump_id:
            session.jump_arrival = {"jump_id": jump_id, "source_session_id": source_id}
        frame = CallFrame(
            ctx, session, call_id=uuid.uuid4().hex if stack else "",
            call_topic=target.topic, context_mode=target.mode,
            jump_id=jump_id,
        )
        output.post = session.events.put
        model.stopped = model.closing = False
        suffix = "（/return で戻る）" if stack else "（戻り先なし）"
        model.add("通知", f"{target.operation}: {ctx.org_id} / {ctx.workflow_id or '直接送信'}{suffix}")
        model.add("あなた", target.topic)
        frame.transcript.start_turn(target.topic)
        model.busy = True
        session.requests.put(call_input(target.topic, target.context, operation=target.operation))
        session.worker.start()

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
                    if isinstance(event, EngineEvent):
                        if event.type == "session_start":
                            frame.session_id = event.payload["session_id"]
                            if stack:
                                frame.call_logged = log_call(stack[-1], {
                                    "type": "call_start", "call_kind": "interactive", "call_id": frame.call_id,
                                    "child_session_id": frame.session_id, "organization": ctx.org_id,
                                    "workflow": ctx.workflow_id, "topic": frame.call_topic,
                                    "context_mode": frame.context_mode,
                                    **({"jump_id": frame.jump_id} if frame.jump_id else {}),
                                })
                                if not frame.call_logged:
                                    session.stop()
                        elif event.type == "step_done" and frame.transcript.turns:
                            frame.transcript.add(event.payload.get("display_name", event.payload["talent_id"]), event.payload["text"])
                        elif event.type == "step_error" and frame.transcript.turns:
                            frame.transcript.add("実行エラー", f"{event.payload['talent_id']}: {event.payload['error']}")
                        elif event.type == "ui_paused" and pending_call is not None and pending_call.operation == "call" and not model.failed:
                            output.flush()
                            while not session.events.empty():
                                model.apply(session.events.get_nowait())
                            stack.append(frame)
                            target = pending_call
                            pending_call = None
                            start_destination(target)
                    if model.stopped and pending_call is not None and pending_call.operation == "jump" and not model.failed:
                        session.worker.join()
                        output.flush()
                        while not session.events.empty():
                            model.apply(session.events.get_nowait())
                        target = pending_call
                        jump_id, source_id = frame.jump_id, frame.session_id
                        if not stack or log_call(stack[-1], {
                            "type": "call_end", "call_kind": "interactive", "call_id": frame.call_id,
                            "child_session_id": source_id, "status": "jumped", "jump_id": jump_id,
                        }):
                            pending_call = None
                            start_destination(target, jump_id=jump_id, source_id=source_id)
                    if model.stopped and pending_return and stack and not model.failed:
                        session.worker.join()
                        output.flush()
                        while not session.events.empty():
                            model.apply(session.events.get_nowait())
                        result = format_call_messages(frame.transcript.messages("all"))
                        parent = stack[-1]
                        if log_call(parent, {
                            "type": "call_end", "call_kind": "interactive", "call_id": frame.call_id,
                            "child_session_id": frame.session_id, "status": "returned", "result": result,
                        }):
                            label = f"{ctx.org_id} / {ctx.workflow_id or '直接送信'}"
                            parent.returned.append(f"【{label} の結果】\n{result}")
                            parent.transcript.add(f"{label} の呼出結果", result)
                            frame = stack.pop()
                            ctx, session = frame.ctx, frame.session
                            output.post = session.events.put
                            model.stopped = model.closing = False
                            pending_return = return_stopping = False
                            model.add("通知", f"call から戻りました: {ctx.org_id} / {ctx.workflow_id or '直接送信'}（次の質問に結果を渡します）")
                    if model.stopped and pending_context is not None and not model.failed:
                        session.worker.join()
                        output.flush()
                        while not session.events.empty():
                            model.apply(session.events.get_nowait())
                        ctx, pending_context = pending_context, None
                        session = TerminalSession(ctx, args)
                        frame = CallFrame(ctx, session)
                        output.post = session.events.put
                        model.stopped = model.closing = False
                        switch_stopping = False
                        model.add("通知", f"新しいセッション: {ctx.org_id} / {ctx.workflow_id or '直接送信'}（会話の文脈は引き継ぎません）")
                        session.worker.start()
                if pending_context is not None and not model.busy and not switch_stopping and not model.failed:
                    model.closing = switch_stopping = True
                    session.stop()
                    dirty = True
                if pending_return and not model.busy and not return_stopping and not model.failed:
                    model.closing = return_stopping = True
                    session.stop()
                    dirty = True
                current_size = layout(*screen.getmaxyx(), voice, args.reserve_lines)
                if dirty or current_size != previous_size:
                    if selector:
                        draw_selector(screen, selector, current_size)
                    elif call_form and call_form.stage != "topic":
                        draw_call_form(screen, call_form, current_size)
                    else:
                        draw(screen, model, current_size, text, cursor, heading_color, name_colors, ctx, switch_stopping)
                    dirty, previous_size = False, current_size
                try:
                    key = screen.get_wch()
                except curses.error:
                    continue
                except KeyboardInterrupt:
                    key = "\x11"
                if key == "\x10":
                    key = curses.KEY_PPAGE
                elif key == "\x0e":
                    key = curses.KEY_NPAGE
                dirty = True
                if key in ("\x11", "\x03"):
                    pending_context = None
                    pending_call = None
                    pending_return = False
                    selector = None
                    call_form = None
                    switch_stopping = False
                    model.closing = True
                    session.stop(interrupt_voice=True)
                elif selector is not None:
                    if key == "\x1b":
                        if selector.stage == "workflow":
                            selector.stage = "organization"
                            selector.index = selector.organizations.index(selector.org_id)
                        else:
                            selector = None
                            selector_operation = "select"
                    elif key in (curses.KEY_UP, curses.KEY_DOWN, curses.KEY_PPAGE, curses.KEY_NPAGE):
                        delta = {
                            curses.KEY_UP: -1, curses.KEY_DOWN: 1,
                            curses.KEY_PPAGE: -max(1, current_size.height - 3),
                            curses.KEY_NPAGE: max(1, current_size.height - 3),
                        }[key]
                        selector.move(delta)
                    elif key in ("\n", "\r", curses.KEY_ENTER):
                        selection = selector.choose(ctx)
                        if selection is not None:
                            org_id, workflow_id = selection
                            target = load_target(org_id, workflow_id)
                            if target is not None:
                                if selector_operation != "select":
                                    call_form = CallForm(target, operation=selector_operation)
                                else:
                                    pending_context = target
                                    model.add("通知", "切替を予約しました。回答・読み上げの完了を待ちます")
                            selector = None
                            selector_operation = "select"
                elif call_form is not None and call_form.stage != "topic":
                    if key == "\x1b":
                        call_form = None
                    elif current_size.height < 6 or current_size.width < 39:
                        continue
                    elif call_form.stage == "context":
                        if key in (curses.KEY_UP, curses.KEY_DOWN):
                            call_form.index = max(0, min(2, call_form.index + (-1 if key == curses.KEY_UP else 1)))
                        elif key in ("\n", "\r", curses.KEY_ENTER):
                            call_form.context = format_call_messages(frame.transcript.messages(call_form.mode))
                            call_form.stage = "topic"
                            model.prompt = "深掘りのトピックを入力 / Esc 取消"
                    elif key in (curses.KEY_UP, curses.KEY_DOWN, curses.KEY_PPAGE, curses.KEY_NPAGE):
                        delta = {
                            curses.KEY_UP: -1, curses.KEY_DOWN: 1,
                            curses.KEY_PPAGE: -max(1, current_size.height - 2),
                            curses.KEY_NPAGE: max(1, current_size.height - 2),
                        }[key]
                        call_form.preview_top = max(0, call_form.preview_top + delta)
                    elif key in ("\n", "\r", curses.KEY_ENTER):
                        pending_call, call_form = call_form, None
                        model.prompt = "入力 /quit 終了"
                        model.closing = True
                        if pending_call.operation == "call":
                            model.add("通知", "call の準備中です。読み上げの完了を待ちます")
                            session.requests.put(PauseRequest())
                        else:
                            frame.jump_id = uuid.uuid4().hex
                            if log_call(frame, {
                                "type": "jump_start", "jump_id": frame.jump_id,
                                "organization": pending_call.ctx.org_id, "workflow": pending_call.ctx.workflow_id,
                                "topic": pending_call.topic, "context_mode": pending_call.mode,
                            }):
                                model.add("通知", "jump の準備中です。読み上げの完了を待ちます")
                                session.stop()
                            else:
                                pending_call = None
                                session.stop()
                elif call_form is not None and call_form.stage == "topic" and key == "\x1b":
                    call_form = None
                    model.prompt = "入力 /quit 終了"
                    text, cursor = "", 0
                elif key in (curses.KEY_F2, curses.KEY_F3) and not model.closing and call_form is None:
                    if stack:
                        model.add("通知", "call 中は /return で戻ってから切り替えてください")
                    elif pending_context is not None:
                        model.add("通知", "切替待ちです。取り消すには /cancel-switch を入力してください")
                    else:
                        try:
                            selector = SessionSelector.open(ctx)
                            selector_operation = "select"
                        except OSError as exc:
                            model.add("エラー", f"選択肢を読み込めません: {exc}")
                elif key in ("\n", "\r", curses.KEY_ENTER) and not model.closing:
                    submitted = text.strip()
                    if submitted == "/quit":
                        pending_context = None
                        pending_return = False
                        call_form = None
                        model.closing = True
                        session.stop(interrupt_voice=True)
                    elif call_form is not None and call_form.stage == "topic":
                        if submitted:
                            call_form.topic = submitted
                            call_form.stage = "confirm"
                            model.prompt = "入力 /quit 終了"
                            text, cursor = "", 0
                    elif submitted == "/help":
                        model.follow = True
                        message = model.add("通知", COMMAND_HELP)
                        lines = message.lines(current_size.width)
                        if len(lines) > current_size.conversation_height:
                            model.follow = False
                            model.top = len(model.conversation(current_size.width)) - len(lines)
                        text, cursor = "", 0
                    elif submitted == "/return":
                        if not stack:
                            model.add("通知", "戻る呼び出し元がありません")
                        elif pending_return:
                            model.add("通知", "呼び出し先の終了を待っています")
                        else:
                            pending_return = True
                            model.add("通知", "回答・読み上げの完了を待って /return します")
                        text, cursor = "", 0
                    elif submitted in ("/call", "/jump") or submitted.startswith(("/call ", "/jump ")):
                        operation: Literal["call", "jump"] = "jump" if submitted.startswith("/jump") else "call"
                        if model.busy or model.awaiting or pending_context is not None or pending_return:
                            model.add("通知", f"回答処理と切替が完了してから /{operation} してください")
                        elif not frame.session_id:
                            model.add("通知", "先に質問を送ってセッションを開始してください")
                        elif operation == "call" and len(stack) >= 3:
                            model.add("通知", "call の入れ子は 3 段までです")
                        else:
                            try:
                                parts = shlex.split(submitted)
                            except ValueError as exc:
                                model.add("エラー", f"/{operation} の引数が不正です: {exc}")
                            else:
                                if len(parts) == 1:
                                    try:
                                        selector = SessionSelector.open(ctx)
                                        selector_operation = operation
                                    except OSError as exc:
                                        model.add("エラー", f"選択肢を読み込めません: {exc}")
                                elif len(parts) == 3:
                                    org_id, workflow_id = parts[1:]
                                    try:
                                        valid = org_id in list_organizations(ctx.root) and (
                                            workflow_id == "-" or workflow_id in list_workflows(ctx.root)
                                        )
                                    except OSError as exc:
                                        model.add("エラー", f"選択肢を読み込めません: {exc}")
                                    else:
                                        if not valid:
                                            model.add("エラー", "組織またはワークフローが見つかりません")
                                        else:
                                            target = load_target(org_id, None if workflow_id == "-" else workflow_id)
                                            if target is not None:
                                                call_form = CallForm(target, operation=operation)
                                else:
                                    model.add("通知", f"使い方: /{operation} または /{operation} <組織> <ワークフロー>（直接送信は -）")
                        text, cursor = "", 0
                    elif submitted == "/cancel-switch":
                        if pending_context is not None:
                            pending_context = None
                            model.add("通知", "切替を取り消しました")
                        else:
                            model.add("通知", "切替の予約はありません")
                        text, cursor = "", 0
                    elif submitted == "/select":
                        if stack:
                            model.add("通知", "call 中は /return で戻ってから切り替えてください")
                        elif pending_context is not None:
                            model.add("通知", "切替待ちです。取り消すには /cancel-switch を入力してください")
                        else:
                            try:
                                selector = SessionSelector.open(ctx)
                                selector_operation = "select"
                            except OSError as exc:
                                model.add("エラー", f"選択肢を読み込めません: {exc}")
                        text, cursor = "", 0
                    elif submitted and (not model.busy or model.awaiting):
                        if (pending_context is not None or pending_return) and not model.awaiting:
                            model.add("通知", "切替・return 待ちのため送信できません")
                            continue
                        model.add("あなた", submitted)
                        if model.awaiting:
                            reply = submitted
                            if model.awaiting == "await_choice":
                                reply = "exit" if submitted.lower() in ("n", "no", "exit", "終了") else "continue"
                            session.replies.put(reply)
                            if frame.transcript.turns:
                                frame.transcript.add("ユーザー（確認への回答）", submitted)
                            model.awaiting = ""
                            model.prompt = "入力 /quit 終了"
                        else:
                            model.busy = True
                            frame.transcript.start_turn(submitted)
                            session.requests.put(returned_input(submitted, frame.returned))
                            frame.returned.clear()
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
            frames = [frame, *reversed(stack)]
            for index, closing_frame in enumerate(frames):
                closing_session = closing_frame.session
                output.post = closing_session.events.put
                closing_session.stop()
                while closing_session.worker.is_alive() or not closing_session.events.empty():
                    try:
                        event = closing_session.events.get(timeout=0.1)
                    except queue.Empty:
                        continue
                    model.apply(event)
                    if isinstance(event, EngineEvent) and event.type == "session_start":
                        closing_frame.session_id = event.payload["session_id"]
                closing_session.worker.join()
                output.flush()
                while not closing_session.events.empty():
                    model.apply(closing_session.events.get_nowait())
                if index + 1 < len(frames) and closing_frame.session_id:
                    parent = frames[index + 1]
                    if not closing_frame.call_logged:
                        closing_frame.call_logged = log_call(parent, {
                            "type": "call_start", "call_kind": "interactive", "call_id": closing_frame.call_id,
                            "child_session_id": closing_frame.session_id,
                            "organization": closing_frame.ctx.org_id, "workflow": closing_frame.ctx.workflow_id,
                            "topic": closing_frame.call_topic, "context_mode": closing_frame.context_mode,
                        })
                    if closing_frame.call_logged:
                        log_call(parent, {
                            "type": "call_end", "call_kind": "interactive", "call_id": closing_frame.call_id,
                            "child_session_id": closing_frame.session_id, "status": "interrupted",
                        })
    if model.failed:
        raise TerminalSessionError("\n".join(model.errors))
    return 0
