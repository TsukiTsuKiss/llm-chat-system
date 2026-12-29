"""Lightweight curses renderer; only the UI thread touches the terminal."""

from __future__ import annotations

import argparse
import curses
import io
import queue
import re
import shlex
import threading
import time
import unicodedata
import uuid
from collections import deque
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from typing import Callable, Literal
from urllib.parse import urlsplit

from studio.call_context import CallTranscript, ContextMode, call_input, format_call_messages, returned_input
from studio.display import format_session_end_lines, format_step_metrics_line
from studio.engine import EngineEvent, SessionEngine
from studio.loader import (
    SessionContext,
    available_workflows_for_org,
    list_organizations,
    list_workflows,
    load_model_mapping,
    load_organization_config,
    load_session_context,
    load_workflow,
)
from studio.validation import StudioValidationError, ValidationReport
from studio.voice import VoiceProgress, VoiceReader, entry_labels, load_voice_mapping

HISTORY_CHARS = 100_000
PLAYBACK_JOIN_GAP = 0.25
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
    "F5 / Ctrl-T: タイムライン表示切替\n"
    "F6 / /replay: 保存済みセッションを再生\n"
    "タイムライン: F7/F8 縮小/拡大、Ctrl-B/F 時間移動、F11 追従\n"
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


def _scroll_top(
    top: int, height: int, line_count: int, follow: bool, active_range: tuple[int, int] | None,
    active_line: int | None = None,
) -> int:
    last_top = max(0, line_count - height)
    if not follow:
        return min(top, last_top)
    if active_range is None:
        return last_top
    active_start, active_end = active_range
    if active_end - active_start > height and active_line is not None:
        return max(0, min(last_top, active_line - height // 2))
    if active_start < top or active_end > top + height:
        offset = max(0, (height - (active_end - active_start)) // 2)
        return max(0, min(last_top, active_start - offset))
    return top


def _progress_line(name: str, text: str, width: int, progress: float) -> int:
    count = int(len(text) * max(0.0, min(1.0, progress)))
    return len(wrap_cells(f"{name}: {text[:count]}", width)) - 1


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


@dataclass
class TimelineSpan:
    lane: str
    label: str
    start: float
    end: float | None = None


@dataclass
class TimelineLine:
    text: str
    bars: list[tuple[int, str, int]] = field(default_factory=list)


def timeline_engine_host(url: str) -> str:
    try:
        hostname = urlsplit(url).hostname
    except ValueError:
        return url
    if not hostname:
        return url
    return f"[{hostname}]" if ":" in hostname else hostname


@dataclass
class TimelineViewport:
    seconds: float | None = None
    left: float | None = None

    def interval(self, end: float) -> tuple[float, float]:
        if self.seconds is None:
            return 0.0, max(end, 0.001)
        left = max(0.0, end - self.seconds) if self.left is None else min(self.left, max(0.0, end - self.seconds))
        return left, left + self.seconds

    def handle(self, key: int | str, end: float) -> bool:
        if key == curses.KEY_F8:
            self.seconds = max(1.0, (self.seconds if self.seconds is not None else max(end, 2.0)) / 2)
        elif key == curses.KEY_F7:
            if self.seconds is not None:
                self.seconds = None if self.seconds * 2 >= end else self.seconds * 2
                if self.seconds is None:
                    self.left = None
        elif key in (curses.KEY_F9, curses.KEY_F10, "\x02", "\x06"):
            if self.seconds is not None:
                left, _ = self.interval(end)
                target = max(0.0, left + (-0.5 if key in (curses.KEY_F9, "\x02") else 0.5) * self.seconds)
                self.left = None if target >= max(0.0, end - self.seconds) else target
        elif key == curses.KEY_F11:
            self.left = None
        else:
            return False
        return True


class TerminalTimeline:
    def __init__(self) -> None:
        self.started: float | None = None
        self.spans: deque[TimelineSpan] = deque(maxlen=2000)
        self.active: dict[str, TimelineSpan] = {}
        self.engines: dict[str, int] = {}
        self.parallel = False
        self.omitted = False
        self.last_playback_file = ""
        self.last_playback_span: TimelineSpan | None = None

    def start(self, key: str, lane: str, label: str, now: float) -> None:
        self.stop(key, now)
        if self.started is None:
            self.started = now
        span = TimelineSpan(lane, label, now)
        if len(self.spans) == self.spans.maxlen:
            self.omitted = True
        self.spans.append(span)
        self.active[key] = span

    def stop(self, key: str, now: float) -> None:
        span = self.active.pop(key, None)
        if span is not None:
            span.end = now

    def apply(self, event: UIEvent, now: float) -> None:
        if isinstance(event, VoiceProgress):
            if event.kind.startswith("synth_"):
                if event.engine not in self.engines:
                    self.engines[event.engine] = len(self.engines) + 1
                lane = f"合成{self.engines[event.engine]}"
                if event.kind == "synth_start":
                    self.start(lane, lane, event.name, now)
                elif event.kind == "synth_stop":
                    self.stop(lane, now)
            elif event.kind == "play_start":
                previous = self.last_playback_span
                same_file = bool(event.file and event.file == self.last_playback_file)
                if (
                    same_file and previous is not None and previous.end is not None
                    and 0 <= now - previous.end <= PLAYBACK_JOIN_GAP
                    and any(span is previous for span in self.spans)
                ):
                    previous.end = None
                    self.active["再生"] = previous
                else:
                    self.start("再生", "再生", "" if same_file else event.name, now)
                    self.last_playback_span = self.active["再生"]
                self.last_playback_file = event.file
            elif event.kind == "play_stop":
                self.stop("再生", now)
            return
        if event.type == "ui_voice_engines":
            for url in event.payload["engines"]:
                if url not in self.engines:
                    self.engines[url] = len(self.engines) + 1
        elif event.type == "turn_start":
            if self.started is None:
                self.started = now
            self.parallel = False
        elif event.type == "phase_start":
            self.parallel = event.payload.get("phase_type") == "parallel"
        elif event.type == "step_start" and not self.parallel:
            talent_id = event.payload["talent_id"]
            name = event.payload.get("display_name", talent_id)
            self.start(f"回答:{talent_id}", "LLM回答", name, now)
        elif event.type == "step_done" and self.parallel:
            elapsed = event.payload.get("elapsed") or 0
            start = max(self.started if self.started is not None else now, now - elapsed)
            key = f"回答:{event.payload['talent_id']}"
            self.start(key, "LLM回答", event.payload.get("display_name", event.payload["talent_id"]), start)
            self.stop(key, now)
        elif event.type in ("step_done", "step_error") and not self.parallel:
            self.stop(f"回答:{event.payload.get('talent_id', '')}", now)
        elif event.type in ("ui_turn_done", "ui_error", "ui_stopped"):
            for key in list(self.active):
                if key.startswith("回答:"):
                    self.stop(key, now)

    def elapsed(self, now: float, *, extend_to_now: bool = False) -> float:
        origin = self.started if self.started is not None else now
        last_end = max((span.end if span.end is not None else span.start for span in self.spans), default=origin)
        return max(now if self.active or extend_to_now else last_end, origin + 0.001) - origin

    def render(
        self, width: int, now: float, viewport: TimelineViewport | None = None, *, extend_to_now: bool = False,
        synth_only: bool = False,
    ) -> list[TimelineLine]:
        spans = list(self.spans)
        spans.extend(span for span in self.active.values() if all(span is not item for item in spans))
        origin = self.started if self.started is not None else now
        total = self.elapsed(now, extend_to_now=extend_to_now)
        view_start, view_end = (viewport or TimelineViewport()).interval(total)
        start, end = origin + view_start, origin + view_end
        duration = view_end - view_start
        lanes = [
            *([] if synth_only else [("LLM回答", "LLM 回答", 0)]),
            *((f"合成{index}", timeline_engine_host(url), 1) for url, index in self.engines.items()),
            *([] if synth_only else [("再生", "スピーカー再生", 2)]),
        ]
        label_width = min(max(1, width - 12), max((cell_width(label) for _, label, _ in lanes), default=1))
        bar_width = max(1, width - label_width - 3)
        mode = "全体" if viewport is None or viewport.seconds is None else (
            "追従" if viewport.left is None else "過去"
        )
        lines = [
            TimelineLine(f"経過 {view_start:.1f}〜{view_end:.1f}秒 ({mode})  #=処理 >=進行中"),
            TimelineLine("F7/F8: 縮小/拡大  Ctrl-B/F: 時間移動  F11: 追従"),
        ]
        if self.omitted:
            lines.append(TimelineLine("古い表示履歴は省略しています"))
        for lane, lane_label, color_index in lanes:
            rows: list[list[str]] = []
            occupied: list[float] = []
            ranges: list[list[tuple[int, int]]] = []
            lane_spans = sorted((span for span in spans if span.lane == lane), key=lambda span: span.start)
            for span in lane_spans:
                finish = origin + total if span.end is None else span.end
                if (finish <= start and span.start < start) or span.start >= end:
                    continue
                left = min(bar_width - 1, max(0, int((span.start - start) / duration * bar_width)))
                right = min(bar_width, max(left + 1, int((finish - start) / duration * bar_width)))
                row = next((i for i, until in enumerate(occupied) if until <= span.start), len(rows))
                if row == len(rows):
                    rows.append([" "] * bar_width)
                    occupied.append(0.0)
                    ranges.append([])
                bar = rows[row]
                occupied[row] = span.end if span.end is not None else float("inf")
                ranges[row].append((left, right))
                bar[left:right] = ["#"] * (right - left)
                marker = span.end is None and finish <= end
                if marker:
                    bar[right - 1] = ">"
                pos = left
                limit = right - (1 if marker else 0)
                label = re.sub(r"\s*[（(][^）)]*[）)]\s*$", "", span.label)
                for char in label:
                    char_width = cell_width(char)
                    if char_width < 1 or pos + char_width > limit:
                        break
                    bar[pos] = char
                    if char_width == 2:
                        bar[pos + 1] = ""
                    pos += char_width
            if not rows:
                rows.append([" "] * bar_width)
                ranges.append([])
            label_lines = wrap_cells(lane_label, label_width)
            for index, bar in enumerate(rows):
                prefix = label_lines[0] if index == 0 else ""
                prefix += " " * max(0, label_width - cell_width(prefix))
                bars = [
                    (label_width + 1 + left, "".join(bar[left:right]), color_index)
                    for left, right in ranges[index]
                ]
                lines.append(TimelineLine(f"{prefix}|{''.join(bar)}|", bars))
            lines.extend(TimelineLine(label) for label in label_lines[1:])
        return lines

    def lines(self, width: int, now: float) -> list[str]:
        return [line.text for line in self.render(width, now)]


class TerminalModel:
    def __init__(self) -> None:
        self.messages: list[Message] = []
        self.active: dict[str, Message] = {}
        self.generating: dict[str, str] = {}
        self.synthesizing: dict[str, str] = {}
        self.playing = ""
        self.spoken = ""
        self.playing_file = ""
        self.play_progress: VoiceProgress | None = None
        self.voice_files: dict[str, deque[str]] = {}
        self.voice_messages: dict[str, Message] = {}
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
        self.timeline = TerminalTimeline()
        self.timeline_viewport = TimelineViewport()
        self.show_timeline = False
        self.timeline_top = 0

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
            for file, message in list(self.voice_messages.items()):
                if message is removed:
                    del self.voice_messages[file]
            total -= len(removed.text) + len(removed.name)
            self.top = max(0, self.top - len(removed._lines))
        if self.messages and len(self.messages[0].text) > HISTORY_CHARS:
            self.messages[0].text = self.messages[0].text[-HISTORY_CHARS:]

    def apply(self, event: UIEvent) -> None:
        event_time = event.timestamp if isinstance(event, VoiceProgress) else None
        self.timeline.apply(event, time.monotonic() if event_time is None else event_time)
        if isinstance(event, VoiceProgress):
            if event.kind == "synth_start":
                self.synthesizing[event.engine] = event.name
            elif event.kind == "synth_stop":
                self.synthesizing.pop(event.engine, None)
            elif event.kind == "play_start":
                self.playing, self.spoken = event.name, event.text
                self.playing_file = event.file
                self.play_progress = event
            elif event.kind == "play_stop":
                self.playing, self.spoken = "", ""
                self.playing_file = ""
                self.play_progress = None
            return
        p = event.payload
        kind = event.type
        if kind == "session_start":
            self.add("セッション", f"{p['session_id']} / {p['org']} / {p.get('workflow') or '直接送信'}")
        elif kind == "ui_voice_queued":
            self.voice_files.setdefault(p["talent_id"], deque()).append(p["file"])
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
        elif kind in ("step_done", "desk_speech"):
            tid = p["talent_id"]
            message = self.active.pop(tid, None)
            if p.get("desk_raw_response"):
                if message is not None and message in self.messages:
                    self.messages.remove(message)
                self.generating.pop(tid, None)
                return
            if message is None:
                message = self.add(p.get("display_name") or tid, "")
            message.text = p["text"]
            files = self.voice_files.get(tid)
            if files:
                file = files.popleft()
                if any(item is message for item in self.messages):
                    self.voice_messages[file] = message
                if not files:
                    del self.voice_files[tid]
            if kind == "step_done":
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
        lines: list[str] = []
        active_range: tuple[int, int] | None = None
        active_line: int | None = None
        playing_message = self.voice_messages.get(self.playing_file)
        for message in self.messages:
            message_lines = message.lines(width)
            start = len(lines)
            lines.extend(message_lines)
            if message is playing_message:
                active_range = (start, len(lines))
                progress = self.play_progress
                if (len(message_lines) > height and progress and progress.char_total > 0
                        and progress.duration > 0 and progress.timestamp is not None):
                    elapsed = max(0.0, min(1.0, (time.monotonic() - progress.timestamp) / progress.duration))
                    fraction = (progress.char_offset + len(progress.text) * elapsed) / progress.char_total
                    active_line = start + _progress_line(message.name, message.text, width, fraction)
        self.top = _scroll_top(self.top, height, len(lines), self.follow, active_range, active_line)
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
        from studio.desk_session import create_session_engine

        self.ctx, self.args = ctx, args
        self.events: queue.Queue[UIEvent] = queue.Queue(maxsize=256)
        self.requests: queue.Queue[str | PauseRequest | None] = queue.Queue()
        self.replies: queue.Queue[str | None] = queue.Queue()
        self.stopping = threading.Event()
        self.cancel_voice = threading.Event()
        self.voice_lock = threading.Lock()
        self.voice: VoiceReader | None = None
        self.engine = create_session_engine(ctx)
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
        voice_stack: list[VoiceReader | None] = []
        voice_drain_failed = False
        try:
            if self.args.voice or self.args.voicevox_url is not None:
                from MultiRoleStudio import create_voice_reader

                voice = create_voice_reader(self.args, self.ctx)
                if voice:
                    from studio.voice import DEFAULT_BASE_URL, parse_voicevox_urls
                    from studio.voice_engines import expand_engine_spec

                    urls = parse_voicevox_urls(expand_engine_spec(self.args.voicevox_url, self.ctx.root, DEFAULT_BASE_URL))
                    self.events.put(EngineEvent("ui_voice_engines", {"engines": urls}))
                    voice.on_progress = self.events.put
                    voice.on_queued = lambda talent_id, file: self.events.put(
                        EngineEvent("ui_voice_queued", {"talent_id": talent_id, "file": file})
                    )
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
                web_search = effective_web_search_for_workflow(
                    self.ctx, getattr(self.args, "web_search", None)
                )
                gen = engine.run_turn(
                    text, stream=self.args.stream, no_user_context=self.args.no_user_context,
                    no_user_context_rag=self.args.no_user_context_rag, web_search=web_search,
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
                        if event.type == "desk_voice_enter" and (self.args.voice or self.args.voicevox_url is not None):
                            if voice:
                                voice.drain()
                            if event.payload["operation"] == "call":
                                voice_stack.append(voice)
                            elif voice:
                                voice.close()
                            voice = create_voice_reader(self.args, event.payload["context"])
                            if voice:
                                voice.on_progress = self.events.put
                                voice.on_queued = lambda talent_id, file: self.events.put(
                                    EngineEvent("ui_voice_queued", {"talent_id": talent_id, "file": file})
                                )
                                voice.begin_session(event.payload["session_id"])
                            with self.voice_lock:
                                self.voice = voice
                                if voice and self.cancel_voice.is_set():
                                    voice.cancel()
                        elif event.type == "desk_voice_exit" and voice_stack:
                            if voice:
                                voice.close()
                            voice = voice_stack.pop()
                            with self.voice_lock:
                                self.voice = voice
                        if voice:
                            voice.handle(event)
                        self.events.put(event)
                        if event.type in ("await_text", "await_choice"):
                            reply = self.replies.get()
                finally:
                    gen.close()
                if voice:
                    voice.mark_turn_end()
                self.ctx = engine.ctx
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
                    for saved in voice_stack:
                        if saved:
                            if self.cancel_voice.is_set():
                                saved.cancel()
                                saved.close(wait=False)
                            else:
                                saved.close(wait=not voice_drain_failed)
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


@dataclass(frozen=True)
class WorkflowInfo:
    name: str
    description: str
    roles: tuple[str, ...]


@dataclass(frozen=True)
class OrganizationMember:
    name: str
    voice: str
    model: str


@dataclass
class SessionSelector:
    organizations: list[str]
    workflows: list[str]
    index: int
    stage: str = "organization"
    org_id: str = ""
    member_info: dict[str, tuple[list[OrganizationMember], str | None]] = field(default_factory=dict)
    include_voice: bool = False
    workflow_info: dict[str, WorkflowInfo] = field(default_factory=dict)

    @classmethod
    def open(cls, ctx: SessionContext, *, include_voice: bool = False) -> SessionSelector:
        organizations = list_organizations(ctx.root)
        workflows = [""] + available_workflows_for_org(ctx.root, ctx.org_id)
        index = organizations.index(ctx.org_id) if ctx.org_id in organizations else 0
        member_info = {
            org_id: _organization_member_info(ctx, org_id, include_voice=include_voice)
            for org_id in organizations
        }
        workflow_info = _load_workflow_info(ctx, workflows[1:])
        return cls(
            organizations, workflows, index, member_info=member_info, include_voice=include_voice,
            workflow_info=workflow_info,
        )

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
            org_id = self.organizations[self.index]
            workflows = [""] + available_workflows_for_org(ctx.root, org_id)
            workflow_info = _load_workflow_info(ctx, workflows[1:])
            previous = (ctx.workflow_id or "") if org_id == ctx.org_id else ""
            self.org_id = org_id
            self.stage = "workflow"
            self.workflows = workflows
            self.workflow_info = workflow_info
            self.index = workflows.index(previous) if previous in workflows else 0
            return None
        return self.org_id, self.workflows[self.index] or None


def _load_workflow_info(ctx: SessionContext, workflow_ids: list[str]) -> dict[str, WorkflowInfo]:
    result = {}
    for workflow_id in workflow_ids:
        report = ValidationReport()
        workflow = load_workflow(workflow_id, ctx.root, report)
        if not isinstance(workflow, dict):
            continue
        slots = workflow.get("slots", {})
        if not isinstance(slots, dict):
            slots = {}
        roles = tuple(
            f"{slot_id}: {slot.get('description', slot_id)}"
            for slot_id, slot in slots.items()
            if isinstance(slot_id, str) and isinstance(slot, dict)
        )
        name = workflow.get("name")
        description = workflow.get("description")
        result[workflow_id] = WorkflowInfo(
            name=name if isinstance(name, str) else workflow_id,
            description=description if isinstance(description, str) else "",
            roles=roles,
        )
    return result


def _organization_member_info(
    ctx: SessionContext, org_id: str, *, include_voice: bool,
) -> tuple[list[OrganizationMember], str | None]:
    report = ValidationReport()
    org = load_organization_config(org_id, ctx.root, report)
    if not isinstance(org, dict):
        return [], "組織設定を読み込めません"
    mapping = load_model_mapping(org_id, ctx.root, report, ctx.mapping_profile)
    voices = load_voice_mapping(ctx.root, org_id) if include_voice else {}
    talent_ids = org.get("talent_ids") or []
    if not isinstance(talent_ids, list):
        return [], "メンバ設定を読み込めません"
    if not talent_ids:
        return [], "メンバなし"

    members = []
    for talent_id in talent_ids:
        if not isinstance(talent_id, str):
            continue
        talent = ctx.talents.get(talent_id, {})
        name = talent.get("name", talent_id) if isinstance(talent, dict) else talent_id
        if not isinstance(name, str):
            name = talent_id
        entry = mapping.get(talent_id, {})
        if not isinstance(entry, dict):
            entry = {}
        assistant = entry.get("assistant", "")
        model = entry.get("model", "")
        assistant = assistant if isinstance(assistant, str) else ""
        model = model if isinstance(model, str) else ""
        model_label = f"{assistant}/{model}" if assistant and model else assistant or model or "未設定"
        voice_label = ""
        if include_voice:
            voice = voices.get(talent_id)
            labels = entry_labels(voice) if isinstance(voice, dict) else []
            voice_label = " / ".join(labels) if labels else (
                f"話者 {voice['speaker']}" if isinstance(voice, dict) else "なし"
            )
        members.append(OrganizationMember(name, voice_label, model_label))
    return (members, None) if members else ([], "メンバ情報がありません")


def _format_member_table(
    members: list[OrganizationMember], *, include_voice: bool, width: int,
) -> list[str]:
    separator_width = 6 if include_voice else 3
    model_min_width = min(14, max(1, width - separator_width - 2))
    fixed_width = max(1, width - separator_width - model_min_width)
    name_natural = max([cell_width("メンバ"), *(cell_width(member.name) for member in members)])
    name_width = min(name_natural, fixed_width)
    voice_width = 0
    if include_voice:
        voice_natural = max([cell_width("声"), *(cell_width(member.voice) for member in members)])
        if name_natural + voice_natural <= fixed_width:
            name_width = name_natural
            voice_width = voice_natural
        else:
            voice_width = min(voice_natural, max(1, fixed_width // 2))
            name_width = min(name_natural, max(1, fixed_width - voice_width))
            voice_width = min(voice_natural, max(1, fixed_width - name_width))

    def pad_column(value: str, column_width: int) -> str:
        visible = wrap_cells(value, column_width)[0]
        return visible + " " * max(0, column_width - cell_width(visible))

    def row(name: str, voice: str, model: str) -> str:
        prefix = pad_column(name, name_width)
        if include_voice:
            prefix += " | " + pad_column(voice, voice_width)
        prefix += " | "
        return prefix + wrap_cells(model, max(1, width - cell_width(prefix)))[0]

    rows = [row("メンバ", "声", "モデル")]
    rows.extend(row(member.name, member.voice, member.model) for member in members)
    return rows


def effective_web_search_for_workflow(ctx: SessionContext, requested: bool | None) -> bool:
    if requested is not None:
        return requested
    return bool((ctx.workflow or {}).get("web_search_default", False))


@dataclass
class CallFrame:
    ctx: SessionContext
    session: TerminalSession
    transcript: CallTranscript = field(default_factory=CallTranscript)
    timeline: TerminalTimeline = field(default_factory=TerminalTimeline)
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


def timeline_colors(name_colors: tuple[int, ...]) -> tuple[int, ...]:
    return (name_colors[3], name_colors[0], name_colors[4]) if len(name_colors) >= 5 else ()


def speaking_attribute(heading_color: int) -> int:
    attr = heading_color | (curses.termattrs() & curses.A_BOLD)
    return attr or (curses.termattrs() & curses.A_REVERSE)


def draw(
    screen: curses.window, model: TerminalModel, size: Layout, text: str, cursor: int,
    heading_color: int = 0, name_colors: tuple[int, ...] = (), ctx: SessionContext | None = None,
    switch_stopping: bool = False,
) -> None:
    headings: dict[int, str] = {}
    names: dict[int, tuple[str, int]] = {}
    highlighted: set[int] = set()
    timeline_bars: dict[int, list[tuple[int, str, int]]] = {}
    if size.height < 10 or size.width < 39:
        lines = ["端末を広げてください（推奨 80桁 x 20行）", "/quit または Ctrl-Q で終了"]
        cursor_y, cursor_x = 0, 0
    else:
        title = "MultiRoleStudioCLI | F2/F3 切替 | F5/Ctrl-T 時間 | F6 再生 | Ctrl-Q"
        if model.closing:
            title = ("切替準備中" if switch_stopping else "終了準備中") + "（応答・音声再生の終了を待っています）"
        current = f" {ctx.org_id} / {ctx.workflow_id or '直接送信'}" if ctx else ""
        heading = "[タイムライン]" if model.show_timeline else "[会話]"
        lines = [title, heading + current + ("" if model.show_timeline or model.follow else " 過去を閲覧中 / End で追従")]
        headings[1] = heading
        if model.show_timeline:
            timeline_lines = model.timeline.render(size.width, time.monotonic(), model.timeline_viewport)
            model.timeline_top = min(model.timeline_top, max(0, len(timeline_lines) - size.conversation_height))
            visible_timeline = timeline_lines[model.timeline_top:model.timeline_top + size.conversation_height]
            conversation = [line.text for line in visible_timeline]
            colors = timeline_colors(name_colors)
            if colors:
                for offset, line in enumerate(visible_timeline):
                    timeline_bars[len(lines) + offset] = [
                        (x, text, colors[color_index]) for x, text, color_index in line.bars
                    ]
        else:
            conversation = model.visible(size.width, size.conversation_height)
        if not model.show_timeline:
            # 各メッセージ先頭行の「名前:」を初出順の色で上書きする
            first_lines: dict[int, str] = {}
            index = 0
            playing_message = model.voice_messages.get(model.playing_file)
            for message in model.messages:
                first_lines[index] = message.name
                count = len(message.lines(size.width))
                if playing_message is message:
                    for line in range(index, index + count):
                        if model.top <= line < model.top + len(conversation):
                            highlighted.add(len(lines) + line - model.top)
                index += count
            for offset in range(len(conversation)):
                name = first_lines.get(model.top + offset)
                if name_colors and name in model.speaker_order:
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
        hint = " /help /call /jump /return /quit /replay" if normal_prompt else ""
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
            if y in highlighted:
                attr = speaking_attribute(heading_color)
                if attr:
                    screen.addstr(y, 0, wrap_cells(lines[y], size.width)[0], attr)
            if heading_attr and y in headings:
                screen.addstr(y, 0, wrap_cells(headings[y], size.width)[0], heading_attr)
            if y in names:
                prefix, attr = names[y]
                screen.addstr(y, 0, wrap_cells(prefix, size.width)[0], attr | bold)
            for x, bar, attr in timeline_bars.get(y, []):
                screen.addstr(y, x, bar, attr | bold)
    if size.height:
        screen.move(min(cursor_y, size.height - 1), min(cursor_x, size.width - 1))
    screen.noutrefresh()
    curses.doupdate()


def draw_selector(screen: curses.window, selector: SessionSelector, size: Layout) -> None:
    if size.height < 6 or size.width < 39:
        lines = ["端末を広げてください", "Esc: 戻る / Ctrl-Q: 終了"]
        for y in range(size.height):
            screen.move(y, 0)
            screen.clrtoeol()
            if y < len(lines):
                screen.addstr(y, 0, wrap_cells(lines[y], size.width)[0])
    else:
        label = "組織" if selector.stage == "organization" else f"ワークフロー（{selector.org_id}）"
        choices = selector.choices
        left_width = max(15, min(28, size.width // 3))
        detail_x = left_width + 2
        detail_width = size.width - detail_x
        selected_org = (
            selector.organizations[selector.index]
            if selector.stage == "organization" and choices
            else selector.org_id
        )
        title = f"[{label}を選択 ({selector.index + 1}/{len(choices)})]" if choices else f"[{label}を選択]"
        instructions = "上下: 選択  Enter: 決定  Esc: 戻る"
        choice_lines = []
        if choices:
            visible_count = size.height - 2
            top = max(0, selector.index - visible_count + 1)
            choice_lines.extend(
                ("> " if index == selector.index else "  ")
                + (choice or "直接送信（全ロール）")
                for index, choice in enumerate(choices[top:top + visible_count], start=top)
            )
        else:
            choice_lines.append("選択できる組織がありません")

        if selector.stage == "organization":
            members, message = selector.member_info.get(selected_org, ([], None))
            detail_lines = (
                _format_member_table(members, include_voice=selector.include_voice, width=detail_width)
                if members
                else [message or "メンバ情報がありません"]
            )
        else:
            workflow_id = choices[selector.index] if choices else ""
            if not workflow_id:
                details = [
                    "ワークフロー情報",
                    "名前: 直接送信（全ロール）",
                    "説明: ワークフローを使わず組織の全メンバへ送信",
                ]
                roles = ()
            else:
                info = selector.workflow_info.get(workflow_id)
                details = [
                    "ワークフロー情報",
                    f"名前: {info.name if info else workflow_id}",
                    f"説明: {info.description if info and info.description else '（説明なし）'}",
                ]
                roles = info.roles if info else ()
            capacity = size.height - 2
            detail_lines = [
                line
                for detail in details
                for line in wrap_cells(detail, detail_width)
            ]
            role_lines = [
                line
                for detail in ("役割:", *(f"  {role}" for role in roles))
                for line in wrap_cells(detail, detail_width)
            ] if roles else []
            if role_lines and len(detail_lines) + len(role_lines) <= capacity:
                detail_lines.extend(role_lines)

        capacity = size.height - 2
        if len(detail_lines) > capacity:
            detail_lines = detail_lines[:capacity]
            if detail_lines:
                detail_lines[-1] = wrap_cells(detail_lines[-1], max(1, detail_width - 1))[0] + "…"

        for y in range(size.height):
            screen.move(y, 0)
            screen.clrtoeol()
            if y == 0:
                screen.addstr(y, 0, wrap_cells(title, size.width)[0])
            elif y == 1:
                screen.addstr(y, 0, wrap_cells(instructions, size.width)[0])
            elif y >= 2:
                row = y - 2
                if row < len(choice_lines):
                    screen.addstr(y, 0, wrap_cells(choice_lines[row], left_width)[0])
                screen.addstr(y, left_width, "|")
                if row < len(detail_lines):
                    screen.addstr(y, detail_x, detail_lines[row])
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
    model.timeline = frame.timeline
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
    pending_replay = False
    last_timeline_draw = 0.0

    def request_replay() -> None:
        nonlocal pending_replay
        if model.busy or model.awaiting or pending_context is not None or pending_return or pending_call is not None:
            model.add("通知", "回答処理と切替が完了してから再生してください")
        else:
            pending_replay = True
            model.add("通知", "読み上げの完了を待ってセッション再生を開きます")
            session.requests.put(PauseRequest())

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
        model.timeline = frame.timeline
        model.timeline_top = 0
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
                        elif event.type == "desk_jump":
                            if stack:
                                jump_id = uuid.uuid4().hex
                                if not log_call(stack[-1], {
                                    "type": "call_end", "call_kind": "interactive", "call_id": frame.call_id,
                                    "child_session_id": frame.session_id, "status": "jumped", "jump_id": jump_id,
                                }):
                                    session.stop()
                                    continue
                                frame.call_id = uuid.uuid4().hex
                                frame.call_logged = False
                                frame.jump_id = jump_id
                            ctx = session.engine.ctx
                            frame.ctx = ctx
                        elif event.type in ("step_done", "desk_speech") and not event.payload.get("desk_raw_response") and frame.transcript.turns:
                            frame.transcript.add(event.payload.get("display_name", event.payload["talent_id"]), event.payload["text"])
                        elif event.type == "step_error" and frame.transcript.turns:
                            frame.transcript.add("実行エラー", f"{event.payload['talent_id']}: {event.payload['error']}")
                        elif event.type == "ui_paused" and pending_replay and not model.failed:
                            from studio.terminal_replay import run_replay

                            pending_replay = False
                            try:
                                quit_requested = run_replay(
                                    screen, ctx.root, args.reserve_lines, heading_color, name_colors,
                                    args.voicevox_url,
                                )
                            except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
                                model.add("エラー", f"セッションを再生できません: {exc}")
                            else:
                                if quit_requested:
                                    model.closing = True
                                    session.stop(interrupt_voice=True)
                            screen.redrawwin()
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
                            model.timeline = frame.timeline
                            model.timeline_top = 0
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
                        model.timeline = frame.timeline
                        model.timeline_top = 0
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
                now = time.monotonic()
                if model.show_timeline and now - last_timeline_draw >= 1:
                    dirty = True
                if not model.show_timeline and model.follow and model.play_progress and now - last_timeline_draw >= 0.25:
                    dirty = True
                if dirty or current_size != previous_size:
                    if selector:
                        draw_selector(screen, selector, current_size)
                    elif call_form and call_form.stage != "topic":
                        draw_call_form(screen, call_form, current_size)
                    else:
                        draw(screen, model, current_size, text, cursor, heading_color, name_colors, ctx, switch_stopping)
                        last_timeline_draw = now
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
                    pending_replay = False
                    selector = None
                    call_form = None
                    switch_stopping = False
                    model.closing = True
                    session.stop(interrupt_voice=True)
                elif key in (curses.KEY_F5, "\x14") and selector is None and call_form is None:
                    model.show_timeline = not model.show_timeline
                elif pending_replay:
                    continue
                elif model.show_timeline and selector is None and call_form is None and model.timeline_viewport.handle(
                    key, model.timeline.elapsed(time.monotonic())
                ):
                    pass
                elif key == curses.KEY_F6 and selector is None and call_form is None and not model.closing:
                    request_replay()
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
                        try:
                            selection = selector.choose(ctx)
                        except (OSError, ValueError) as exc:
                            model.add("エラー", f"選択肢を読み込めません: {exc}")
                        else:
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
                            selector = SessionSelector.open(ctx, include_voice=args.voice)
                            selector_operation = "select"
                        except (OSError, ValueError) as exc:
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
                    elif submitted.split(maxsplit=1)[:1] == ["/replay"]:
                        if submitted != "/replay":
                            model.add("通知", "使い方: /replay（セッションは一覧から選択します）")
                        else:
                            request_replay()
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
                                        selector = SessionSelector.open(ctx, include_voice=args.voice)
                                        selector_operation = operation
                                    except (OSError, ValueError) as exc:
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
                                selector = SessionSelector.open(ctx, include_voice=args.voice)
                                selector_operation = "select"
                            except (OSError, ValueError) as exc:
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
                    if model.show_timeline:
                        model.timeline_top = max(0, model.timeline_top + delta)
                    else:
                        model.scroll(delta, current_size.width, current_size.conversation_height)
                elif key == curses.KEY_END:
                    if model.show_timeline:
                        model.timeline_top = len(model.timeline.lines(current_size.width, time.monotonic()))
                    else:
                        model.follow = True
                elif key == curses.KEY_HOME:
                    if model.show_timeline:
                        model.timeline_top = 0
                    else:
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
