"""保存された通常読み上げ・再生成の合成記録から ENGINE ごとの速さを集計する。"""

from __future__ import annotations

import json
import math
import statistics
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

REGENERATION_DIR = "regeneration"


@dataclass
class EngineStat:
    name: str
    calls: int
    failed: int
    sessions: int
    median_sec: float | None
    median_ms_per_char: float | None
    with_chars: int  # chars の記録がある合成の数（1 文字あたりの母数）
    regenerated: int = 0


def _read_synth_records(path: Path, *, strict: bool = False) -> list[dict]:
    records: list[dict] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        if strict:
            raise
        return records
    for line in lines:
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            if strict:
                raise ValueError(f"合成実績が不正です: {path}: {exc}") from exc
            continue
        if strict and not isinstance(record, dict):
            raise ValueError(f"合成実績が不正です: {path}")
        if isinstance(record, dict) and record.get("kind") == "synth":
            records.append(record)
    return records


def collect_synth_stats(
    root: Path, names_by_url: Mapping[str, str] | None = None, *, recent_sessions: int = 30
) -> tuple[list[EngineStat], int]:
    """(ENGINE ごとの集計, 読んだセッション数)。名前は engine_name、なければ URL から引く。速い順。"""
    names = names_by_url or {}
    audio_root = root / "sessions" / "audio"
    if not audio_root.is_dir():
        return [], 0
    folders = []
    for folder in audio_root.iterdir():
        timeline = folder / "timeline.jsonl"
        regeneration = sorted((folder / REGENERATION_DIR).glob("*.jsonl"))
        sources = ([timeline] if timeline.is_file() else []) + regeneration
        if not sources:
            continue
        latest = max(path.stat().st_mtime for path in sources)
        folders.append((latest, folder, regeneration))
    folders.sort(key=lambda item: (item[0], item[1].name), reverse=True)
    folders = folders[: max(1, recent_sessions)]

    seconds: dict[str, list[float]] = {}
    per_char: dict[str, list[float]] = {}
    failed: dict[str, int] = {}
    regenerated: dict[str, int] = {}
    sessions: dict[str, set[str]] = {}
    for _latest, folder, regeneration in folders:
        sources = [(folder / "timeline.jsonl", False), *((path, True) for path in regeneration)]
        for path, is_regeneration in sources:
            for record in _read_synth_records(path, strict=is_regeneration):
                url = str(record.get("engine") or "")
                key = record.get("engine_name") or names.get(url.rstrip("/")) or url or "?"
                sessions.setdefault(key, set()).add(folder.name)
                if record.get("failed"):
                    failed[key] = failed.get(key, 0) + 1
                    continue
                try:
                    duration = float(record["end"]) - float(record["t"])
                except (KeyError, TypeError, ValueError):
                    continue
                seconds.setdefault(key, []).append(duration)
                if is_regeneration:
                    regenerated[key] = regenerated.get(key, 0) + 1
                chars = record.get("chars")
                if isinstance(chars, int) and chars > 0:
                    per_char.setdefault(key, []).append(duration / chars * 1000)

    stats = [
        EngineStat(
            name=key,
            calls=len(seconds.get(key, [])),
            failed=failed.get(key, 0),
            sessions=len(sessions[key]),
            median_sec=statistics.median(seconds[key]) if key in seconds else None,
            median_ms_per_char=statistics.median(per_char[key]) if key in per_char else None,
            with_chars=len(per_char.get(key, [])),
            regenerated=regenerated.get(key, 0),
        )
        for key in sessions
    ]
    stats.sort(key=lambda s: (s.median_ms_per_char is None, s.median_ms_per_char or 0.0, s.name))
    return stats, len(folders)


def engine_seconds_per_char(
    root: Path, urls: list[str], names_by_url: Mapping[str, str],
) -> dict[str, float]:
    """通常読み上げと再生成の最近の実績を、現在の接続先ごとの秒/文字にする。"""
    try:
        stats, _ = collect_synth_stats(root, names_by_url)
    except (OSError, ValueError) as exc:
        raise ValueError(f"ENGINE の合成実績を読み取れません: {exc}") from exc
    by_name = {stat.name: stat.median_ms_per_char for stat in stats}
    rates: dict[str, float] = {}
    for url in urls:
        normalized = url.rstrip("/")
        rate = by_name.get(names_by_url.get(normalized, normalized))
        if rate is not None and math.isfinite(rate) and rate > 0:
            rates[url] = rate / 1000
    return rates
