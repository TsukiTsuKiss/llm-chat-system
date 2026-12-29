"""保存済みセッションの音声（wav）を、記録した発言本文から作り直す（design.md §7.9.1）。

声は今の voice_mapping.json と読み辞書で合成するため、記録時と変わりうる。force=True で既存の wav も作り直す。
"""

from __future__ import annotations

import json
import queue
import secrets
import threading
import time
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from typing import Any

from studio import voice
from studio.voice_stats import REGENERATION_DIR
from studio.voice_timeline import RegenerationTimeline, replay_audio_dir, replay_audio_file, replay_data


@dataclass
class RegenResult:
    created: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    message: str = ""
    log_error: str = ""


class _RegenerationLog:
    def __init__(self, audio_dir: Path, force: bool) -> None:
        self.started = time.monotonic()
        self._lock = threading.Lock()
        self.error = ""
        stamp = datetime.now(timezone.utc)
        directory = audio_dir / REGENERATION_DIR
        self.path = directory / f"{stamp.strftime('%Y%m%dT%H%M%S')}_{secrets.token_hex(8)}.jsonl"
        try:
            directory.mkdir(parents=True, exist_ok=True)
            with self.path.open("x", encoding="utf-8") as handle:
                handle.write(json.dumps({
                    "kind": "regeneration_start", "started_at": stamp.isoformat(), "force": force,
                }) + "\n")
        except OSError as exc:
            self.error = f"再生成の実績を保存できません: {exc}"

    def append(self, record: dict[str, Any]) -> None:
        with self._lock:
            if self.error:
                return
            try:
                with self.path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            except OSError as exc:
                self.error = f"再生成の実績を保存できません: {exc}"


def missing_audio_files(root: Path, session_id: str, *, allow_unrecorded: bool = False) -> list[str]:
    """記録に本文があり、wav が無い発言のファイル名。記録がなければ空。"""
    try:
        data = replay_data(root, session_id, allow_unrecorded=allow_unrecorded)
    except FileNotFoundError:
        return []
    audio_dir = replay_audio_dir(root, session_id, data)
    return [
        e["file"] for e in data["events"]
        if e.get("kind") == "utterance_text" and not e.get("text_only")
        and not replay_audio_file(audio_dir, e["file"]).is_file()
    ]


def regenerate_audio(
    root: Path, session_id: str, *, urls: list[str], force: bool = False,
    cancel: Event | None = None, progress: RegenerationTimeline | None = None,
    allow_unrecorded: bool = False,
) -> RegenResult:
    """wav が無い発言（force なら全発言）を、過去の速度を考慮して合成し直す。"""
    data = replay_data(root, session_id, allow_unrecorded=allow_unrecorded)
    audio_dir = replay_audio_dir(root, session_id, data)
    targets = [
        e
        for e in data["events"]
        if e.get("kind") == "utterance_text" and not e.get("text_only")
        and (force or not replay_audio_file(audio_dir, e["file"]).is_file())
    ]
    result = RegenResult()
    if not targets:
        result.message = "再生成が必要な音声はありません"
        return result

    engines = []
    for url in dict.fromkeys(urls):
        if cancel is not None and cancel.is_set():
            result.message = "音声生成を中止しました"
            return result
        if voice.engine_available(url):
            engines.append(url)
    if cancel is not None and cancel.is_set():
        result.message = "音声生成を中止しました"
        return result
    if not engines:
        result.failed = [e["file"] for e in targets]
        result.message = "VOICEVOX に接続できないため、音声を作り直せません"
        return result

    organization = data.get("organization") or ""
    from studio.session_report import read_session_meta, session_log_path

    configurations: dict[str, tuple[dict, dict, dict]] = {}

    def voice_configuration(file: str) -> tuple[dict, dict, dict]:
        replay_audio_file(audio_dir, file)
        source = file.split("::", 1)[0] if "::" in file else session_id
        if source not in configurations:
            meta = read_session_meta(session_log_path(root, source)) or {}
            org = meta.get("organization") or (organization if source == session_id else "")
            if not org:
                raise ValueError(f"音声の組織を特定できません: {source}")
            configurations[source] = (
                voice.load_voice_mapping(root, org),
                voice.load_voice_roles(root, org),
                voice.load_voice_dictionary(root, org),
            )
        return configurations[source]
    names = voice.engine_names_by_url(root)
    rates = voice.engine_seconds_per_char(root, engines, names)
    engine_pool = voice.EnginePool(engines, rates)
    log = _RegenerationLog(Path(root) / "sessions" / "audio" / session_id, force)

    def synthesize_chunk(chunk: str, entry: dict[str, Any], file: str) -> bytes:
        while True:
            if cancel is not None and cancel.is_set():
                raise CancelledError()
            try:
                lease = engine_pool.lease(timeout=0.25 if cancel is not None else None, chars=len(chunk))
                break
            except queue.Empty:
                continue
        with lease:
            if cancel is not None and cancel.is_set():
                raise CancelledError()
            job = progress.begin(lease.url, file) if progress is not None else None
            began = time.monotonic() - log.started
            started_at = datetime.now(timezone.utc).isoformat()
            succeeded = False
            try:
                wav = voice.synthesize(chunk, entry, lease.url)
                succeeded = True
                return wav
            finally:
                finished = time.monotonic() - log.started
                if progress is not None and job is not None:
                    progress.finish(job, failed=not succeeded)
                record: dict[str, Any] = {
                    "kind": "synth", "t": began, "end": finished,
                    "started_at": started_at, "engine": lease.url, "file": file,
                    "chars": len(chunk), "failed": not succeeded,
                }
                if name := names.get(lease.url.rstrip("/")):
                    record["engine_name"] = name
                log.append(record)

    prepared: list[tuple[str, dict[str, Any], list[str]]] = []
    for event in targets:
        if cancel is not None and cancel.is_set():
            break
        mapping, roles, dictionary = voice_configuration(event["file"])
        if event.get("talent_id") == voice.USER_VOICE_ID:
            entry = voice.user_voice_entry(mapping)
        else:
            entry = mapping.get(event["talent_id"])
            if entry is not None:
                entry = voice.variant_voice_entry(entry, event.get("variant"), event.get("slot") or "", roles)
        if entry is None:
            result.failed.append(event["file"])
            continue
        chunks = voice.split_for_speech(voice.apply_dictionary(event["text"], dictionary))
        prepared.append((event["file"], entry, chunks))

    pending = [
        (job_index, chunk_index, chunk, entry, file)
        for job_index, (file, entry, chunks) in enumerate(prepared)
        for chunk_index, chunk in enumerate(chunks)
    ]
    if rates:
        pending.sort(key=lambda item: len(item[2]), reverse=True)

    workers = len(engines) * (2 if rates else 1)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        submitted: dict[tuple[int, int], Future[bytes]] = {}
        for job_index, chunk_index, chunk, entry, file in pending:
            if cancel is not None and cancel.is_set():
                break
            submitted[job_index, chunk_index] = pool.submit(synthesize_chunk, chunk, entry, file)
        jobs = [
            (file, [submitted[job_index, index] for index in range(len(chunks))
                    if (job_index, index) in submitted])
            for job_index, (file, _entry, chunks) in enumerate(prepared)
        ]

        for file, futures in jobs:
            if cancel is not None and cancel.is_set():
                break
            wavs: list[bytes] = []
            failed = False
            for future in futures:
                if cancel is not None:
                    while not future.done() and not cancel.wait(0.1):
                        pass
                    if cancel.is_set():
                        break
                try:
                    wavs.append(future.result())
                except OSError:
                    failed = True
                    break
            if cancel is not None and cancel.is_set():
                break
            if failed or not wavs:
                result.failed.append(file)
                continue
            path = replay_audio_file(audio_dir, file)
            path.parent.mkdir(parents=True, exist_ok=True)
            if not force and path.is_file():
                continue
            path.write_bytes(voice.join_wavs(wavs))
            result.created.append(file)

        if cancel is not None and cancel.is_set():
            for _, futures in jobs:
                for future in futures:
                    future.cancel()
    cancelled = cancel is not None and cancel.is_set()
    log.append({"kind": "regeneration_end", "cancelled": cancelled})
    result.log_error = log.error
    if cancelled:
        result.message = f"音声生成を中止しました（{len(result.created)} 件は作成済みです）"
    else:
        result.message = f"音声を {len(result.created)} 件作り直しました"
        if result.failed:
            result.message += f"（{len(result.failed)} 件は作れませんでした）"
    if result.log_error:
        result.message += f"（{result.log_error}）"
    return result
