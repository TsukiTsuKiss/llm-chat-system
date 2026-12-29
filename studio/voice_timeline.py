"""読み上げの実時間ログ（timeline.jsonl）と、そこから作る再生用 HTML（design.md §7.9.1）。

使い方: python -m studio.voice_timeline [セッション ID]（省略時は最新）→ sessions/audio/<id>/replay.html
"""

from __future__ import annotations

import argparse
import json
import math
import re
import secrets
import sys
import threading
import time
from html import escape
from pathlib import Path
from typing import Any

TIMELINE_FILE = "timeline.jsonl"
REPLAY_FILE = "replay.html"
_TEMPLATE = Path(__file__).with_name("voice_replay.html")
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
RECONSTRUCTED_AUDIO_DIR = "reconstructed"
_INTERNAL_CALL_SUMMARY = "呼び出し先からの結果を、利用者の依頼に沿って整理してください。\n\n"


def replay_audio_dir(root: Path, session_id: str, data: dict[str, Any]) -> Path:
    audio_root = (Path(root) / "sessions" / "audio").resolve()
    session_dir = audio_root / session_id
    directory = session_dir / data.get("audio_subdir", "")
    if not session_dir.resolve().is_relative_to(audio_root) or not directory.resolve().is_relative_to(session_dir.resolve()):
        raise ValueError("音声ディレクトリがセッション外を指しています")
    return directory


def replay_audio_file(directory: Path, filename: str) -> Path:
    if "::" in filename:
        session_id, filename = filename.split("::", 1)
        if not _SESSION_ID_RE.fullmatch(session_id):
            raise ValueError("呼び出し先のセッションIDが不正です")
        reconstructed = directory.name == RECONSTRUCTED_AUDIO_DIR and directory.parent.parent.name == "audio"
        session_dir = directory.parent if reconstructed else directory
        audio_root = session_dir.parent.resolve()
        directory = audio_root / session_id
        if directory.resolve().parent != audio_root:
            raise ValueError(f"呼び出し先の音声ディレクトリがセッション外を指しています: {session_id}")
    if not filename or Path(filename).name != filename or not filename.endswith(".wav"):
        raise ValueError(f"不正な音声ファイル名: {filename!r}")
    path = directory / filename
    if path.resolve().parent != directory.resolve():
        raise ValueError(f"音声ファイルがセッション外を指しています: {filename}")
    return path


def _call_timeline_events(
    root: Path, session_id: str, events: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, str], list[str]]:
    from studio.session_report import read_jsonl, session_log_path

    audio_root = Path(root) / "sessions" / "audio"
    records = read_jsonl(session_log_path(root, session_id))
    calls = [r for r in records if r.get("type") == "secretary_handoff" and r.get("operation") == "call"]
    if not calls:
        return events, {}, []
    meta_path = audio_root / session_id / "timeline_meta.json"
    if not meta_path.is_file():
        return events, {}, ["Call のタイミング記録を結合できません: 親の開始時刻がありません。"]
    parent_meta = json.loads(meta_path.read_text(encoding="utf-8"))
    parent_start = parent_meta["started_at"]
    merged = list(events)
    names: dict[str, str] = {}
    warnings: list[str] = []
    for call in calls:
        child_id = call.get("child_session_id")
        if not isinstance(child_id, str) or not _SESSION_ID_RE.fullmatch(child_id):
            warnings.append("Call のタイミング記録を結合できません: 子セッション ID が不正です。")
            continue
        child_dir = audio_root / child_id
        child_meta_path = child_dir / "timeline_meta.json"
        child_timeline_path = child_dir / TIMELINE_FILE
        if not child_meta_path.is_file() or not child_timeline_path.is_file():
            warnings.append(f"Call 先 {child_id} のタイミング記録がありません。")
            continue
        timing_meta = json.loads(child_meta_path.read_text(encoding="utf-8"))
        parent_clock = parent_meta.get("started_monotonic")
        child_clock = timing_meta.get("started_monotonic")
        if isinstance(parent_clock, (int, float)) and isinstance(child_clock, (int, float)) and child_clock >= parent_clock:
            offset = child_clock - parent_clock
        else:
            offset = timing_meta["started_at"] - parent_start
        if offset < 0:
            warnings.append(f"Call 先 {child_id} の開始時刻が親より前のため、時刻は推定です。")
            offset = 0
        child_meta = next(
            (r for r in read_jsonl(session_log_path(root, child_id)) if r.get("type") == "session_meta"), {}
        )
        names.update(child_meta.get("talents") or {})
        parent_turn = next(
            (e.get("turn") for e in reversed(events)
             if e.get("kind") == "turn_start" and e.get("t", 0) <= offset),
            None,
        )
        snapshot = timeline_snapshot_bytes(root, child_id)
        if snapshot is None:
            warnings.append(f"Call 先 {child_id} のタイミング記録を読み込めません。")
            continue
        for event in _snapshot_events(snapshot):
            if event.get("kind") in ("turn_start", "turn_end", "end"):
                continue
            item = dict(event)
            item["call_session_id"] = child_id
            if isinstance(parent_turn, int):
                item["turn"] = parent_turn
            else:
                item.pop("turn", None)
            item["t"] = round(float(item.get("t", 0)) + offset, 3)
            if isinstance(item.get("end"), (int, float)):
                item["end"] = round(item["end"] + offset, 3)
            if isinstance(item.get("file"), str):
                item["file"] = f"{child_id}::{item['file']}"
            merged.append(item)
    merged.sort(key=lambda event: event.get("t", 0))
    return merged, names, warnings


class RegenerationTimeline:
    """再生成中だけ保持する、ENGINE ごとの実際の合成時刻。"""

    def __init__(self) -> None:
        self.started = time.monotonic()
        self._lock = threading.Lock()
        self._events: list[dict[str, Any]] = []
        self._active: dict[int, dict[str, Any]] = {}
        self._next_job = 0

    def begin(self, engine: str, file: str) -> int:
        with self._lock:
            job = self._next_job
            self._next_job += 1
            event = {"kind": "synth_start", "t": time.monotonic() - self.started,
                     "engine": engine, "file": file, "job": job}
            self._active[job] = event
            self._events.append(event)
            return job

    def finish(self, job: int, *, failed: bool = False) -> None:
        with self._lock:
            start = self._active.pop(job)
            self._events.append({
                **start, "kind": "synth", "end": time.monotonic() - self.started, "failed": failed,
            })

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(event) for event in self._events]


_REGEN_TIMELINES: dict[str, RegenerationTimeline] = {}
_REGEN_LOCK = threading.Lock()


def register_regeneration_timeline(timeline: RegenerationTimeline) -> str:
    token = secrets.token_hex(16)
    with _REGEN_LOCK:
        _REGEN_TIMELINES[token] = timeline
    return token


def unregister_regeneration_timeline(token: str) -> None:
    with _REGEN_LOCK:
        _REGEN_TIMELINES.pop(token, None)


class TimelineRecorder:
    """回答・合成・再生の時刻を session 開始からの秒数で記録する。最初の回答開始までは書き出さない。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._out_dir: Path | None = None
        self._session_id: str | None = None
        self._t0 = 0.0
        self._started_at_wall = 0.0
        self._buffer: list[str] = []
        self._active = False
        self._first_write = True
        self._closed = False

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def out_dir(self) -> Path | None:
        return self._out_dir

    def begin(self, out_dir: Path, session_id: str) -> None:
        with self._lock:
            if session_id == self._session_id:
                return
            self._session_id = session_id
            self._out_dir = out_dir
            self._started_at_wall = time.time()
            self._t0 = time.monotonic()
            self._buffer.clear()
            self._active = False
            self._first_write = True
            self._closed = False

    def now(self) -> float:
        return time.monotonic() - self._t0

    def add(self, kind: str, *, t: float | None = None, **fields: Any) -> None:
        with self._lock:
            if self._out_dir is None or self._closed:
                return
            stamp = time.monotonic() - self._t0 if t is None else t
            self._buffer.append(json.dumps({"kind": kind, "t": round(stamp, 3), **fields}, ensure_ascii=False))
            if kind in ("step_start", "step_done", "synth_start", "utterance", "play_start"):
                self._active = True
            if self._active:
                self._flush_locked()

    def finish(self) -> None:
        with self._lock:
            if self._closed:
                return
            if self._out_dir is not None:
                self._buffer.append(json.dumps({"kind": "end", "t": round(time.monotonic() - self._t0, 3)}))
                if self._active:
                    self._flush_locked()
            self._closed = True

    def _flush_locked(self) -> None:
        assert self._out_dir is not None
        if self._first_write:
            self._out_dir.mkdir(parents=True, exist_ok=True)
            (self._out_dir / "timeline_meta.json").write_text(
                json.dumps({
                    "session_id": self._session_id, "started_at": self._started_at_wall,
                    "started_monotonic": self._t0,
                }),
                encoding="utf-8",
            )
        mode = "w" if self._first_write else "a"
        with (self._out_dir / TIMELINE_FILE).open(mode, encoding="utf-8") as handle:
            handle.write("\n".join(self._buffer) + "\n")
        self._first_write = False
        self._buffer.clear()


def _render_page(data: dict[str, Any]) -> str:
    if not data.get("live") and "playback" not in data:
        data = {**data, "playback": playback_model(data.get("events") or [])}
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    return _TEMPLATE.read_text(encoding="utf-8").replace("__DATA__", payload)


_USER_PLAY_GAP = 0.3
_CONTINUOUS_GAP = 0.3
_BACK_RESTART = 2.0
_JUMP_TOLERANCE = 0.01


def _play_number(value: Any, default: float = 0.0) -> float:
    return float(value) if isinstance(value, (int, float)) and math.isfinite(value) else default


def playback_model(events: list[dict[str, Any]], *, include_unrecorded: bool = True) -> dict[str, Any]:
    """再生区間と発言単位の移動先。Web・ターミナル版で共用する。"""
    utterances = {
        e["file"]: e for e in events
        if e.get("kind") == "utterance" and isinstance(e.get("file"), str)
    }
    plays: list[dict[str, Any]] = []
    browser_plays: list[dict[str, Any]] = []
    for event in events:
        kind, filename = event.get("kind"), event.get("file")
        if not isinstance(filename, str):
            continue
        start = _play_number(event.get("t"))
        if kind == "play_start":
            duration = _play_number(event.get("duration"), _play_number(utterances.get(filename, {}).get("duration")))
            play = {
                "start": start, "end": start + duration, "file": filename,
                "offset": max(0.0, _play_number(event.get("offset"))),
                "_segment": "duration" in event,
            }
            plays.append(play)
            browser_plays.append(play)
        elif kind == "speaker_play" and not event.get("failed"):
            end = _play_number(event.get("end"), start)
            if end > start:
                plays.append({
                    "start": start, "end": end, "file": filename,
                    "offset": max(0.0, _play_number(event.get("offset"))),
                })
        elif kind == "play_stop":
            for play in reversed(browser_plays):
                if play["file"] == filename and play["start"] <= start and not play.get("_stopped"):
                    end = max(play["start"], start)
                    play["end"] = min(play["end"], end) if play["_segment"] else end
                    play["_stopped"] = True
                    break
    for play in browser_plays:
        play.pop("_stopped", None)
        play.pop("_segment", None)
    if include_unrecorded:
        recorded: dict[str, list[dict[str, Any]]] = {}
        for play in plays:
            recorded.setdefault(play["file"], []).append(play)
        ordered_utterances = dict(utterances)
        for filename, segments in recorded.items():
            if filename not in ordered_utterances:
                ordered_utterances[filename] = {"t": min(play["start"] for play in segments)}
        scheduled: list[dict[str, Any]] = []
        cursor = 0.0
        shift = 0.0
        for filename, utterance in sorted(ordered_utterances.items(), key=lambda item: _play_number(item[1].get("t"))):
            segments = recorded.pop(filename, [])
            if segments:
                segments.sort(key=lambda play: play["start"])
                first_start = segments[0]["start"] + shift
                if first_start < cursor:
                    shift += cursor - first_start
                for play in segments:
                    shifted = {**play, "start": play["start"] + shift, "end": play["end"] + shift}
                    scheduled.append(shifted)
                    cursor = max(cursor, shifted["end"])
            else:
                duration = _play_number(utterance.get("duration"))
                if duration > 0:
                    start = max(cursor, _play_number(utterance.get("t")) + shift)
                    scheduled.append({"start": start, "end": start + duration, "file": filename, "offset": 0.0})
                    cursor = start + duration + _USER_PLAY_GAP
        for segments in recorded.values():
            scheduled.extend(segments)
        plays = scheduled
    plays.sort(key=lambda play: play["start"])
    starts: dict[str, float] = {}
    silence_skips: list[list[float]] = []
    cursor = 0.0
    for play in plays:
        starts.setdefault(play["file"], play["start"])
        if play["start"] - cursor > _CONTINUOUS_GAP:
            silence_skips.append([cursor, play["start"] - _CONTINUOUS_GAP])
        cursor = max(cursor, play["start"], play["end"])
    return {
        "plays": plays,
        "utterance_starts": sorted(starts.values()),
        "back_restart": _BACK_RESTART,
        "tolerance": _JUMP_TOLERANCE,
        "silence_skips": silence_skips,
        "silence_tail": cursor if plays else None,
    }


def skip_silence(model: dict[str, Any], position: float, total: float) -> float:
    """Web・ターミナル版共通の無音区間を、次の音声の手前まで飛ばす。"""
    for start, target in model["silence_skips"]:
        if start <= position < target:
            return target
    tail = model["silence_tail"]
    return total if tail is not None and position >= tail else position


def jump_utterance(model: dict[str, Any], position: float, direction: int) -> float:
    starts = model["utterance_starts"]
    tolerance = model["tolerance"]
    if direction > 0:
        return next((start for start in starts if start > position + tolerance), position)
    current = next((start for start in reversed(starts) if start <= position + tolerance), None)
    if current is not None and position - current > model["back_restart"]:
        return current
    boundary = current if current is not None else position
    return next((start for start in reversed(starts) if start < boundary - tolerance), 0.0)


def _shift_event_times(events: list[dict[str, Any]], start_t: float, delta: float) -> None:
    if delta <= 1e-9:
        return
    for event in events:
        stamp = event.get("t")
        if isinstance(stamp, (int, float)) and stamp + 1e-9 >= start_t:
            event["t"] = round(float(stamp) + delta, 3)
            end = event.get("end")
            if isinstance(end, (int, float)):
                event["end"] = round(float(end) + delta, 3)


def _activity_times(events: list[dict[str, Any]], *, after: float | None = None) -> list[float]:
    from studio.voice import USER_VOICE_ID

    times: list[float] = []
    for event in events:
        if event.get("kind") not in ("step_start", "play_start", "utterance", "synth_start"):
            continue
        if event.get("talent_id") == USER_VOICE_ID:
            continue
        if str(event.get("file") or "").endswith(f"_{USER_VOICE_ID}.wav"):
            continue
        stamp = event.get("t")
        if not isinstance(stamp, (int, float)):
            continue
        if after is not None and stamp <= after + 1e-9:
            continue
        times.append(float(stamp))
    return times


def _user_input_texts(root: Path, session_id: str) -> list[str]:
    from studio.session_report import read_jsonl, session_log_path
    from studio.voice import clean_for_speech

    path = session_log_path(root, session_id)
    if not path.is_file():
        return []
    records = read_jsonl(path)
    meta = next((record for record in records if record.get("type") == "session_meta"), {})
    texts: list[str] = []
    for record in records:
        if record.get("type") != "user_input":
            continue
        raw = str(record.get("text") or "")
        internal = meta.get("organization") == "assistant_desk" and raw.startswith(_INTERNAL_CALL_SUMMARY)
        shown = "" if internal else clean_for_speech(raw, strip_backstage=False)
        texts.append(shown)
    return texts


def _infer_legacy_turns(root: Path, session_id: str, events: list[dict[str, Any]]) -> bool:
    """旧記録の単一 step ターンだけを、ログとタイムラインの順序から対応づける。"""
    from studio.session_report import read_jsonl, session_log_path

    records = read_jsonl(session_log_path(root, session_id))
    turns: list[list[str]] = []
    for record in records:
        if record.get("type") == "user_input":
            turns.append([])
        elif record.get("type") == "step" and turns:
            turns[-1].append(record.get("talent_id"))
        elif record.get("type") in ("step_error", "user_interrupt"):
            return False
    starts = [e for e in events if e.get("kind") == "step_start" and not e.get("call_session_id")]
    dones = [e for e in events if e.get("kind") == "step_done" and not e.get("call_session_id")]
    if not turns or any(len(turn) != 1 for turn in turns) or len(starts) != len(turns) or len(dones) != len(turns):
        return False
    for turn, start, done in zip(turns, starts, dones):
        if turn[0] != start.get("talent_id") or turn[0] != done.get("talent_id"):
            return False
        if not isinstance(start.get("t"), (int, float)) or not isinstance(done.get("t"), (int, float)):
            return False
    for index, (start, done) in enumerate(zip(starts, dones), 1):
        start["turn"] = done["turn"] = index
        next_start = starts[index]["t"] if index < len(starts) else float("inf")
        for event in events:
            if (event.get("kind") == "utterance_text" and event.get("talent_id") == start.get("talent_id")
                    and done["t"] <= event.get("t", -1) < next_start):
                event["turn"] = index
        events.append({"kind": "turn_start", "t": start["t"], "turn": index, "estimated": True})
    return True


def _shift_turns(events: list[dict[str, Any]], turn: int, boundary: float, delta: float) -> None:
    if delta <= 1e-9:
        return
    files = {
        e["file"]: e["turn"] for e in events
        if e.get("kind") == "utterance_text" and isinstance(e.get("turn"), int) and e.get("file")
    }
    for event in events:
        stamp = event.get("t")
        if not isinstance(stamp, (int, float)):
            continue
        event_turn = event.get("turn", files.get(event.get("file")))
        if isinstance(event_turn, int):
            shift = event_turn >= turn
        else:
            shift = stamp >= boundary
        if shift:
            event["t"] = round(stamp + delta, 3)
            if isinstance(event.get("end"), (int, float)):
                event["end"] = round(event["end"] + delta, 3)


def _prior_audio_end(events: list[dict[str, Any]], turn: int) -> float:
    files = {
        e["file"] for e in events
        if e.get("kind") == "utterance_text" and isinstance(e.get("turn"), int)
        and e["turn"] < turn and e.get("file")
    }
    cursor = 0.0
    for utterance in sorted(
        (e for e in events if e.get("kind") == "utterance" and e.get("file") in files),
        key=lambda e: e.get("t", 0),
    ):
        file = utterance["file"]
        stops = [
            float(e["t"]) for e in events
            if e.get("kind") == "play_stop" and e.get("file") == file and isinstance(e.get("t"), (int, float))
        ]
        stops.extend(
            float(e["end"]) for e in events
            if e.get("kind") == "speaker_play" and e.get("file") == file
            and not e.get("failed") and isinstance(e.get("end"), (int, float))
        )
        if stops:
            cursor = max(cursor, max(stops))
        else:
            starts = [
                float(e["t"]) for e in events
                if e.get("kind") == "play_start" and e.get("file") == file and isinstance(e.get("t"), (int, float))
            ]
            cursor = max(cursor, float(utterance.get("t", 0)), *starts) + float(utterance.get("duration", 0))
        cursor += _USER_PLAY_GAP
    return cursor


def match_replay_steps(records: list[dict[str, Any]], events: list[dict[str, Any]]) -> dict[int, int]:
    """対応が一意な回答を、タイムラインとセッションログの順序で結び付ける。"""
    steps: dict[int, list[tuple[int, dict[str, Any]]]] = {}
    turn = 0
    for index, record in enumerate(records):
        if record.get("type") == "user_input":
            turn += 1
        elif record.get("type") == "step":
            steps.setdefault(turn, []).append((index, record))
    done = [
        (index, event) for index, event in enumerate(events)
        if event.get("kind") == "step_done" and not event.get("call_session_id")
    ]
    if done and all(not isinstance(event.get("turn"), int) for _, event in done):
        groups = [(sum(steps.values(), []), done)]
    else:
        groups = [
            (items, [(i, e) for i, e in done if e.get("turn") == number])
            for number, items in steps.items()
        ]
    matches: dict[int, int] = {}
    for logged, timed in groups:
        if len(logged) == len(timed) and all(
            record.get("talent_id") == event.get("talent_id")
            for (_, record), (_, event) in zip(logged, timed)
        ):
            matches.update({event_index: record_index for (record_index, _), (event_index, _) in zip(logged, timed)})
    return matches


def _include_unvoiced_steps(root: Path, session_id: str, events: list[dict[str, Any]], warnings: list[str]) -> None:
    from studio.session_report import read_jsonl, session_log_path

    records = read_jsonl(session_log_path(root, session_id))
    matches = match_replay_steps(records, events)
    steps: dict[int, list[int]] = {}
    turn = 0
    for index, record in enumerate(records):
        if record.get("type") == "user_input":
            turn += 1
        elif record.get("type") == "step" and turn:
            steps.setdefault(turn, []).append(index)
    for number, record_indices in steps.items():
        done = [
            (i, e) for i, e in enumerate(events)
            if e.get("kind") == "step_done" and e.get("turn") == number and not e.get("call_session_id")
        ]
        if [matches.get(position) for position, _ in done] != record_indices:
            warning = "一部の回答はタイミング記録と対応できず、発言一覧に表示できません。"
            if warning not in warnings:
                warnings.append(warning)
            continue
        for index, ((position, event), record_index) in enumerate(zip(done, record_indices)):
            record = records[record_index]
            next_done = done[index + 1][0] if index + 1 < len(done) else len(events)
            candidates = events if len(done) == 1 else events[position + 1:next_done]
            has_text = any(
                e.get("kind") == "utterance_text" and e.get("turn") == number
                and e.get("talent_id") == event.get("talent_id") and not e.get("call_session_id")
                for e in candidates
            )
            text = str(record.get("text") or "").strip()
            if not has_text and text:
                events.append({
                    "kind": "utterance_text", "t": event["t"], "turn": number,
                    "file": f"text{number}_{index}_{event['talent_id']}.wav",
                    "talent_id": event["talent_id"], "text": text, "text_only": True,
                })


def _inject_user_replay(
    root: Path,
    session_id: str,
    events: list[dict[str, Any]],
    warnings: list[str],
    *,
    include_user: bool = True,
) -> list[dict[str, Any]]:
    """セッションログの user_input を、再生用の発言として timeline に差し込む（ライブの記録は変えない）。"""
    from studio.voice import USER_VOICE_ID, _safe_duration

    if not include_user:
        user_files = {
            str(event["file"])
            for event in events
            if event.get("talent_id") == USER_VOICE_ID and isinstance(event.get("file"), str)
        }
        return [
            event for event in events
            if event.get("talent_id") != USER_VOICE_ID
            and event.get("file") not in user_files
            and not str(event.get("file") or "").endswith(f"_{USER_VOICE_ID}.wav")
        ]
    if any(e.get("kind") == "utterance_text" and e.get("talent_id") == USER_VOICE_ID for e in events):
        return events
    texts = _user_input_texts(root, session_id)
    if not texts:
        return events

    events = [dict(event) for event in events]
    has_turns = any(e.get("kind") == "turn_start" for e in events)
    if not has_turns and not any(e.get("kind") == "turn_end" for e in events):
        if _infer_legacy_turns(root, session_id, events):
            has_turns = True
            warnings.append("ターンの順序はセッションログから推定しています。入力時刻は記録されていません。")
        else:
            warnings.append("ターンの対応を復元できません。一部の質問は音声再生されません。")
    if has_turns:
        _include_unvoiced_steps(root, session_id, events, warnings)
    audio_dir = Path(root) / "sessions" / "audio" / session_id
    turn_ends = [
        float(e["t"])
        for e in events
        if e.get("kind") == "turn_end" and isinstance(e.get("t"), (int, float))
    ]
    extra: list[dict[str, Any]] = []
    last_user_end = 0.0
    for index, text in enumerate(texts):
        if not text:
            continue
        filename = f"u{index + 1:02d}_{USER_VOICE_ID}.wav"
        wav_path = audio_dir / filename
        duration = _safe_duration(wav_path) if wav_path.is_file() else 0.0
        turn_start = next(
            (e for e in events if e.get("kind") == "turn_start" and e.get("turn") == index + 1),
            None,
        )
        if has_turns and turn_start is not None:
            turn_t = float(turn_start["t"])
            next_t = min(
                (float(e["t"]) for e in events
                 if e.get("turn") == index + 1 and e.get("kind") == "step_start"),
                default=None,
            )
            insert_t = max(turn_t, _prior_audio_end(events, index + 1), last_user_end)
            if next_t is not None:
                needed = insert_t + duration + _USER_PLAY_GAP
                if next_t < needed:
                    _shift_turns(events, index + 1, next_t, needed - next_t)
        elif has_turns or (index > 0 and index - 1 >= len(turn_ends)):
            extra.append({
                "kind": "utterance_text", "t": 0.0, "file": filename,
                "talent_id": USER_VOICE_ID, "text": text, "unresolved": True,
            })
            if "ターンの対応を復元できません。一部の質問は音声再生されません。" not in warnings:
                warnings.append("ターンの対応を復元できません。一部の質問は音声再生されません。")
            continue
        elif index == 0:
            insert_t = 0.0
            next_t = min(_activity_times(events), default=None)
            if duration > 0 and next_t is not None:
                needed = duration + _USER_PLAY_GAP
                if next_t < needed:
                    _shift_event_times(events, next_t, needed - next_t)
                    turn_ends = [t + (needed - next_t) if t >= next_t else t for t in turn_ends]
        else:
            turn_t = turn_ends[index - 1] if index - 1 < len(turn_ends) else max(
                (float(e["t"]) for e in events if isinstance(e.get("t"), (int, float))),
                default=0.0,
            )
            next_t = min(_activity_times(events, after=turn_t), default=None)
            if next_t is None:
                insert_t = turn_t
            elif duration > 0:
                gap = duration + _USER_PLAY_GAP
                if next_t - turn_t < gap:
                    _shift_event_times(events, next_t, gap - (next_t - turn_t))
                    shifted = gap - (next_t - turn_t)
                    turn_ends = [t + shifted if t >= next_t else t for t in turn_ends]
                    next_t = turn_t + gap
                insert_t = next_t - gap
            else:
                insert_t = next_t
        insert_t = round(max(0.0, insert_t), 3)
        extra.append(
            {
                "kind": "utterance_text",
                "t": insert_t,
                "file": filename,
                "talent_id": USER_VOICE_ID,
                "text": text,
            }
        )
        if duration > 0:
            extra.append({"kind": "utterance", "t": insert_t, "file": filename, "duration": duration})
            extra.append({"kind": "play_start", "t": insert_t, "file": filename})
            extra.append({"kind": "play_stop", "t": round(insert_t + duration, 3), "file": filename})
            last_user_end = insert_t + duration + _USER_PLAY_GAP
    return [*events, *extra]


def _backfill_utterance_text(root: Path, session_id: str, events: list[dict[str, Any]], meta: dict[str, Any]) -> list[dict[str, Any]]:
    """発言本文を記録する前の timeline.jsonl に、セッションログから本文を補う（読み上げ対象の発言と wav を順に対応づける）。"""
    from collections import Counter, defaultdict

    from studio.session_report import read_jsonl, session_log_path
    from studio.voice import clean_for_speech, load_voice_mapping

    if any(e.get("kind") == "utterance_text" for e in events) or not meta.get("organization"):
        return events
    mapping = load_voice_mapping(Path(root), meta["organization"])
    done_times: dict[str, list[float]] = defaultdict(list)
    for e in events:
        if e.get("kind") == "step_done":
            done_times[e["talent_id"]].append(e["t"])

    seen: Counter[str] = Counter()
    voiced: list[tuple[str, float, str]] = []
    for record in read_jsonl(session_log_path(root, session_id)):
        if record.get("type") != "step":
            continue
        talent_id = record["talent_id"]
        nth = seen[talent_id]
        seen[talent_id] += 1
        entry = mapping.get(talent_id)
        if entry is None:
            continue
        when_action = entry.get("when_action")
        if when_action and when_action not in (record.get("action") or ""):
            continue
        shown = clean_for_speech(record.get("text") or "", strip_backstage=not when_action)
        if shown:
            times = done_times[talent_id]
            voiced.append((talent_id, times[nth] if nth < len(times) else 0.0, shown))

    files = sorted(e["file"] for e in events if e.get("kind") == "utterance")
    if len(files) != len(voiced) or any(f.split("_", 1)[1][:-4] != v[0] for f, v in zip(files, voiced)):
        return events
    extra = [
        {"kind": "utterance_text", "t": t, "file": f, "talent_id": talent_id, "text": text}
        for f, (talent_id, t, text) in zip(files, voiced)
    ]
    return [*events, *extra]


def _replay_from_session(root: Path, session_id: str, *, base: str) -> dict[str, Any]:
    from studio.session_report import read_jsonl, session_log_path
    from studio.voice import (
        USER_VOICE_ID, USER_VOICE_LABEL, _safe_duration, clean_for_speech,
        load_voice_mapping, load_voice_roles, resolve_voice_entry,
    )

    if not _SESSION_ID_RE.fullmatch(session_id):
        raise ValueError("セッションIDが不正です")
    path = session_log_path(root, session_id)
    if not path.is_file():
        raise FileNotFoundError(f"セッション記録がありません: {session_id}")
    records = read_jsonl(path)
    meta = next((record for record in records if record.get("type") == "session_meta"), {})
    org = meta.get("organization")
    if not isinstance(org, str) or not org:
        raise ValueError("セッションの組織を特定できません")
    mapping = load_voice_mapping(root, org)
    roles = load_voice_roles(root, org)
    audio_dir = replay_audio_dir(root, session_id, {"audio_subdir": RECONSTRUCTED_AUDIO_DIR})
    names = dict(meta.get("talents") or {})
    names.setdefault(USER_VOICE_ID, USER_VOICE_LABEL)
    events: list[dict[str, Any]] = []
    cursor = 0.0
    turn = user_count = step_count = 0
    missing_slots = False
    missing_voices: set[str] = set()
    invalid_wavs: list[str] = []

    def utterance(filename: str, talent: str, text: str, *, text_only: bool = False, **extra: Any) -> None:
        nonlocal cursor
        stamp = round(cursor, 3)
        event: dict[str, Any] = {
            "kind": "utterance_text", "t": stamp, "turn": turn, "file": filename,
            "talent_id": talent, "text": text, **extra,
        }
        if text_only:
            event["text_only"] = True
        events.append(event)
        wav = replay_audio_file(audio_dir, filename)
        duration = _safe_duration(wav) if not text_only and wav.is_file() else 0.0
        if not text_only and wav.is_file() and duration <= 0:
            invalid_wavs.append(filename)
        if duration > 0:
            events.append({"kind": "utterance", "t": stamp, "file": filename, "duration": duration})
            events.append({"kind": "play_start", "t": stamp, "file": filename})
            events.append({"kind": "play_stop", "t": round(stamp + duration, 3), "file": filename})
        cursor += duration + _USER_PLAY_GAP

    for record in records:
        if record.get("type") == "user_input":
            turn += 1
            user_count += 1
            events.append({"kind": "turn_start", "t": round(cursor, 3), "turn": turn, "estimated": True})
            raw = str(record.get("text") or "")
            if org == "assistant_desk" and raw.startswith(_INTERNAL_CALL_SUMMARY):
                continue
            text = clean_for_speech(raw, strip_backstage=False)
            utterance(f"u{user_count:02d}_{USER_VOICE_ID}.wav", USER_VOICE_ID, text, text_only=not text)
        elif record.get("type") == "step":
            talent = str(record.get("talent_id") or "")
            if not talent or Path(talent).name != talent or talent in (".", "..") or "\\" in talent:
                raise ValueError("セッションの回答に不正な人材IDがあります")
            step_count += 1
            text = str(record.get("text") or "")
            action = str(record.get("action") or "")
            slot = str(record.get("slot") or "")
            if roles and not slot:
                missing_slots = True
            events.append({"kind": "step_done", "t": round(cursor, 3), "turn": turn,
                           "talent_id": talent, "name": names.get(talent, talent), "synthetic": True})
            entry = mapping.get(talent)
            if entry is None and text.strip():
                missing_voices.add(talent)
            when = entry.get("when_action") if entry else None
            shown = clean_for_speech(text, strip_backstage=not when)
            if entry is not None and (not when or when in action) and shown:
                _, variant = resolve_voice_entry(entry, action, slot, roles)
                utterance(f"{step_count:02d}_{talent}.wav", talent, shown, slot=slot, variant=variant)
            else:
                utterance(f"text{turn}_{step_count}_{talent}.wav", talent, text, text_only=True)
    if not events:
        raise FileNotFoundError("読み上げる会話がセッションにありません")
    events.append({"kind": "end", "t": round(cursor, 3)})
    warnings = ["実際のタイミング記録がないため、会話順と生成音声の長さから再生時刻を作成しています。"]
    if any(record.get("type") == "secretary_handoff" and record.get("operation") == "call" for record in records):
        warnings.append("親の開始時刻が記録されていないため、Call 先をこの再生に結合できません。Call 先のセッションを個別に再生してください。")
    if missing_slots:
        warnings.append("役割の記録がない回答は、役割別の声設定を再現できません。")
    if missing_voices:
        warnings.append("声設定がない、または読み上げ対象外の回答は音声を作成しません: " + ", ".join(sorted(missing_voices)))
    if invalid_wavs:
        warnings.append("再生できない音声があります。音声を作り直してください: " + ", ".join(invalid_wavs))
    return {
        "session_id": session_id,
        "title": " / ".join(part for part in (org, meta.get("workflow")) if part),
        "organization": org, "names": names, "events": events,
        "step_matches": match_replay_steps(records, events), "playback": playback_model(events),
        "warnings": warnings, "base": base, "audio_subdir": RECONSTRUCTED_AUDIO_DIR,
    }


def replay_data(root: Path, session_id: str, *, base: str = "", allow_unrecorded: bool = False) -> dict[str, Any]:
    from studio.session_report import read_jsonl, read_session_meta, session_log_path

    audio_dir = Path(root) / "sessions" / "audio" / session_id
    events = read_jsonl(audio_dir / TIMELINE_FILE)
    if not events:
        if allow_unrecorded and not (audio_dir / TIMELINE_FILE).exists():
            return _replay_from_session(root, session_id, base=base)
        raise FileNotFoundError(f"{audio_dir / TIMELINE_FILE} がありません（読み上げを有効にしたセッションのみ記録されます）")
    meta = read_session_meta(session_log_path(root, session_id)) or {}
    title = " / ".join(part for part in (meta.get("organization"), meta.get("workflow")) if part)
    from studio.voice import USER_VOICE_ID, USER_VOICE_LABEL, user_voice_enabled

    names = dict(meta.get("talents") or {})
    names.setdefault(USER_VOICE_ID, USER_VOICE_LABEL)
    filled = _backfill_utterance_text(root, session_id, events, meta)
    filled = [dict(event) for event in filled]
    from studio.voice import _safe_duration

    utterance_files = {e.get("file") for e in filled if e.get("kind") == "utterance"}
    for event in list(filled):
        if event.get("kind") != "utterance_text" or not event.get("file"):
            continue
        path = audio_dir / event["file"]
        if event["file"] not in utterance_files and path.is_file():
            duration = _safe_duration(path)
            if duration > 0:
                filled.append({"kind": "utterance", "t": event["t"], "file": event["file"], "duration": duration})
    warnings: list[str] = []
    org_id = meta.get("organization")
    include_user = not isinstance(org_id, str) or not org_id or user_voice_enabled(root, org_id)
    filled, child_names, child_warnings = _call_timeline_events(root, session_id, filled)
    replay_events = _inject_user_replay(root, session_id, filled, warnings, include_user=include_user)
    names.update(child_names)
    warnings.extend(child_warnings)
    if any(e.get("kind") == "speaker_play" for e in events):
        warnings.append("スピーカー再生の時刻は再生処理の開始・終了時刻です。")
    if any(e.get("kind") == "speaker_play" and e.get("failed") for e in events):
        warnings.append("スピーカー再生に失敗した文があります。")
    recorded_files = {
        e.get("file") for e in events
        if e.get("kind") == "play_start" or (e.get("kind") == "speaker_play" and not e.get("failed"))
    }
    if any(e.get("kind") == "utterance" and e.get("file") not in recorded_files for e in events):
        warnings.append("再生時刻の記録がない音声は合成時刻と長さから推定しています。")
    return {
        "session_id": session_id,
        "title": title,
        "organization": meta.get("organization"),
        "names": names,
        "events": replay_events,
        "step_matches": match_replay_steps(read_jsonl(session_log_path(root, session_id)), replay_events),
        "playback": playback_model(replay_events),
        "warnings": warnings,
        "base": base,
    }


def build_replay(root: Path, session_id: str) -> Path:
    """sessions/audio/<id>/timeline.jsonl から、同じフォルダに単体の replay.html を作る。"""
    out = Path(root) / "sessions" / "audio" / session_id / REPLAY_FILE
    data = replay_data(root, session_id)
    out.write_text(_render_page(data), encoding="utf-8")
    return out


def _iframe(page: str, height: int) -> str:
    return (
        f'<iframe srcdoc="{escape(page, quote=True)}" '
        f'style="width:100%;height:{height}px;border:0;border-radius:6px;overflow:hidden"></iframe>'
    )


def replay_iframe_html(
    root: Path, session_id: str, *, compact: bool = False, allow_unrecorded: bool = False,
) -> str:
    """保存済みセッションの再生ページを、Gradio のファイル配信で wav を読む iframe（srcdoc）にする。"""
    data = replay_data(root, session_id, allow_unrecorded=allow_unrecorded)
    data["base"] = gradio_file_base(replay_audio_dir(root, session_id, data))
    data["audio_bases"] = _child_audio_bases(root, data["events"])
    data["embedded"] = compact
    data["fit_height"] = not compact
    return _iframe(_render_page(data), 400 if compact else 640)


def _child_audio_bases(root: Path, events: list[dict[str, Any]]) -> dict[str, str]:
    ids = {
        event["file"].split("::", 1)[0]
        for event in events
        if isinstance(event.get("file"), str) and "::" in event["file"]
    }
    return {
        child_id: gradio_file_base(Path(root) / "sessions" / "audio" / child_id)
        for child_id in ids if _SESSION_ID_RE.fullmatch(child_id)
    }


def gradio_file_base(audio_dir: Path) -> str:
    """Gradio のファイル配信（launch の allowed_paths）で、フォルダ内の wav を指す URL の接頭辞。"""
    return f"/gradio_api/file={Path(audio_dir).resolve().as_posix()}/"


def timeline_poll_url(session_id: str) -> str:
    """書き込み中の timeline.jsonl をスナップショットで返す Studio 側の URL。"""
    return f"/studio/audio/{session_id}/timeline.jsonl"


def playback_snapshot_url(session_id: str) -> str:
    return f"/studio/audio/{session_id}/playback.json"


def timeline_snapshot_bytes(root: Path, session_id: str) -> bytes | None:
    """配信時点のファイル内容を一括で読む。追記中の Content-Length 不一致を避ける。"""
    if not _SESSION_ID_RE.fullmatch(session_id):
        return None
    audio_root = (Path(root) / "sessions" / "audio").resolve()
    path = audio_root / session_id / TIMELINE_FILE
    try:
        resolved = path.resolve()
        if (
            resolved.name != TIMELINE_FILE
            or resolved.parent.name != session_id
            or not resolved.is_relative_to(audio_root)
        ):
            return None
        return resolved.read_bytes()
    except OSError:
        return None


def _snapshot_events(data: bytes) -> list[dict[str, Any]]:
    lines = data.splitlines(keepends=True)
    if lines and not lines[-1].endswith(b"\n"):
        try:
            json.loads(lines[-1])
        except (json.JSONDecodeError, UnicodeDecodeError):
            if len(lines) == 1:
                raise
            lines.pop()
    return [json.loads(line) for line in lines if line.strip()]


def mount_timeline_route(app: Any, root: Path) -> None:
    """ライブ表示が timeline.jsonl を 1 秒ごとに取る経路。Gradio のファイル配信は使わない。"""
    from starlette.responses import Response

    path = "/studio/audio/{session_id}/timeline.jsonl"
    routes = getattr(app, "routes", None) or getattr(getattr(app, "router", None), "routes", [])
    async def timeline(session_id: str) -> Response:
        data = timeline_snapshot_bytes(root, session_id)
        if data is None:
            return Response(status_code=404)
        try:
            events, _, _ = _call_timeline_events(root, session_id, _snapshot_events(data))
        except (ValueError, TypeError, OSError, KeyError) as exc:
            return Response(f"タイムラインを読み込めません: {exc}", status_code=422)
        return Response(
            content="".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events),
            media_type="application/x-ndjson",
            headers={"Cache-Control": "no-store"},
        )

    if not any(getattr(route, "path", None) == path for route in routes):
        app.add_api_route(path, timeline, methods=["GET"], include_in_schema=False)

    playback_path = "/studio/audio/{session_id}/playback.json"

    async def playback(session_id: str) -> Response:
        data = timeline_snapshot_bytes(root, session_id)
        if data is None:
            return Response(status_code=404)
        try:
            events = _snapshot_events(data)
            events, _, _ = _call_timeline_events(root, session_id, events)
            model = playback_model(events)
        except (ValueError, TypeError, AttributeError, OSError, KeyError) as exc:
            return Response(f"タイムラインを読み込めません: {exc}", status_code=422)
        payload = {"events": events, "playback": model}
        bases = _child_audio_bases(root, events)
        if bases:
            payload["audio_bases"] = bases
        return Response(
            content=json.dumps(payload, ensure_ascii=False),
            media_type="application/json",
            headers={"Cache-Control": "no-store"},
        )

    if not any(getattr(route, "path", None) == playback_path for route in routes):
        app.add_api_route(playback_path, playback, methods=["GET"], include_in_schema=False)

    regen_path = "/studio/regeneration/{token}/timeline.jsonl"

    async def regeneration(token: str) -> Response:
        with _REGEN_LOCK:
            progress = _REGEN_TIMELINES.get(token)
        if progress is None:
            return Response(status_code=404)
        data = "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in progress.snapshot())
        return Response(
            content=data, media_type="application/x-ndjson",
            headers={"Cache-Control": "no-store", "X-Studio-Elapsed": str(time.monotonic() - progress.started)},
        )

    if not any(getattr(route, "path", None) == regen_path for route in routes):
        app.add_api_route(regen_path, regeneration, methods=["GET"], include_in_schema=False)


def regeneration_iframe_html(token: str, engines: list[str], names: dict[str, str]) -> str:
    page = _render_page({
        "live": True, "regeneration": True, "timeline_url": f"/studio/regeneration/{token}/timeline.jsonl",
        "engines": engines, "names": names,
    })
    return _iframe(page, 400)


def live_iframe_html(
    session_id: str,
    audio_dir: Path,
    *,
    height: int = 400,
    engines: list[str] | None = None,
    names: dict[str, str] | None = None,
) -> str:
    """進行中のセッションを timeline.jsonl の更新に合わせて表示する iframe（srcdoc）。"""
    page = _render_page(
        {
            "live": True,
            "session_id": session_id,
            "base": gradio_file_base(audio_dir),
            "timeline_url": timeline_poll_url(session_id),
            "playback_url": playback_snapshot_url(session_id),
            "engines": list(engines or []),
            "play_lane": True,
            "names": dict(names or {}),
        }
    )
    return _iframe(page, height)


def latest_session_id(root: Path) -> str | None:
    audio_root = Path(root) / "sessions" / "audio"
    if not audio_root.is_dir():
        return None
    ids = sorted((p.name for p in audio_root.iterdir() if (p / TIMELINE_FILE).is_file()), reverse=True)
    return ids[0] if ids else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="読み上げのタイミング再生用 HTML を作る")
    parser.add_argument("session_id", nargs="?", help="セッション ID（省略時は timeline.jsonl のある最新）")
    parser.add_argument("--root", default=".", help="プロジェクトルート")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    session_id = args.session_id or latest_session_id(root)
    if not session_id:
        print("timeline.jsonl のあるセッションがありません", file=sys.stderr)
        return 1
    try:
        out = build_replay(root, session_id)
    except FileNotFoundError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"作成しました: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
