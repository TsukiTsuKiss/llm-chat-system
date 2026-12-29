"""VOICEVOX による発言の読み上げ（CLI のスピーカー再生 / Web UI のブラウザ再生）。"""

from __future__ import annotations

import io
import json
import os
import queue
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import wave
from collections import deque
from collections.abc import Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from types import TracebackType
from typing import Any, Callable

try:
    import winsound
except ImportError:  # Windows 以外は保存のみ
    winsound = None  # type: ignore[assignment]

from studio.voice_engines import EngineConfigError, engine_names_by_url, expand_engine_spec, prefer_ipv4
from studio.voice_stats import engine_seconds_per_char
from studio.voice_timeline import TimelineRecorder

# Windows 以外で wav を再生するコマンド（先に見つかったものを使う）
_LINUX_PLAYERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("pw-play", ()),
    ("paplay", ()),
    ("aplay", ("-q",)),
    ("ffplay", ("-nodisp", "-autoexit", "-loglevel", "quiet")),
    ("afplay", ()),
)


def _find_player() -> list[str] | None:
    for name, args in _LINUX_PLAYERS:
        path = shutil.which(name)
        if path:
            return [path, *args]
    return None


def _play_with_command(
    player: list[str], wav: bytes, on_start: Callable[[subprocess.Popen[bytes]], None],
) -> None:
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
        tmp.write(wav)
    try:
        with subprocess.Popen(
            [*player, tmp.name], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ) as process:
            on_start(process)
            if process.wait():
                raise subprocess.CalledProcessError(process.returncode, process.args)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


DEFAULT_BASE_URL = os.getenv("VOICEVOX_URL", "http://127.0.0.1:50021").rstrip("/")
VOICE_MAPPING_FILES = ("voice_mapping.json", "voice_mapping.example.json")
VOICE_DICTIONARY_FILE = "voice_dictionary.json"
PENDING_DICTIONARY_FILE = "voice_dictionary.pending.json"
# タイミング再生でユーザー入力を読むときの予約 ID。ライブ中は合成しない。
USER_VOICE_ID = "user"
USER_VOICE_LABEL = "あなた"
# 春日部つむぎ。voice_mapping.json に "user" があればそちらを使う
DEFAULT_USER_SPEAKER = 8

_MD_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_SEARCH_CITATION = re.compile(r"【\d+\s*[†✝]\s*L\d+(?:\s*[-–—]\s*L\d+)?】")
# ``` で囲まれたコード（閉じ忘れは末尾まで）は長くて読み上げが終わらないので読まない
_CODE_BLOCK = re.compile(r"```.*?(?:```|\Z)", re.DOTALL)
_URL = re.compile(r"https?://\S+")
# 単語中の _（live_stack など）は辞書の照合に必要なので残し、強調用の _ だけ除く
_MD_MARKS = re.compile(
    r"[*#`>]+|(?<![0-9A-Za-z])_+|_+(?![0-9A-Za-z])|^\s*[-・]\s+|^\s*\d+\.\s+", re.MULTILINE
)
_BLANKS = re.compile(r"\n{2,}")
# LLM が混ぜる特殊な空白・ハイフンを通常のものに揃え、辞書の照合を外さないようにする
_ODD_SPACES = re.compile(r"[\u00a0\u2007\u2009\u202f]")
_ODD_HYPHENS = re.compile(r"[\u2010\u2011\u2012]")
# 発言末尾に混ざる裏方メモ（この行以降を読み上げない）
_BACKSTAGE = re.compile(
    r"^[ \t]*(?:"
    r"[（(【\[][^）)】\]\n]*(?:進行メモ|運用メモ|リサーチメモ|読み上げ対象外|放送用ではありません)"
    r"|[（(【\[]?[ \t]*ディレクター[・･]?(?:点検|リサーチメモ)"
    r").*\Z",
    re.MULTILINE | re.DOTALL,
)


def clean_for_speech(text: str, *, strip_backstage: bool = True) -> str:
    text = _ODD_HYPHENS.sub("-", _ODD_SPACES.sub(" ", text))
    text = _CODE_BLOCK.sub("", text)
    text = _SEARCH_CITATION.sub("", text)
    text = _MD_MARKS.sub("", text)
    if strip_backstage:
        text = _BACKSTAGE.sub("", text)
    text = _MD_LINK.sub(r"\1", text)
    text = _URL.sub("", text)
    return _BLANKS.sub("\n", text).strip()


def split_for_speech(text: str, limit: int = 60) -> list[str]:
    # 先頭の音を早く出すため、文単位で limit 文字程度にまとめて合成する
    chunks: list[str] = []
    for line in text.split("\n"):
        current = ""
        for sentence in re.split(r"(?<=[。！？])", line):
            sentence = sentence.strip()
            if not sentence:
                continue
            if current and len(current) + len(sentence) > limit:
                chunks.append(current)
                current = ""
            current += sentence
        if current:
            chunks.append(current)
    return chunks


def join_wavs(wavs: list[bytes]) -> bytes:
    if len(wavs) == 1:
        return wavs[0]
    out = io.BytesIO()
    with wave.open(out, "wb") as writer:
        for index, data in enumerate(wavs):
            with wave.open(io.BytesIO(data)) as reader:
                if index == 0:
                    writer.setparams(reader.getparams())
                writer.writeframes(reader.readframes(reader.getnframes()))
    return out.getvalue()


VOICE_ROLES_KEY = "_roles"  # voice_mapping.json の予約キー（役割名 → 話し方）
ROLE_STYLE_KEYS = ("speed", "pitch", "intonation")
DEFAULT_VOICE_ENGINE = "voicevox"
SILENT_ENGINE = "none"  # 人材の voice.engine。常に音なし
# クレジットや画面に出すエンジン名（読み上げエンジンを足すときはここに追加）
ENGINE_DISPLAY_NAMES = {DEFAULT_VOICE_ENGINE: "VOICEVOX"}

VOICE_UNSET_TEXT = "声なし（読み上げません）"
VOICE_SILENT_TEXT = "音なし"
VOICE_STOPPED_TEXT = "音なし（この組織で停止）"


def credit_text(engine: str | None, label: str) -> str:
    """「VOICEVOX: キャラ名」のような、エンジン名付きの表記。未知のエンジンは ID をそのまま出す。"""
    name = ENGINE_DISPLAY_NAMES.get(engine or DEFAULT_VOICE_ENGINE, engine or DEFAULT_VOICE_ENGINE)
    return f"{name}: {label}" if label else name


def _read_org_voice_file(root: Path, org_id: str) -> dict[str, Any]:
    org_dir = root / "organizations" / org_id
    for name in VOICE_MAPPING_FILES:
        path = org_dir / name
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
    return {}


def _org_talent_ids(root: Path, org_id: str) -> list[str]:
    try:
        data = json.loads((root / "organizations" / org_id / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    ids = data.get("talent_ids") if isinstance(data, dict) else None
    return [tid for tid in ids if isinstance(tid, str)] if isinstance(ids, list) else []


def _talent_voice_raw(root: Path, talent_id: str) -> dict[str, Any] | None:
    try:
        voice = json.loads((root / "talents" / f"{talent_id}.json").read_text(encoding="utf-8")).get("voice")
    except (OSError, ValueError, AttributeError):
        return None
    return voice if isinstance(voice, dict) else None


def talent_voice(root: Path, talent_id: str) -> dict[str, Any] | None:
    """人材の既定の声（talents/<id>.json の voice）。VOICEVOX 以外の engine ・音なし・声のない人材は None。"""
    voice = _talent_voice_raw(root, talent_id)
    if voice is None or voice.get("engine", DEFAULT_VOICE_ENGINE) != DEFAULT_VOICE_ENGINE:
        return None
    if not isinstance(voice.get("speaker"), int):
        return None
    return {key: value for key, value in voice.items() if key != "engine"}


def load_voice_mapping(root: Path, org_id: str) -> dict[str, dict[str, Any]]:
    """組織の人材ごとの声。人材の既定の声に、組織の voice_mapping.json を重ねる。

    組織側に `"read": false` がある人材は読み上げない。声がどちらにもない人材も読まない。
    """
    raw = _read_org_voice_file(root, org_id)
    result: dict[str, dict[str, Any]] = {}
    for talent_id in _org_talent_ids(root, org_id):
        override = raw.get(talent_id) if isinstance(raw.get(talent_id), dict) else {}
        if override.get("read") is False:
            continue
        base = talent_voice(root, talent_id) or {}
        merged = {**base, **{key: value for key, value in override.items() if key != "read"}}
        if "speaker" in override and "label" not in override and override["speaker"] != base.get("speaker"):
            merged.pop("label", None)  # 声を変えたのに、元のキャラ名をクレジットに残さない
        if isinstance(merged.get("speaker"), int):
            result[talent_id] = merged
    for key, entry in raw.items():  # user など、組織の人材以外
        if key in result or key == VOICE_ROLES_KEY or not isinstance(entry, dict):
            continue
        if entry.get("read") is False or not isinstance(entry.get("speaker"), int):
            continue
        result[key] = {k: v for k, v in entry.items() if k != "read"}
    return result


def user_voice_enabled(root: Path, org_id: str) -> bool:
    """Whether replay may synthesize the user's input using the organization mapping."""
    entry = _read_org_voice_file(root, org_id).get(USER_VOICE_ID)
    return not isinstance(entry, dict) or entry.get("read") is not False


def load_voice_roles(root: Path, org_id: str) -> dict[str, dict[str, float]]:
    """役割（スロット）名 → 話し方（speed / pitch / intonation）。組織の voice_mapping.json の `_roles`。"""
    roles = _read_org_voice_file(root, org_id).get(VOICE_ROLES_KEY)
    if not isinstance(roles, dict):
        return {}
    return {
        slot: {
            key: value
            for key, value in style.items()
            if key in ROLE_STYLE_KEYS and isinstance(value, (int, float)) and not isinstance(value, bool)
        }
        for slot, style in roles.items()
        if isinstance(style, dict)
    }


@dataclass(frozen=True)
class VoiceStatus:
    """人材の声の状態。kind: voice（声あり）/ none（人材を音なしにした）/ stopped（組織で停止）/ unset（声なし）。"""

    kind: str
    engine: str = ""
    label: str = ""

    @property
    def text(self) -> str:
        if self.kind == "voice":
            return credit_text(self.engine, self.label)
        return {"none": VOICE_SILENT_TEXT, "stopped": VOICE_STOPPED_TEXT}.get(self.kind, VOICE_UNSET_TEXT)


def voice_statuses(root: Path, org_id: str) -> dict[str, VoiceStatus]:
    """組織の人材ごとの声の状態（読み上げるか・なぜ読まないか）。"""
    raw = _read_org_voice_file(root, org_id)
    effective = load_voice_mapping(root, org_id)
    result: dict[str, VoiceStatus] = {}
    talent_ids = _org_talent_ids(root, org_id)
    talent_ids += [tid for tid in effective if tid not in talent_ids and tid != USER_VOICE_ID]
    for talent_id in talent_ids:
        override = raw.get(talent_id) if isinstance(raw.get(talent_id), dict) else {}
        entry = effective.get(talent_id)
        if override.get("read") is False:
            result[talent_id] = VoiceStatus("stopped")
        elif entry is not None:
            result[talent_id] = VoiceStatus("voice", entry.get("engine", DEFAULT_VOICE_ENGINE), " / ".join(entry_labels(entry)))
        elif (_talent_voice_raw(root, talent_id) or {}).get("engine") == SILENT_ENGINE:
            result[talent_id] = VoiceStatus("none")
        else:
            result[talent_id] = VoiceStatus("unset")
    return result


def silent_talents_note(root: Path, org_id: str) -> str:
    """読み上げを有効にしたときの通知。声が未設定の人材（この人たちは読み上げない）を並べる。無いときは空。"""
    unset = [tid for tid, status in voice_statuses(root, org_id).items() if status.kind == "unset"]
    return f"声のない人材（読み上げません）: {', '.join(unset)}" if unset else ""


def user_voice_entry(mapping: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """再生用のユーザー声。マッピングの `user` があればそれを使い、なければ既定の話者。"""
    entry = (mapping or {}).get(USER_VOICE_ID)
    if isinstance(entry, dict) and isinstance(entry.get("speaker"), int):
        return {**entry, "label": entry.get("label") or USER_VOICE_LABEL}
    return {"label": USER_VOICE_LABEL, "speaker": DEFAULT_USER_SPEAKER}


VARIANT_OVERRIDE_KEYS = ("label", "speaker", "speed", "pitch", "intonation")


def _layer(entry: dict[str, Any], role: dict[str, Any] | None, variant: dict[str, Any] | None) -> dict[str, Any]:
    """基本の声 < 役割の話し方 < variant の順に重ねる（variants 自体は合成用の声に入れない）。"""
    merged = {key: value for key, value in entry.items() if key != "variants"}
    if role:
        merged.update({key: value for key, value in role.items() if key in ROLE_STYLE_KEYS})
    if variant:
        merged.update({key: value for key, value in variant.items() if key in VARIANT_OVERRIDE_KEYS})
    return merged


def resolve_voice_entry(
    entry: dict[str, Any], action: str, slot: str = "", roles: dict[str, dict[str, Any]] | None = None
) -> tuple[dict[str, Any], str | None]:
    """基本の声に、役割（slot）の話し方と、action に含まれる文字列で最初に合う variant を重ねる。

    戻り値は (合成用の声, 合った variant の when_action)。
    """
    role = (roles or {}).get(slot) if slot else None
    for variant in entry.get("variants") or []:
        when = variant.get("when_action") if isinstance(variant, dict) else None
        if isinstance(when, str) and when and when in action:
            return _layer(entry, role, variant), when
    return _layer(entry, role, None), None


def variant_voice_entry(
    entry: dict[str, Any],
    when_action: str | None,
    slot: str = "",
    roles: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """記録した variant（when_action の完全一致）と役割で声を作る。見つからないときは基本の声。"""
    role = (roles or {}).get(slot) if slot else None
    for variant in entry.get("variants") or []:
        if isinstance(variant, dict) and when_action and variant.get("when_action") == when_action:
            return _layer(entry, role, variant)
    return _layer(entry, role, None)


def entry_labels(entry: dict[str, Any]) -> list[str]:
    """クレジット表記用のキャラ名（基本と variants の重複を除く）。"""
    labels: list[str] = []
    for item in (entry, *(v for v in entry.get("variants") or [] if isinstance(v, dict))):
        label = item.get("label")
        if label and str(label) not in labels:
            labels.append(str(label))
    return labels


def _normalize_surface(surface: str) -> str:
    # 本文は clean_for_speech で空白・ハイフンを揃えるため、辞書の表記も同じ形にして照合を外さない
    return _ODD_HYPHENS.sub("-", _ODD_SPACES.sub(" ", surface))


def _read_dictionary(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {_normalize_surface(k): v for k, v in data.items() if isinstance(k, str) and isinstance(v, str) and k}


def read_pending_dictionary(path: Path) -> dict[str, Any]:
    """未承認辞書 {"pending": {表記: {"reading", "session"}}, "rejected": [表記]}。無ければ空。"""
    if not path.is_file():
        return {"pending": {}, "rejected": []}
    data = json.loads(path.read_text(encoding="utf-8"))
    pending = data.get("pending")
    rejected = data.get("rejected")
    return {
        "pending": pending if isinstance(pending, dict) else {},
        "rejected": [r for r in rejected if isinstance(r, str)] if isinstance(rejected, list) else [],
    }


def _read_pending_readings(path: Path) -> dict[str, str]:
    readings: dict[str, str] = {}
    for surface, entry in read_pending_dictionary(path)["pending"].items():
        if isinstance(entry, dict) and entry.get("needs_review"):
            continue  # 承認するまで読み上げに適用しない
        reading = entry.get("reading") if isinstance(entry, dict) else entry
        if isinstance(reading, str) and reading and surface:
            readings[_normalize_surface(surface)] = reading
    return readings


def load_voice_dictionary(root: Path, org_id: str) -> dict[str, str]:
    # 未承認辞書 < 共通辞書（ルート直下）< 組織辞書。同じ表記は後ろ（人が決めた側）を優先する
    org_dir = root / "organizations" / org_id
    return {
        **_read_pending_readings(org_dir / PENDING_DICTIONARY_FILE),
        **_read_dictionary(root / VOICE_DICTIONARY_FILE),
        **_read_dictionary(org_dir / VOICE_DICTIONARY_FILE),
    }


REGEX_PREFIX = "re:"
_warned: set[str] = set()


def _warn_once(message: str) -> None:
    if message not in _warned:
        _warned.add(message)
        print(f"[voice] {message}", file=sys.stderr)


def _is_ascii_alnum(ch: str) -> bool:
    return ch.isascii() and ch.isalnum()


def _is_ascii_alnum_boundary(prev: str, ch: str) -> bool:
    return (_is_ascii_alnum(prev) and not ch.isascii()) or (not prev.isascii() and _is_ascii_alnum(ch))


@lru_cache(maxsize=None)
def _compile_surface(surface: str) -> re.Pattern[str] | None:
    """辞書の表記を照合用の正規表現にする。不正な `re:` 式は None（警告を出して無視する）。"""
    if surface.startswith(REGEX_PREFIX):
        try:
            pattern = re.compile(surface[len(REGEX_PREFIX):])
        except re.error as exc:
            _warn_once(f"辞書の正規表現が不正なので無視します: {surface} ({exc})")
            return None
        if pattern.match(""):
            _warn_once(f"辞書の正規表現が空文字に一致するので無視します: {surface}")
            return None
        return pattern
    # 表記の空白は有無どちらにも一致させ、英数字と日本語の境目は空白の有無を問わない（数字どうしなどは厳密に照合）
    parts: list[str] = []
    prev = ""
    for ch in surface:
        if ch == " ":
            parts.append(" ?")
        else:
            if prev and prev != " " and _is_ascii_alnum_boundary(prev, ch):
                parts.append(" ?")
            parts.append(re.escape(ch))
        prev = ch
    return re.compile("".join(parts))


def apply_dictionary(text: str, dictionary: dict[str, str]) -> str:
    # 長い表記を先に置換し、短い表記が一部を壊さないようにする。`re:` の表記は最後に、書かれた順で適用する
    plain = [s for s in dictionary if not s.startswith(REGEX_PREFIX)]
    for surface in sorted(plain, key=len, reverse=True):
        pattern = _compile_surface(surface)
        reading = dictionary[surface]
        text = pattern.sub(lambda _m, r=reading: r, text)
    for surface in (s for s in dictionary if s.startswith(REGEX_PREFIX)):
        pattern = _compile_surface(surface)
        if pattern is None:
            continue
        try:
            text = pattern.sub(dictionary[surface], text)
        except (re.error, IndexError) as exc:
            _warn_once(f"辞書の置換先が不正なので無視します: {surface} ({exc})")
    return text


def _post(url: str, data: bytes | None = None, *, timeout: float) -> bytes:
    headers = {"Content-Type": "application/json"} if data else {}
    request = urllib.request.Request(prefer_ipv4(url), data=data, headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def synthesize(text: str, entry: dict[str, Any], base_url: str = DEFAULT_BASE_URL) -> bytes:
    speaker = entry["speaker"]
    query = json.loads(
        _post(
            f"{base_url}/audio_query?" + urllib.parse.urlencode({"text": text, "speaker": speaker}),
            timeout=30,
        )
    )
    for key, field in (("speed", "speedScale"), ("pitch", "pitchScale"), ("intonation", "intonationScale")):
        if key in entry:
            query[field] = entry[key]
    return _post(
        f"{base_url}/synthesis?speaker={speaker}",
        json.dumps(query).encode("utf-8"),
        timeout=120,
    )


def parse_voicevox_urls(value: str) -> list[str]:
    urls = [item.strip().rstrip("/") for item in value.split(",")]
    return [url for url in urls if url]


def engine_available(base_url: str = DEFAULT_BASE_URL) -> bool:
    try:
        with urllib.request.urlopen(f"{prefer_ipv4(base_url)}/version", timeout=3):
            return True
    except (urllib.error.URLError, OSError):
        return False


@dataclass
class EngineLease:
    url: str
    pool: EnginePool
    retired: bool = False

    def __enter__(self) -> EngineLease:
        return self

    def __exit__(
        self, _exc_type: type[BaseException] | None, _exc: BaseException | None, _traceback: TracebackType | None,
    ) -> None:
        if self.retired:
            self.pool.retire(self.url)
        else:
            self.pool.add(self.url)


@dataclass(eq=False)
class _EngineRequest:
    chars: int
    url: str = ""


class EnginePool:
    """ENGINE を排他的に貸し出し、実績があれば予想完了時刻で割り振る。"""

    def __init__(self, urls: Sequence[str], rates: Mapping[str, float] | None = None) -> None:
        self._condition = threading.Condition()
        self._idle = deque(dict.fromkeys(urls))
        self._busy: dict[str, tuple[float, float]] = {}
        self._rates = dict(rates or {})
        self._default_rate = statistics.median(self._rates.values()) if self._rates else 0.0
        self._waiting: dict[str, list[_EngineRequest]] = {}

    def add(self, url: str) -> None:
        with self._condition:
            self._busy.pop(url, None)
            if url not in self._idle:
                self._idle.append(url)
            self._condition.notify_all()

    def retire(self, url: str) -> None:
        with self._condition:
            self._busy.pop(url, None)
            self._condition.notify_all()

    def _choose(self, chars: int) -> str | None:
        now = time.monotonic()
        urls = list(self._idle) + list(self._busy)
        if not urls:
            return None

        def finish(url: str) -> float:
            rate = self._rates.get(url, self._default_rate)
            started, duration = self._busy.get(url, (now, 0.0))
            elapsed = now - started
            remaining = max(duration - elapsed, duration * 0.25, elapsed - duration) if url in self._busy else 0.0
            queued = sum(request.chars * rate for request in self._waiting.get(url, []))
            return remaining + queued + chars * rate

        return min(urls, key=finish)

    def lease(self, timeout: float | None = None, *, chars: int = 0) -> EngineLease:
        deadline = None if timeout is None else time.monotonic() + timeout
        request = _EngineRequest(chars)
        with self._condition:
            try:
                while True:
                    if not self._rates or chars <= 0:
                        if self._idle:
                            url = self._idle.popleft()
                            self._busy[url] = (time.monotonic(), 0.0)
                            return EngineLease(url, self)
                    else:
                        if request.url and request.url not in self._idle and request.url not in self._busy:
                            self._waiting[request.url].remove(request)
                            request.url = ""
                        if not request.url:
                            url = self._choose(chars)
                            if url:
                                request.url = url
                                self._waiting.setdefault(url, []).append(request)
                        if request.url and request.url in self._idle and self._waiting[request.url][0] is request:
                            url = request.url
                            self._waiting[url].remove(request)
                            request.url = ""
                            self._idle.remove(url)
                            self._busy[url] = (time.monotonic(), chars * self._rates.get(url, self._default_rate))
                            return EngineLease(url, self)
                    remaining = None if deadline is None else deadline - time.monotonic()
                    if remaining is not None and remaining <= 0:
                        raise queue.Empty
                    self._condition.wait(remaining)
            finally:
                if request.url:
                    self._waiting[request.url].remove(request)
                    self._condition.notify_all()


class EngineMonitor:
    """ENGINE ごとの状態（off=未検出 / idle=待機 / busy=合成中）。定期的に /version で死活を確認する。"""

    PROBE_INTERVAL_SECONDS = 5.0

    def __init__(self, urls: Sequence[str], probe: Callable[[str], bool] | None = None) -> None:
        self.urls = list(urls)
        self._probe = probe
        self._lock = threading.Lock()
        self._alive = {url: False for url in self.urls}
        self._busy = {url: 0 for url in self.urls}
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        with self._lock:
            if self._thread is not None or not self.urls:
                return
            self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def update_urls(self, urls: Sequence[str]) -> None:
        normalized = list(dict.fromkeys(urls))
        with self._lock:
            busy = {url: count for url, count in self._busy.items() if count}
            alive = self._alive
            self.urls = normalized
            tracked = set(normalized) | set(busy)
            self._alive = {url: alive.get(url, False) for url in tracked}
            self._busy = {url: busy.get(url, 0) for url in tracked}

    def _run(self) -> None:
        while True:
            self.probe_once()
            time.sleep(self.PROBE_INTERVAL_SECONDS)

    def probe_once(self) -> None:
        with self._lock:
            targets = [url for url in self.urls if not self._busy[url]]
        if not targets:
            return
        probe = self._probe or engine_available
        with ThreadPoolExecutor(max_workers=len(targets)) as pool:
            results = list(pool.map(probe, targets))
        with self._lock:
            for url, alive in zip(targets, results):
                if not self._busy[url]:
                    self._alive[url] = alive

    def set_busy(self, url: str, busy: bool) -> None:
        with self._lock:
            if url not in self._busy:
                return
            if busy:
                self._busy[url] += 1
                self._alive[url] = True
            else:
                self._busy[url] = max(0, self._busy[url] - 1)

    def mark_off(self, url: str) -> None:
        with self._lock:
            if url in self._alive:
                self._alive[url] = False

    def is_alive(self, url: str) -> bool:
        with self._lock:
            return self._alive.get(url, False)

    def states(self) -> list[tuple[str, str]]:
        with self._lock:
            return [
                (url, "busy" if self._busy[url] else "idle" if self._alive[url] else "off")
                for url in self.urls
            ]


_monitors: dict[tuple[str, ...], EngineMonitor] = {}
_monitors_lock = threading.Lock()


def engine_monitor(urls: Sequence[str]) -> EngineMonitor:
    """同じ URL 構成なら全セッションで共有する（gr.State の deepcopy を通さない）。"""
    key = tuple(urls)
    with _monitors_lock:
        if key not in _monitors:
            _monitors[key] = EngineMonitor(key)
        return _monitors[key]


def register_engine_monitor(urls: Sequence[str], monitor: EngineMonitor) -> None:
    with _monitors_lock:
        _monitors[tuple(urls)] = monitor


@dataclass(frozen=True)
class AudioSegment:
    path: Path
    wav: bytes
    offset: float
    start_fraction: float
    end_fraction: float


class AudioRelay:
    """ブラウザ再生用の順番待ち。再生中は次の音声を渡さない。

    渡した音声の読み込みが遅れても途中で次へ進まないよう、待ち時間は再生開始（play 通知）から数える。
    """

    # 渡してから再生開始（play 通知）までに許す時間
    LOAD_GRACE_SECONDS = 30.0
    # 再生開始後、stop が届かない場合に備えて長さに加える猶予
    GRACE_SECONDS = 5.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: deque[tuple[Path | AudioSegment, Any, TimelineRecorder | None]] = deque()
        self._deadline: float | None = None
        self._handed_tag: Any = None
        self._started = False
        self._started_at = 0.0
        self._duration = 0.0
        self._handed_file = ""
        self._offset: float | None = None
        # 設定すると、受け渡し・再生開始・再生終了の時刻を記録する
        self.timeline: TimelineRecorder | None = None
        self._playing_timeline: TimelineRecorder | None = None

    def push(self, path: Path | AudioSegment, tag: Any = None, *, timeline: TimelineRecorder | None = None) -> None:
        with self._lock:
            self._items.append((path, tag, timeline))

    def started(self) -> None:
        """渡した音声の再生が始まった（ブラウザの play 通知）。"""
        with self._lock:
            if self._deadline is None or self._started:
                return
            now = time.monotonic()
            self._started = True
            self._started_at = now
            self._deadline = now + self._duration + self.GRACE_SECONDS
            if self._playing_timeline is not None:
                extra = {"offset": self._offset, "duration": self._duration} if self._offset is not None else {}
                self._playing_timeline.add("play_start", file=self._handed_file, **extra)

    def finished(self) -> None:
        with self._lock:
            # 再生開始前に届いた stop は前の音声のものなので無視する
            if self._deadline is None or not self._started:
                return
            elapsed = time.monotonic() - self._started_at
            if elapsed < self._duration - 0.5:
                print(
                    f"[voice] stop 通知が音声の長さより早く届きました: 再生開始から {elapsed:.1f}秒 / 長さ {self._duration:.1f}秒",
                    file=sys.stderr,
                )
            if self._playing_timeline is not None:
                self._playing_timeline.add("play_stop", file=self._handed_file)
            self._reset_current()

    def _reset_current(self) -> None:
        self._deadline = None
        self._handed_tag = None
        self._started = False
        self._playing_timeline = None

    @property
    def playing_tag(self) -> Any:
        """渡した音声に付いたタグ（再生開始前を含む）。終わったときは None。"""
        with self._lock:
            if self._deadline is not None and time.monotonic() < self._deadline:
                return self._handed_tag
            return None

    def next_if_idle(self) -> Path | AudioSegment | None:
        with self._lock:
            now = time.monotonic()
            if self._deadline is not None and now < self._deadline:
                return None
            if not self._items:
                return None
            path, self._handed_tag, timeline = self._items.popleft()
            self._playing_timeline = timeline if timeline is not None else self.timeline
            if isinstance(path, AudioSegment):
                self._handed_file = path.path.name
                self._duration = _bytes_duration(path.wav)
                self._offset = path.offset
                self._handed_tag = (self._handed_tag, path.start_fraction, path.end_fraction)
            else:
                self._handed_file = path.name
                self._duration = wav_duration(path)
                self._offset = None
            self._started = False
            self._deadline = now + self._duration + self.LOAD_GRACE_SECONDS
            return path

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._reset_current()


def wav_duration(path: Path) -> float:
    with wave.open(str(path)) as reader:
        return reader.getnframes() / reader.getframerate()


def _safe_duration(path: Path) -> float:
    try:
        return round(wav_duration(path), 3)
    except (wave.Error, EOFError):
        return 0.0


def _bytes_duration(data: bytes) -> float:
    try:
        with wave.open(io.BytesIO(data)) as reader:
            return round(reader.getnframes() / reader.getframerate(), 3)
    except (wave.Error, EOFError, ZeroDivisionError):
        return 0.0


def load_wav_array(path: Path | AudioSegment):
    """gr.Audio(type="numpy") へ渡す (sample_rate, ndarray)。ファイル配信の許可パスを避ける。"""
    import numpy as np

    source = io.BytesIO(path.wav) if isinstance(path, AudioSegment) else str(path)
    with wave.open(source) as reader:
        frames = reader.readframes(reader.getnframes())
        dtype = {1: np.uint8, 2: np.int16, 4: np.int32}[reader.getsampwidth()]
        data = np.frombuffer(frames, dtype=dtype)
        if reader.getnchannels() > 1:
            data = data.reshape(-1, reader.getnchannels())
        return reader.getframerate(), data


@dataclass(frozen=True)
class VoiceProgress:
    kind: str
    talent_id: str
    name: str
    text: str = ""
    engine: str = ""
    file: str = ""
    timestamp: float | None = None
    char_offset: int = 0
    char_total: int = 0
    duration: float = 0.0


@dataclass(frozen=True)
class _VoiceBarrier:
    done: threading.Event


@dataclass
class _StreamSpeech:
    talent_id: str
    entry: dict[str, Any]
    path: Path
    strip_backstage: bool
    pending: str = ""
    stopped: bool = False
    chunks: list[tuple[str, Future[bytes | None]]] = field(default_factory=list)


class VoiceReader:
    """step_done イベントを順に音声化し、wav を保存する。play=True でサーバー側スピーカーも鳴らす。

    base_url に複数の ENGINE を渡すと、過去の合成速度から予想完了の早い ENGINE に文を振り分ける。
    次の発言の文は前の発言の合成完了を待たずに投入する（結果は発言・文の順に回収）。
    standby は開始時に接続できなかった ENGINE。monitor が応答を検出したら合成に加わる。
    on_progress はワーカースレッドから呼ぶ。通知先はキュー送信など短い処理に限る。
    """

    def __init__(
        self,
        root: Path,
        mapping: dict[str, dict[str, Any]],
        *,
        base_url: str | Sequence[str] = DEFAULT_BASE_URL,
        play: bool = True,
        dictionary: dict[str, str] | None = None,
        on_utterance: Callable[[Path], None] | None = None,
        monitor: EngineMonitor | None = None,
        standby: Sequence[str] = (),
        roles: dict[str, dict[str, Any]] | None = None,
        on_progress: Callable[[VoiceProgress], None] | None = None,
        on_segment: Callable[[AudioSegment], None] | None = None,
        reload_enabled_engines: bool = False,
    ) -> None:
        self._root = root
        self._engine_names = engine_names_by_url(root)
        self._mapping = mapping
        self._roles = roles or {}
        self._dictionary = dictionary or {}
        urls = list(dict.fromkeys([base_url] if isinstance(base_url, str) else base_url))
        rates = engine_seconds_per_char(root, list(dict.fromkeys([*urls, *standby])), self._engine_names)
        self._engine_pool = EnginePool(urls, rates)
        self._alive_engines = len(urls)
        self._monitor = monitor
        self._removed: set[str] = set(standby) - set(urls)
        self._engine_lock = threading.Lock()
        self._active_engine_urls = set(urls)
        self._allowed_engine_urls = set(urls) | set(standby)
        self._reload_enabled_engines = reload_enabled_engines
        self._configured_engine_urls = tuple(dict.fromkeys([*urls, *standby]))
        self._engine_config_error: str | None = None
        self._player = None if winsound is not None else _find_player()
        self._play = play and (winsound is not None or self._player is not None)
        if play and not self._play:
            print("[voice] 再生コマンド (pw-play/paplay/aplay/ffplay) が見つからないため wav を保存のみします", file=sys.stderr)
        self._on_utterance = on_utterance
        self._on_segment = on_segment
        self.on_progress = on_progress
        self.on_queued: Callable[[str, str], None] | None = None
        self._names: dict[str, str] = {}
        self._out_dir: Path | None = None
        self._count = 0
        self._turn: int | None = None
        self._failed = False
        self._cancelled = threading.Event()
        self._player_lock = threading.Lock()
        self._player_process: subprocess.Popen[bytes] | None = None
        # 回答・合成・再生の時刻の記録（replay.html の元データ）
        self.timeline = TimelineRecorder()
        # on_utterance へ渡す前に呼び出し側が取り出す、保存先 wav ごとのタグ
        self.tags: dict[Path, Any] = {}
        self._actions: dict[str, str] = {}
        self._slots: dict[str, str] = {}
        self._queue: queue.Queue[tuple[Path, list[str], dict[str, Any], list[Future[bytes | None]]] | _VoiceBarrier | None] = queue.Queue()
        self._pending: queue.Queue[tuple[Path, list[Future[bytes | None]], list[str]] | _VoiceBarrier | None] = queue.Queue()
        self._tasks: queue.Queue[tuple[str, dict[str, Any], Future[bytes | None], str] | None] = queue.Queue()
        self._stream_lock = threading.RLock()
        self._stream_speech: _StreamSpeech | None = None
        self._playback: queue.Queue[tuple[bytes, str, str, int, float, int, int] | _VoiceBarrier | None] = queue.Queue()
        self._engine_workers = [
            threading.Thread(target=self._engine_loop, daemon=True) for _ in range(len(urls) + len(self._removed))
        ]
        self._workers = [
            threading.Thread(target=self._dispatch_loop, daemon=True),
            threading.Thread(target=self._collect_loop, daemon=True),
            threading.Thread(target=self._playback_loop, daemon=True),
            *self._engine_workers,
        ]
        for worker in self._workers:
            worker.start()

    def begin_session(self, session_id: str) -> None:
        self._out_dir = self._root / "sessions" / "audio" / session_id
        self._count = 0
        self._turn = None
        self.timeline.begin(self._out_dir, session_id)

    def update_engine_urls(
        self,
        urls: Sequence[str],
        *,
        standby: Sequence[str] = (),
        monitor: EngineMonitor | None = None,
    ) -> None:
        active = list(dict.fromkeys(urls))
        waiting = list(dict.fromkeys(standby))
        all_urls = list(dict.fromkeys([*active, *waiting]))
        rates = engine_seconds_per_char(self._root, all_urls, self._engine_names)
        pool = EnginePool(active, rates)
        with self._engine_lock:
            self._engine_pool = pool
            self._active_engine_urls = set(active)
            self._allowed_engine_urls = set(all_urls)
            self._alive_engines = len(active)
            self._removed = set(waiting) - set(active)
            self._monitor = monitor
            self._failed = not bool(active)
            workers_needed = len(active) + len(self._removed)
            while len(self._engine_workers) < workers_needed:
                worker = threading.Thread(target=self._engine_loop, daemon=True)
                self._engine_workers.append(worker)
                self._workers.append(worker)
                worker.start()

    def _refresh_enabled_engines(self) -> None:
        if not self._reload_enabled_engines:
            return
        try:
            configured = parse_voicevox_urls(
                expand_engine_spec(None, self._root, DEFAULT_BASE_URL)
            )
        except EngineConfigError as exc:
            message = str(exc)
            if message != self._engine_config_error:
                print(f"[voice] ENGINE 設定を再読み込みできません。現在の設定を維持します: {exc}", file=sys.stderr)
                self._engine_config_error = message
            return
        self._engine_config_error = None
        if tuple(configured) == self._configured_engine_urls:
            return

        active = [url for url in configured if engine_available(url)]
        standby = [url for url in configured if url not in active]
        monitor = engine_monitor(configured)
        monitor.start()
        self._configured_engine_urls = tuple(configured)
        self.update_engine_urls(active, standby=standby, monitor=monitor)
        if not active:
            print("[voice] 有効な VOICEVOX ENGINE に接続できないため、読み上げを停止します", file=sys.stderr)

    def mark_turn_end(self) -> None:
        self.timeline.add("turn_end", **({"turn": self._turn} if self._turn is not None else {}))

    def discard_stream_speech(self) -> None:
        with self._stream_lock:
            speech, self._stream_speech = self._stream_speech, None
            if speech is not None:
                for _, future in speech.chunks:
                    future.cancel()

    def begin_stream_speech(self, talent_id: str) -> None:
        with self._stream_lock:
            self.discard_stream_speech()
            entry = self._mapping.get(talent_id)
            if entry is None or self._out_dir is None or self._failed:
                return
            when_action = entry.get("when_action")
            if when_action and when_action not in self._actions.get(talent_id, ""):
                return
            entry, _ = resolve_voice_entry(entry, self._actions.get(talent_id, ""), self._slots.get(talent_id, ""), self._roles)
            self._stream_speech = _StreamSpeech(
                talent_id, entry, self._out_dir / f"{self._count + 1:02d}_{talent_id}.wav", not when_action,
            )

    def stream_speech_chunk(self, talent_id: str, text: str) -> None:
        with self._stream_lock:
            speech = self._stream_speech
            if speech is None or speech.talent_id != talent_id or speech.stopped or self._failed:
                return
            speech.pending += text
            while match := re.search(r"[。！？]", speech.pending):
                raw, speech.pending = speech.pending[:match.end()], speech.pending[match.end():]
                if "```" in raw:
                    speech.stopped = True
                    return
                cleaned = clean_for_speech(raw, strip_backstage=speech.strip_backstage)
                chunks = split_for_speech(apply_dictionary(cleaned, self._dictionary), limit=1)
                if not chunks:
                    speech.stopped = True
                    return
                for chunk in chunks:
                    future: Future[bytes | None] = Future()
                    speech.chunks.append((chunk, future))
                    self._tasks.put((chunk, speech.entry, future, speech.path.name))

    def handle(self, event: Any, tag: Any = None) -> None:
        if event.type == "step_done" and event.payload.get("desk_raw_response"):
            self.discard_stream_speech()
            self.timeline.add(
                "step_done", talent_id=event.payload["talent_id"],
                name=event.payload.get("display_name"), elapsed=event.payload.get("elapsed"),
                **({"turn": self._turn} if self._turn is not None else {}),
            )
            return
        if event.type == "session_start":
            self.begin_session(event.payload["session_id"])
            return
        if event.type == "turn_start":
            self._turn = event.payload["turn"]
            self.timeline.add("turn_start", turn=self._turn)
            return
        turn = {"turn": self._turn} if self._turn is not None else {}
        if event.type == "step_start":
            self.discard_stream_speech()
            self._names[event.payload["talent_id"]] = event.payload.get("display_name") or event.payload["talent_id"]
            self._actions[event.payload["talent_id"]] = event.payload.get("action") or ""
            self._slots[event.payload["talent_id"]] = event.payload.get("slot") or ""
            self.timeline.add(
                "step_start", talent_id=event.payload["talent_id"], name=event.payload.get("display_name"), **turn
            )
            return
        if event.type == "step_error":
            self.discard_stream_speech()
            return
        if event.type not in ("step_done", "desk_speech") or self._out_dir is None:
            return
        talent_id = event.payload["talent_id"]
        self._names[talent_id] = event.payload.get("display_name") or talent_id
        if event.type == "step_done":
            self.timeline.add(
                "step_done", talent_id=talent_id, name=event.payload.get("display_name"),
                elapsed=event.payload.get("elapsed"), **turn
            )
        entry = self._mapping.get(talent_id)
        if entry is None:
            self.discard_stream_speech()
            return
        # when_action 指定時は、その文字列を含む step だけを本文全体で読む（同じ人材の別 step は読まない）
        when_action = entry.get("when_action")
        if when_action and when_action not in self._actions.get(talent_id, ""):
            self.discard_stream_speech()
            return
        shown = clean_for_speech(event.payload["text"], strip_backstage=not when_action)
        text = apply_dictionary(shown, self._dictionary)
        if not text:
            self.discard_stream_speech()
            return
        slot = self._slots.get(talent_id, "")
        entry, variant = resolve_voice_entry(entry, self._actions.get(talent_id, ""), slot, self._roles)
        self._count += 1
        path = self._out_dir / f"{self._count:02d}_{talent_id}.wav"
        extra = {"variant": variant} if variant else {}
        extra.update(turn)
        if slot in self._roles:
            extra["slot"] = slot  # 再生成で、役割の話し方を再現する
        self.timeline.add("utterance_text", file=path.name, talent_id=talent_id, text=shown, **extra)
        on_queued = self.on_queued
        if on_queued is not None:
            on_queued(talent_id, path.name)
        if tag is not None:
            self.tags[path] = tag
        with self._stream_lock:
            speech, self._stream_speech = self._stream_speech, None
        chunks = split_for_speech(text)
        prepared: list[Future[bytes | None]] = []
        if speech is not None:
            sentences = split_for_speech(text, limit=1)
            if speech.path == path and speech.entry == entry and speech.chunks:
                for (candidate, future), sentence in zip(speech.chunks, sentences):
                    if candidate != sentence:
                        break
                    prepared.append(future)
                if prepared:
                    chunks = sentences
            for _, future in speech.chunks[len(prepared):]:
                future.cancel()
        self._queue.put((path, chunks, entry, prepared))

    def close(self, *, wait: bool = True) -> None:
        if not wait:
            self._failed = True
        self.discard_stream_speech()
        self._queue.put(None)
        if wait:
            for worker in self._workers:
                worker.join()
        if self._cancelled.is_set():
            self.timeline.finish()
        else:
            self.timeline.add("end")

    def cancel(self) -> None:
        """Stop queued speech and terminate this reader's active player."""
        self._cancelled.set()
        self.discard_stream_speech()
        self._failed = True
        self.on_progress = None
        self.on_queued = None
        with self._player_lock:
            process = self._player_process
        if process is not None:
            self._stop_player(process)

    @staticmethod
    def _stop_player(process: subprocess.Popen[bytes]) -> None:
        if process.poll() is None:
            try:
                process.terminate()
            except ProcessLookupError:
                return
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            process.wait()

    def _register_player(self, process: subprocess.Popen[bytes]) -> None:
        with self._player_lock:
            self._player_process = process
            cancelled = self._cancelled.is_set()
        if cancelled:
            self._stop_player(process)

    def drain(self) -> None:
        """Wait for queued synthesis and playback without ending the session."""
        barrier = _VoiceBarrier(threading.Event())
        self._queue.put(barrier)
        while not barrier.done.wait(timeout=0.1):
            if not all(worker.is_alive() for worker in self._workers):
                raise RuntimeError("音声ワーカーが停止したため、読み上げの完了を確認できません")

    def _dispatch_loop(self) -> None:
        while (job := self._queue.get()) is not None:
            if isinstance(job, _VoiceBarrier):
                self._pending.put(job)
                continue
            if self._failed:
                continue
            path, chunks, entry, prepared = job
            futures = list(prepared)
            for chunk in chunks[len(prepared):]:
                future: Future[bytes | None] = Future()
                self._tasks.put((chunk, entry, future, path.name))
                futures.append(future)
            self._pending.put((path, futures, chunks))
        self._pending.put(None)

    def _collect_loop(self) -> None:
        while (job := self._pending.get()) is not None:
            if isinstance(job, _VoiceBarrier):
                self._playback.put(job)
                continue
            path, futures, chunks = job
            wavs: list[bytes] = []
            # 区切りごとの [文字数, 秒数]。再生側が、読んでいる位置を推定するのに使う
            parts: list[list[float]] = []
            offset = 0.0
            char_offset = 0
            char_total = sum(len(chunk) for chunk in chunks)
            first_segment: tuple[float, int] | None = None
            for index, (future, chunk) in enumerate(zip(futures, chunks), 1):
                chunk_offset = char_offset
                char_offset += len(chunk)
                if self._failed:
                    break
                wav = future.result()
                if self._failed:
                    break
                if wav is None:
                    continue
                wavs.append(wav)
                duration = _bytes_duration(wav)
                parts.append([len(chunk), duration])
                if self._on_segment and first_segment is None and len(chunks) > 1:
                    first_segment = (duration, char_offset)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(wav)
                    self.timeline.add("utterance_partial", file=path.name, duration=duration)
                    self._on_segment(AudioSegment(
                        path, wav, 0.0, chunk_offset / char_total, char_offset / char_total,
                    ))
                if self._play and not self._cancelled.is_set():
                    self._playback.put((wav, path.name, chunk, index, offset, chunk_offset, char_total))
                offset += duration
            if wavs:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(join_wavs(wavs))
                extra = {"chunks": parts} if len(parts) > 1 else {}
                self.timeline.add("utterance", file=path.name, duration=_safe_duration(path), **extra)
                if self._on_segment and not self._failed:
                    if first_segment is not None and len(wavs) > 1:
                        first_duration, first_chars = first_segment
                        self._on_segment(AudioSegment(
                            path, join_wavs(wavs[1:]), first_duration, first_chars / char_total, 1.0,
                        ))
                    elif first_segment is None:
                        self._on_segment(AudioSegment(path, join_wavs(wavs), 0.0, 0.0, 1.0))
                if self._on_utterance:
                    self._on_utterance(path)
        for _ in self._engine_workers:
            self._tasks.put(None)
        self._playback.put(None)

    def _engine_loop(self) -> None:
        while (task := self._tasks.get()) is not None:
            chunk, entry, future, file = task
            if not future.set_running_or_notify_cancel():
                continue
            try:
                future.set_result(self._synthesize_chunk(chunk, entry, file))
            except Exception as exc:
                future.set_exception(exc)

    def _synthesize_chunk(self, chunk: str, entry: dict[str, Any], file: str = "") -> bytes | None:
        """空いている ENGINE で合成する。None は飛ばした文、または全 ENGINE 停止（_failed）。"""
        while not self._failed:
            self._refresh_enabled_engines()
            if self._failed:
                return None
            self._revive_engines()
            try:
                lease = self._engine_pool.lease(timeout=1, chars=len(chunk))
            except queue.Empty:
                continue
            with lease:
                url = lease.url
                self._set_busy(url, True)
                began = self.timeline.now()
                self.timeline.add("synth_start", t=began, engine=url, file=file, chars=len(chunk), **self._engine_extra(url))
                self._notify_progress("synth_start", file, text=chunk, engine=url)
                try:
                    try:
                        wav = synthesize(chunk, entry, url)
                    finally:
                        self._notify_progress("synth_stop", file, engine=url)
                except urllib.error.HTTPError as exc:
                    if self._cancelled.is_set():
                        lease.retired = True
                        self._set_busy(url, False)
                        return None
                    self._log_synth(began, url, file, len(chunk), failed=True)
                    self._set_busy(url, False)
                    print(f"[voice] 合成に失敗したため一部を飛ばします: {exc}", file=sys.stderr)
                    return None
                except OSError as exc:
                    lease.retired = True
                    if self._cancelled.is_set():
                        self._set_busy(url, False)
                        return None
                    self._log_synth(began, url, file, len(chunk), failed=True)
                    self._set_busy(url, False)
                    with self._engine_lock:
                        if url in self._allowed_engine_urls and self._monitor is not None:
                            self._monitor.mark_off(url)
                        if url in self._active_engine_urls:
                            self._active_engine_urls.remove(url)
                            self._alive_engines -= 1
                            self._removed.add(url)
                        remaining = self._alive_engines
                    if remaining == 0:
                        self._failed = True
                        print(f"[voice] VOICEVOX に接続できないため読み上げを中止します: {exc}", file=sys.stderr)
                        return None
                    print(f"[voice] {url} に接続できないため、この ENGINE を外して続けます: {exc}", file=sys.stderr)
                    continue
                if self._cancelled.is_set():
                    lease.retired = True
                    self._set_busy(url, False)
                    return None
                self._log_synth(began, url, file, len(chunk))
                self._set_busy(url, False)
                return wav
        return None

    def _log_synth(self, began: float, url: str, file: str, chars: int, *, failed: bool = False) -> None:
        extra = {"failed": True} if failed else {}
        extra.update(self._engine_extra(url))
        self.timeline.add(
            "synth", t=began, end=round(self.timeline.now(), 3), engine=url, file=file, chars=chars, **extra
        )

    def _engine_extra(self, url: str) -> dict[str, str]:
        name = self._engine_names.get(url.rstrip("/"))
        return {"engine_name": name} if name else {}

    def _set_busy(self, url: str, busy: bool) -> None:
        if self._monitor is not None:
            self._monitor.set_busy(url, busy)

    def _revive_engines(self) -> None:
        """外していた ENGINE が monitor で応答していれば、合成に戻す。"""
        if self._monitor is None or not self._removed:
            return
        with self._engine_lock:
            for url in [u for u in self._removed if self._monitor.is_alive(u)]:
                self._removed.discard(url)
                if url not in self._allowed_engine_urls:
                    continue
                self._active_engine_urls.add(url)
                self._alive_engines += 1
                self._engine_pool.add(url)

    def _playback_loop(self) -> None:
        while (job := self._playback.get()) is not None:
            if isinstance(job, _VoiceBarrier):
                job.done.set()
                continue
            wav, file, text, index, offset, char_offset, char_total = job
            if self._play:
                self._notify_progress(
                    "play_start", file, text=text, char_offset=char_offset,
                    char_total=char_total, duration=_bytes_duration(wav),
                )
                try:
                    began = self.timeline.now()
                    played = self._play_one(wav)
                    self.timeline.add(
                        "speaker_play", t=began, end=round(self.timeline.now(), 3),
                        file=file, chunk=index, offset=offset, failed=not played,
                    )
                finally:
                    self._notify_progress("play_stop", file)

    def _notify_progress(
        self, kind: str, file: str, *, text: str = "", engine: str = "",
        char_offset: int = 0, char_total: int = 0, duration: float = 0.0,
    ) -> None:
        callback = self.on_progress
        if callback is not None:
            talent_id = file.removesuffix(".wav").partition("_")[2]
            callback(VoiceProgress(
                kind, talent_id, self._names.get(talent_id, talent_id), text, engine,
                file=file, timestamp=time.monotonic(), char_offset=char_offset,
                char_total=char_total, duration=duration,
            ))

    def _play_one(self, wav: bytes) -> bool:
        # 再生に失敗しても、スレッドを止めない（止まると以降の発言が読まれない）。デバイスが一瞬使えない場合に備え、1 回だけやり直す
        for attempt in range(2):
            if self._cancelled.is_set():
                return False
            try:
                if winsound is not None:
                    winsound.PlaySound(wav, winsound.SND_MEMORY)
                else:
                    _play_with_command(self._player, wav, self._register_player)
                return True
            except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
                if self._cancelled.is_set():
                    return False
                if attempt == 0:
                    time.sleep(0.3)
                    continue
                print(f"[voice] 再生に失敗したので、この音声を飛ばします（wav は保存済み）: {exc}", file=sys.stderr)
            finally:
                with self._player_lock:
                    self._player_process = None
        return False
