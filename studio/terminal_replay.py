"""Playback of recorded terminal sessions using saved or regenerated audio."""

from __future__ import annotations

import curses
import io
import math
import re
import subprocess
import tempfile
import threading
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from studio.session_report import (
    DIRECT_WORKFLOW_LABEL,
    read_jsonl,
    session_dropdown_choices,
    session_filter_options,
    session_log_path,
)
from studio.voice import DEFAULT_BASE_URL, VoiceReader, _find_player, parse_voicevox_urls
from studio.voice_engines import EngineConfigError, expand_engine_spec
from studio.voice_regen import missing_audio_files, regenerate_audio
from studio.voice_timeline import (
    TIMELINE_FILE, RegenerationTimeline, _INTERNAL_CALL_SUMMARY, jump_utterance, playback_model, replay_audio_dir,
    replay_audio_file, replay_data, skip_silence,
)

if TYPE_CHECKING:
    from studio.terminal_ui import TerminalTimeline, TimelineLine, TimelineViewport


@dataclass(frozen=True)
class ReplayPlay:
    start: float
    end: float
    file: str
    offset: float = 0.0
    label: str = ""


@dataclass(frozen=True)
class ReplayText:
    time: float
    name: str
    text: str
    file: str = ""


@dataclass(frozen=True)
class ReplaySpan:
    lane: str
    label: str
    start: float
    end: float


@dataclass
class ReplayPlan:
    session_id: str
    title: str
    audio_dir: Path
    texts: list[ReplayText]
    spans: list[ReplaySpan]
    plays: list[ReplayPlay]
    engines: list[str]
    warnings: list[str]
    total: float
    timed: bool
    names: dict[str, str]
    voice_names: dict[str, str] = field(default_factory=dict)
    playback: dict[str, Any] = field(default_factory=dict)
    durations: dict[str, float] = field(default_factory=dict)
    chunks: dict[str, list[tuple[float, float]]] = field(default_factory=dict)

    def jump(self, position: float, direction: int) -> float:
        model = self.playback or playback_model([
            {"kind": "speaker_play", "t": play.start, "end": play.end, "file": play.file}
            for play in self.plays
        ])
        return jump_utterance(model, position, direction)


def _number(value: Any, default: float = 0.0) -> float:
    if isinstance(value, (int, float)) and math.isfinite(value):
        return float(value)
    return default


def _audio_path(audio_dir: Path, filename: str) -> Path:
    return replay_audio_file(audio_dir, filename).resolve()


def _transcript(records: list[dict[str, Any]], names: dict[str, str]) -> list[ReplayText]:
    texts = []
    for record in records:
        if record.get("type") == "user_input":
            text = str(record.get("text") or "")
            attachments = record.get("attachments") or []
            if attachments:
                text += "\n添付: " + ", ".join(map(str, attachments))
            texts.append(ReplayText(0.0, "あなた", text))
        elif record.get("type") == "step":
            tid = str(record.get("talent_id") or "?")
            texts.append(ReplayText(0.0, str(names.get(tid) or tid), str(record.get("text") or "")))
    return texts


def load_replay(root: Path, session_id: str) -> ReplayPlan:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", session_id):
        raise ValueError("セッションIDが不正です")
    log_path = session_log_path(root, session_id)
    if not log_path.is_file():
        raise FileNotFoundError(f"セッション記録がありません: {session_id}")
    records = read_jsonl(log_path)
    meta = next((r for r in records if r.get("type") == "session_meta"), {})
    names = dict(meta.get("talents") or {})
    names["user"] = "あなた"
    audio_root = (Path(root) / "sessions" / "audio").resolve()
    audio_dir = audio_root / session_id
    if not audio_dir.resolve().is_relative_to(audio_root):
        raise ValueError("音声ディレクトリがセッション外を指しています")
    timeline = audio_dir / TIMELINE_FILE
    if timeline.is_file() and timeline.resolve().parent != audio_dir.resolve():
        raise ValueError("タイムラインがセッション外を指しています")
    recorded_events = read_jsonl(timeline) if timeline.is_file() else []
    if recorded_events or not timeline.exists():
        for event in recorded_events:
            filename = event.get("file")
            if filename:
                if not isinstance(filename, str):
                    raise ValueError("音声ファイル名が不正です")
                _audio_path(audio_dir, filename)
        data = replay_data(root, session_id, allow_unrecorded=True)
        audio_dir = replay_audio_dir(root, session_id, data)
        events = data["events"]
        warnings = list(data["warnings"])
        timed = True
    else:
        events = []
        warnings = ["タイミング記録がないため会話を一括表示します。音声とタイムラインは再生できません。"]
        timed = False

    users = [r for r in records if r.get("type") == "user_input"]
    steps = [record for record in records if record.get("type") == "step"]
    if not timed:
        title = f"{meta.get('organization') or '?'} / {meta.get('workflow') or DIRECT_WORKFLOW_LABEL}"
        return ReplayPlan(session_id, title, audio_dir, _transcript(records, names),
                          [], [], [], warnings, 0.0, False, names)
    texts: list[ReplayText] = []
    voice_names: dict[str, str] = {}
    step_texts: dict[str, list[tuple[float, Any, int]]] = {}
    used_users: set[int] = {
        index for index, record in enumerate(users)
        if meta.get("organization") == "assistant_desk"
        and str(record.get("text") or "").startswith(_INTERNAL_CALL_SUMMARY)
    }
    used_steps: set[int] = set()
    starts: dict[str, list[tuple[float, str]]] = {}
    spans: list[ReplaySpan] = []
    engines: list[str] = []
    voice_history: dict[str, list[tuple[float, str]]] = {}
    for event in events:
        if event.get("kind") == "step_done" and event.get("talent_id"):
            tid = str(event["talent_id"])
            voice_history.setdefault(tid, []).append(
                (_number(event.get("t")), str(event.get("name") or tid))
            )
    for history in voice_history.values():
        history.sort(key=lambda item: item[0])

    def voice_name(tid: str, stamp: float) -> str:
        history = voice_history.get(tid, [])
        return next((name for when, name in reversed(history) if when <= stamp),
                    str(names.get("user") or "あなた") if tid == "user" else tid)

    horizon = max((max(_number(e.get("t")), _number(e.get("end"))) for e in events), default=0.0)
    for event_index, event in enumerate(events):
        kind = event.get("kind")
        stamp = max(0.0, _number(event.get("t")))
        tid = str(event.get("talent_id") or "")
        name = str(event.get("name") or names.get(tid) or tid)
        if kind == "utterance_text" and tid == "user":
            match = re.fullmatch(r"u(\d+)_user\.wav", str(event.get("file") or ""))
            index = int(match.group(1)) - 1 if match else -1
            if 0 <= index < len(users) and index not in used_users:
                record = users[index]
                text = str(record.get("text") or "")
                attachments = record.get("attachments") or []
                if attachments:
                    text += "\n添付: " + ", ".join(map(str, attachments))
                texts.append(ReplayText(stamp, "あなた", text, str(event.get("file") or "")))
                used_users.add(index)
        elif kind == "utterance_text" and event.get("call_session_id"):
            texts.append(ReplayText(stamp, voice_name(tid, stamp), str(event.get("text") or ""),
                                    str(event.get("file") or "")))
        elif kind == "step_start":
            starts.setdefault(tid, []).append((stamp, name))
        elif kind == "step_done":
            elapsed = _number(event.get("elapsed"))
            recorded_start, recorded_name = starts.get(tid, []).pop(0) if starts.get(tid) else (stamp, tid)
            name = str(event.get("name") or recorded_name)
            voice_names[tid] = str(event.get("name") or tid)
            start = max(0.0, stamp - elapsed) if elapsed > 0 else recorded_start
            if not event.get("synthetic"):
                spans.append(ReplaySpan("LLM回答", name, start, stamp))
            event_turn = event.get("turn")
            index = data["step_matches"].get(event_index)
            if index is not None:
                used_steps.add(index)
                texts.append(ReplayText(stamp, name, str(records[index].get("text") or "")))
                step_texts.setdefault(tid, []).append((stamp, event_turn, len(texts) - 1))
        elif kind == "synth":
            engine = str(event.get("engine") or "")
            if engine not in engines:
                engines.append(engine)
            filename = str(event.get("file") or "")
            talent = filename.split("::")[-1].removesuffix(".wav").partition("_")[2]
            spans.append(ReplaySpan(engine, voice_name(talent, stamp), stamp, _number(event.get("end"), stamp)))

    if len(used_users) != len(users) or len(used_steps) != len(steps):
        called_texts = [text for text in texts if "::" in text.file]
        texts = [*_transcript(records, names), *called_texts]
        warnings.append(
            "会話と時刻を対応できないため会話を一括表示し、再生中の回答は強調できません。"
            "音声・タイムラインは記録に沿って再生します。"
        )
    else:
        for event in events:
            if event.get("kind") != "utterance_text" or event.get("text_only") or event.get("talent_id") == "user":
                continue
            tid, file = str(event.get("talent_id") or ""), event.get("file")
            if not isinstance(file, str):
                continue
            stamp, turn = _number(event.get("t")), event.get("turn")
            matches = [
                (when, index) for when, event_turn, index in step_texts.get(tid, [])
                if when <= stamp and (not isinstance(turn, int) or turn == event_turn) and not texts[index].file
            ]
            if matches:
                latest = max(when for when, _ in matches)
                indexes = [index for when, index in matches if when == latest]
                if len(indexes) == 1:
                    texts[indexes[0]] = replace(texts[indexes[0]], file=file)
    playback = data["playback"]
    plays = [
        ReplayPlay(
            play["start"], play["end"], play["file"], play["offset"],
            voice_name(play["file"].split("::")[-1].removesuffix(".wav").partition("_")[2], play["start"]),
        )
        for play in playback["plays"]
    ]
    for play in plays:
        _audio_path(audio_dir, play.file)
    for event in events:
        if event.get("kind") == "utterance_text" and not event.get("text_only"):
            filename = event.get("file")
            if isinstance(filename, str) and not _audio_path(audio_dir, filename).is_file():
                warning = f"音声がありません: {filename}"
                if warning not in warnings:
                    warnings.append(warning)
    total = max(horizon, max((p.end for p in plays), default=0.0))
    title = f"{meta.get('organization') or '?'} / {meta.get('workflow') or DIRECT_WORKFLOW_LABEL}"
    durations: dict[str, float] = {}
    chunks: dict[str, list[tuple[float, float]]] = {}
    for event in events:
        file = event.get("file")
        if event.get("kind") != "utterance" or not isinstance(file, str):
            continue
        durations[file] = _number(event.get("duration"))
        raw_parts = event.get("chunks")
        if isinstance(raw_parts, list):
            parts = [
                (_number(part[0]), _number(part[1]))
                for part in raw_parts if isinstance(part, list) and len(part) == 2
            ]
            if len(parts) == len(raw_parts) and all(chars > 0 and seconds > 0 for chars, seconds in parts):
                chunks[file] = parts
    return ReplayPlan(session_id, title, audio_dir, sorted(texts, key=lambda text: text.time),
                      spans, plays, engines, warnings, total, timed, names, voice_names, playback, durations, chunks)


def _replay_progress(plan: ReplayPlan, play: ReplayPlay, position: float) -> float | None:
    duration = plan.durations.get(play.file, 0.0)
    if duration <= 0:
        duration = max((p.offset + p.end - p.start for p in plan.plays if p.file == play.file), default=0.0)
    if duration <= 0:
        return None
    elapsed = max(0.0, min(duration, play.offset + position - play.start))
    parts = plan.chunks.get(play.file, [])
    if not parts:
        return elapsed / duration
    total_chars = sum(chars for chars, _ in parts)
    scale = duration / sum(seconds for _, seconds in parts)
    chars = 0.0
    for count, seconds in parts:
        span = seconds * scale
        if elapsed < span:
            return (chars + count * elapsed / span) / total_chars
        chars += count
        elapsed -= span
    return 1.0


def _clip(path: Path, start: float, duration: float) -> bytes:
    out = io.BytesIO()
    with wave.open(str(path), "rb") as source:
        first = max(0, int(start * source.getframerate()))
        if first >= source.getnframes():
            raise ValueError(f"音声の再生位置が範囲外です: {path.name}")
        source.setpos(first)
        frames = source.readframes(max(1, math.ceil(duration * source.getframerate())))
        with wave.open(out, "wb") as target:
            target.setparams(source.getparams())
            target.writeframes(frames)
    return out.getvalue()


class LocalAudio:
    def __init__(self, plan: ReplayPlan) -> None:
        self.plan = plan
        self.player = _find_player()
        self.running: dict[int, tuple[subprocess.Popen[bytes], Path]] = {}
        self.started: set[int] = set()
        self.warnings: list[str] = []
        if self.player is None and plan.plays:
            self.warnings.append("音声プレーヤーが見つかりません。無音で再生します。")

    def stop(self) -> None:
        for process, path in self.running.values():
            VoiceReader._stop_player(process)
            path.unlink(missing_ok=True)
        self.running.clear()
        self.started.clear()

    def sync(self, position: float, playing: bool) -> None:
        for index, (process, path) in list(self.running.items()):
            result = process.poll()
            play = self.plan.plays[index]
            if result is not None or not playing or not (play.start <= position < play.end):
                if result is None:
                    VoiceReader._stop_player(process)
                elif result:
                    self.warnings.append(f"音声再生に失敗しました: {play.file} (終了コード {result})")
                path.unlink(missing_ok=True)
                del self.running[index]
        if not playing or self.player is None:
            return
        for index, play in enumerate(self.plan.plays):
            if index in self.started or not (play.start <= position < play.end):
                continue
            self.started.add(index)
            path = _audio_path(self.plan.audio_dir, play.file)
            if not path.is_file():
                warning = f"音声がありません: {play.file}"
                if warning not in self.warnings and warning not in self.plan.warnings:
                    self.warnings.append(warning)
                continue
            temporary: Path | None = None
            try:
                content = _clip(path, play.offset + position - play.start, play.end - position)
                with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as handle:
                    temporary = Path(handle.name)
                    handle.write(content)
                process = subprocess.Popen(
                    [*self.player, str(temporary)], stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                self.running[index] = (process, temporary)
            except (OSError, EOFError, ValueError, wave.Error) as exc:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
                self.warnings.append(f"音声を再生できません: {play.file}: {exc}")


def _draw_lines(
    screen: curses.window, lines: list[str], reserved: int,
    overlays: dict[int, list[tuple[int, str, int]]] | None = None,
) -> None:
    from studio.terminal_ui import wrap_cells

    rows, columns = screen.getmaxyx()
    height, width = max(0, rows - reserved), max(1, columns - 1)
    for y in range(height):
        screen.move(y, 0)
        screen.clrtoeol()
        if y < len(lines):
            screen.addstr(y, 0, wrap_cells(lines[y], width)[0])
            for x, text, attr in (overlays or {}).get(y, []):
                if attr:
                    screen.addstr(y, x, text, attr)
    if height:
        screen.move(0, 0)
    screen.noutrefresh()
    curses.doupdate()


def _key(screen: curses.window) -> str | int | None:
    try:
        return screen.get_wch()
    except curses.error:
        return None
    except KeyboardInterrupt:
        return "\x11"


def select_replay(
    screen: curses.window, root: Path, reserved: int, voicevox_url: str | None = None,
) -> tuple[str | None, bool, bool]:
    organizations, _ = session_filter_options(root)
    stage = "organization"
    organization = workflow = ""
    index = 0
    while True:
        if stage == "organization":
            choices = [("すべての組織", "")] + [(name, name) for name in organizations]
            title = "組織で絞り込み"
        elif stage == "workflow":
            _, workflows = session_filter_options(root, organization=organization)
            choices = [("すべてのワークフロー", "")] + [(name, name) for name in workflows]
            title = "ワークフローで絞り込み"
        else:
            choices = session_dropdown_choices(root, organization=organization, workflow=workflow)
            title = "再生するセッション"
        index = max(0, min(index, len(choices) - 1))
        height = max(1, screen.getmaxyx()[0] - reserved)
        lines = [f"[{title}]", "上下/PgUp/PgDn: 選択  Enter: 決定  Esc: 戻る  Ctrl-Q: 終了"]
        if stage == "session":
            lines.append("R: 音声を作り直して再生（既存音声を上書き）")
            lines.append("C: 読みを点検・候補を確認")
        count = max(1, height - len(lines) - 1)
        top = max(0, index - count + 1)
        lines.extend(("> " if i == index else "  ") + label for i, (label, _) in enumerate(choices[top:top + count], top))
        if not choices:
            lines.append("該当するセッションがありません")
        _draw_lines(screen, lines, reserved)
        key = _key(screen)
        if key in ("\x11", "\x03"):
            return None, True, False
        if key == "\x1b":
            if stage == "organization":
                return None, False, False
            stage = "organization" if stage == "workflow" else "workflow"
            index = 0
        elif key in (curses.KEY_UP, curses.KEY_DOWN, curses.KEY_PPAGE, curses.KEY_NPAGE, "\x10", "\x0e"):
            delta = {
                curses.KEY_UP: -1, curses.KEY_DOWN: 1,
                curses.KEY_PPAGE: -count, curses.KEY_NPAGE: count,
                "\x10": -count, "\x0e": count,
            }[key]
            index = max(0, min(len(choices) - 1, index + delta))
        elif key in ("\n", "\r", curses.KEY_ENTER) and choices:
            value = choices[index][1]
            if stage == "organization":
                organization, stage, index = value, "workflow", 0
            elif stage == "workflow":
                workflow, stage, index = value, "session", 0
            else:
                return value, False, False
        elif key in ("r", "R") and stage == "session" and choices:
            return choices[index][1], False, True
        elif key in ("c", "C") and stage == "session" and choices:
            from studio.terminal_voice_check import show_voice_check

            if show_voice_check(screen, root, choices[index][1], reserved, voicevox_url):
                return None, True, False


def _timeline_render(
    plan: ReplayPlan, position: float, width: int, viewport: TimelineViewport | None = None,
) -> list[TimelineLine]:
    from studio.terminal_ui import PLAYBACK_JOIN_GAP, TerminalTimeline, TimelineSpan

    timeline = TerminalTimeline()
    timeline.started = 0.0
    timeline.engines = {engine: index + 1 for index, engine in enumerate(plan.engines)}
    for index, span in enumerate(plan.spans):
        if span.start <= position:
            lane = span.lane if span.lane == "LLM回答" else f"合成{timeline.engines[span.lane]}"
            item = TimelineSpan(lane, span.label, span.start, span.end if span.end <= position else None)
            timeline.spans.append(item)
            if item.end is None:
                timeline.active[f"span:{index}"] = item
    previous_file = ""
    previous_end = 0.0
    previous_span: TimelineSpan | None = None
    for index, play in enumerate(plan.plays):
        if play.start <= position:
            talent = play.file.removesuffix(".wav").partition("_")[2]
            same_file = play.file == previous_file
            end = play.end if play.end <= position else None
            if same_file and previous_span is not None and 0 <= play.start - previous_end <= PLAYBACK_JOIN_GAP:
                previous_span.end = end
                item = previous_span
            else:
                label = str(play.label or plan.voice_names.get(talent) or talent) if not same_file else ""
                item = TimelineSpan("再生", label, play.start, end)
                timeline.spans.append(item)
            if end is None:
                timeline.active[f"play:{index}"] = item
            previous_file, previous_end, previous_span = play.file, play.end, item
    return timeline.render(width, position, viewport, extend_to_now=viewport is not None)


def _regeneration_timeline(
    progress: RegenerationTimeline, engines: list[str], names: dict[str, str],
) -> TerminalTimeline:
    from studio.terminal_ui import TerminalTimeline

    timeline = TerminalTimeline()
    timeline.started = progress.started
    timeline.engines = {engine: index + 1 for index, engine in enumerate(dict.fromkeys(engines))}
    events = progress.snapshot()
    finished = {event["job"]: event for event in events if event["kind"] == "synth"}
    for event in events:
        if event["kind"] != "synth_start":
            continue
        engine = event["engine"]
        if engine not in timeline.engines:
            timeline.engines[engine] = len(timeline.engines) + 1
        tid = event["file"].split("::")[-1].removesuffix(".wav").partition("_")[2]
        lane = f"合成{timeline.engines[engine]}"
        key = str(event["job"])
        timeline.start(key, lane, names.get(tid, tid), progress.started + event["t"])
        if event["job"] in finished:
            timeline.stop(key, progress.started + finished[event["job"]]["end"])
    return timeline


def show_replay(
    screen: curses.window, plan: ReplayPlan, reserved: int,
    heading_color: int = 0, name_colors: tuple[int, ...] = (),
) -> bool:
    from studio.terminal_ui import TimelineViewport, _progress_line, _scroll_top, speaking_attribute, timeline_colors, wrap_cells

    position = 0.0
    playing = plan.timed and plan.total > 0
    continuous = True
    playback = plan.playback or playback_model([
        {"kind": "speaker_play", "t": play.start, "end": play.end, "file": play.file}
        for play in plan.plays
    ])
    timeline = False
    viewport = TimelineViewport()
    top = 0
    follow = True
    last = time.monotonic()
    audio = LocalAudio(plan)
    try:
        while True:
            now = time.monotonic()
            if playing:
                position = min(plan.total, position + now - last)
                if continuous:
                    position = skip_silence(playback, position, plan.total)
                if position >= plan.total:
                    playing = False
            last = now
            audio.sync(position, playing)
            rows, columns = screen.getmaxyx()
            height, width = max(1, rows - reserved), max(1, columns - 1)
            body_height = max(1, height - 4)
            small = height < 10 or width < 39
            body_overlays: dict[int, list[tuple[int, str, int]]] = {}
            active_text_ranges: list[tuple[int, int, int | None]] = []
            if small:
                body = []
            elif timeline:
                rendered = _timeline_render(plan, position, width, viewport)
                body = [line.text for line in rendered]
                colors = timeline_colors(name_colors)
                if colors:
                    bold = curses.termattrs() & curses.A_BOLD
                    for index, line in enumerate(rendered):
                        body_overlays[index] = [(x, text, colors[color] | bold) for x, text, color in line.bars]
            else:
                body = []
                speaker_order: dict[str, int] = {}
                playing_plays = {plan.plays[index].file: plan.plays[index] for index in audio.running}
                bold = curses.termattrs() & curses.A_BOLD
                for text in plan.texts:
                    if text.time <= position:
                        speaker_order.setdefault(text.name, len(speaker_order))
                        wrapped = wrap_cells(f"{text.name}: {text.text}", width)
                        start = len(body)
                        body.extend(wrapped)
                        if text.file and text.file in playing_plays:
                            progress = (_replay_progress(plan, playing_plays[text.file], position)
                                        if len(wrapped) > body_height else None)
                            line = None if progress is None else start + _progress_line(text.name, text.text, width, progress)
                            active_text_ranges.append((start, len(body), line))
                            attr = speaking_attribute(heading_color)
                            for offset, line in enumerate(wrapped):
                                body_overlays.setdefault(start + offset, []).append((0, line, attr))
                        if name_colors:
                            attr = name_colors[speaker_order[text.name] % len(name_colors)] | bold
                            prefix = wrap_cells(f"{text.name}:", width)[0]
                            body_overlays.setdefault(start, []).append((0, prefix, attr))
                        body.append("")
            warnings = plan.warnings + audio.warnings
            for warning in warnings:
                body.extend(wrap_cells(f"通知: {warning}", width))
            max_top = max(0, len(body) - body_height)
            active = active_text_ranges[0] if not timeline and active_text_ranges else None
            active_range = active[:2] if active else None
            top = _scroll_top(top, body_height, len(body), follow, active_range, active[2] if active else None)
            if small:
                lines = ["端末を広げてください（推奨 80桁 x 20行）", "Esc: 戻る / Ctrl-Q: 終了"]
            else:
                lines = [
                    f"[セッション再生] {plan.session_id} / {plan.title}",
                    f"{'再生中' if playing else '停止中'} {position:.1f}/{plan.total:.1f}秒 | "
                    f"{'連続' if continuous else '実時間'} | {'時間' if timeline else '会話'}",
                    "Space:再生/停止 ←/→:前/次 M:方式 F5:時間 Esc:戻る Ctrl-Q:終了",
                ]
                lines.extend(body[top:top + body_height])
            overlays = {
                index - top + 3: values
                for index, values in body_overlays.items() if top <= index < top + body_height
            }
            if heading_color and not small:
                overlays[0] = [(0, "[セッション再生]", heading_color | (curses.termattrs() & curses.A_BOLD))]
            _draw_lines(screen, lines, reserved, overlays)
            key = _key(screen)
            if key in ("\x11", "\x03"):
                return True
            if key == "\x1b":
                return False
            if key == " " and plan.timed:
                playing = not playing
                if playing and position >= plan.total:
                    position = 0.0
                audio.stop()
            elif key in (curses.KEY_LEFT, curses.KEY_RIGHT) and plan.timed:
                audio.stop()
                position = plan.jump(position, -1 if key == curses.KEY_LEFT else 1)
                follow = True
            elif key in ("m", "M") and plan.timed:
                continuous = not continuous
            elif key in (curses.KEY_F5, "\x14"):
                timeline = not timeline
                top, follow = 0, True
            elif timeline and viewport.handle(key, position):
                pass
            elif key in (curses.KEY_UP, curses.KEY_DOWN, curses.KEY_PPAGE, curses.KEY_NPAGE, "\x10", "\x0e"):
                delta = {
                    curses.KEY_UP: -1, curses.KEY_DOWN: 1,
                    curses.KEY_PPAGE: -body_height, curses.KEY_NPAGE: body_height,
                    "\x10": -body_height, "\x0e": body_height,
                }[key]
                top = max(0, min(max_top, top + delta))
                follow = top == max_top
            elif key == curses.KEY_END:
                follow = True
            elif key == curses.KEY_HOME:
                top, follow = 0, False
    finally:
        audio.stop()


def run_replay(
    screen: curses.window, root: Path, reserved: int,
    heading_color: int = 0, name_colors: tuple[int, ...] = (),
    voicevox_url: str | None = None,
) -> bool:
    session_id, quit_requested, force = select_replay(screen, root, reserved, voicevox_url)
    if quit_requested or session_id is None:
        return quit_requested
    plan = load_replay(root, session_id)
    if force and not plan.timed:
        plan.warnings.append("タイミング記録がないため音声を作り直せません。")
    if plan.timed and (force or missing_audio_files(root, session_id, allow_unrecorded=True)):
        try:
            urls = parse_voicevox_urls(expand_engine_spec(voicevox_url, root, DEFAULT_BASE_URL))
        except EngineConfigError as exc:
            plan.warnings.insert(0, f"音声の生成設定が不正です: {exc}")
        else:
            from studio.terminal_ui import TimelineViewport, timeline_colors

            cancel = threading.Event()
            cancelled = False
            progress = RegenerationTimeline()
            viewport = TimelineViewport()
            top = 0
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(
                    regenerate_audio, root, session_id, urls=urls, force=force, cancel=cancel,
                    progress=progress, allow_unrecorded=True,
                )
                try:
                    while not future.done():
                        status = (
                            "中止を受け付けました。送信済みの音声合成が終わるのを待ちます"
                            if cancelled else
                            ("音声を作り直しています。" if force else "不足している音声を生成しています。")
                            + "Esc: 中止  Ctrl-Q: 終了"
                        )
                        rows, columns = screen.getmaxyx()
                        height, width = max(1, rows - reserved), max(1, columns - 1)
                        timeline = _regeneration_timeline(progress, urls, plan.names)
                        now = time.monotonic()
                        rendered = timeline.render(width, now, viewport, extend_to_now=True, synth_only=True)
                        body_height = max(1, height - 2)
                        top = min(top, max(0, len(rendered) - body_height))
                        lines = ["[音声生成タイムライン]", status] + [
                            line.text for line in rendered[top:top + body_height]
                        ]
                        overlays: dict[int, list[tuple[int, str, int]]] = {}
                        colors = timeline_colors(name_colors)
                        if colors:
                            bold = curses.termattrs() & curses.A_BOLD
                            for index, line in enumerate(rendered[top:top + body_height], 2):
                                overlays[index] = [(x, text, colors[color] | bold) for x, text, color in line.bars]
                        _draw_lines(screen, lines, reserved, overlays)
                        key = _key(screen)
                        if key in ("\x1b", "\x11", "\x03"):
                            cancelled = True
                            quit_requested = quit_requested or key in ("\x11", "\x03")
                            cancel.set()
                        elif key is not None and viewport.handle(key, max(0.0, now - progress.started)):
                            pass
                        elif key in (curses.KEY_UP, curses.KEY_DOWN, curses.KEY_PPAGE, curses.KEY_NPAGE, "\x10", "\x0e"):
                            delta = {curses.KEY_UP: -1, curses.KEY_DOWN: 1,
                                     curses.KEY_PPAGE: -body_height, curses.KEY_NPAGE: body_height,
                                     "\x10": -body_height, "\x0e": body_height}[key]
                            top = max(0, min(max(0, len(rendered) - body_height), top + delta))
                    result = future.result()
                finally:
                    if not future.done():
                        cancel.set()
            if cancelled:
                if result.log_error:
                    while True:
                        _draw_lines(screen, [result.log_error, "Enter / Esc: 戻る  Ctrl-Q: 終了"], reserved)
                        key = _key(screen)
                        if key in ("\x11", "\x03"):
                            return True
                        if key in ("\n", "\r", curses.KEY_ENTER, "\x1b"):
                            break
                return quit_requested
            plan = load_replay(root, session_id)
            plan.warnings.insert(0, result.message)
    return show_replay(screen, plan, reserved, heading_color, name_colors)
