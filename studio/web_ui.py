"""Gradio chat display helpers for MultiRoleStudioWeb (design.md §6.3, §8.3)."""

from __future__ import annotations

import sys
import threading
import re
import time
import unicodedata
from dataclasses import dataclass, field
from html import escape
from pathlib import Path
from queue import Queue
from typing import Any, Generator, Iterable, Iterator

import gradio as gr

from studio.assistants import MockAssistant
from studio.bindings import DIRECT_SLOT
from studio.display import format_session_end_lines, format_step_metrics_line, SPEAKER_EMOJIS
from studio.engine import EngineEvent, SessionEngine
from studio.image_input import IMAGE_SUFFIXES, ImageInputError, describe_images
from studio.loader import (
    SessionContext,
    available_workflows_for_org,
    list_organizations,
    list_workflows,
    load_session_context,
    read_attachment_files,
    workflow_available_for_org,
)
from studio.rag_ui import last_injection_markdown
from studio.validation import StudioValidationError
from studio.voice import (
    DEFAULT_BASE_URL,
    AudioRelay,
    AudioSegment,
    VoiceReader,
    credit_text,
    engine_available,
    engine_monitor,
    load_voice_dictionary,
    load_voice_mapping,
    load_voice_roles,
    load_wav_array,
    parse_voicevox_urls,
    silent_talents_note,
    voice_statuses,
)
from studio.voice_regen import missing_audio_files, regenerate_audio
from studio.voice_timeline import (
    RegenerationTimeline, live_iframe_html, regeneration_iframe_html, register_regeneration_timeline,
    replay_data, replay_iframe_html, unregister_regeneration_timeline,
)
from studio.voice_engines import EngineConfigError, expand_engine_spec
from web_input_utils import normalize_uploaded_files

DIRECT_WORKFLOW_LABEL = "直接送信（全ロール）"
DIRECT_WORKFLOW_VALUE = ""

UIUpdate = tuple[list[dict[str, str]], str, bool, str, bool]

IDLE_STATUS = "待機中（メッセージを入力してください）"
# ストリーミングのチャンクごとに画面を更新すると、ブラウザの描画が追いつかず状態や入力欄が遅れるので、この間隔で間引く
CHUNK_UI_INTERVAL = 0.2
FILE_ONLY_DEFAULT = "添付ファイルの内容を要約してください。"
REPLY_FILE_ONLY_DEFAULT = "添付しました。"
VOICE_SWITCH_PATTERN = re.compile(
    r"(?:音声設定|読み上げ設定|読み上げ|音声)\s*(?:[:：=]\s*)?(on|off|オン|オフ|有効|無効|1|0)(?=\s|$)",
    re.IGNORECASE,
)


def workflow_dropdown_choices(root: Path) -> list[tuple[str, str]]:
    return [(DIRECT_WORKFLOW_LABEL, DIRECT_WORKFLOW_VALUE)] + [
        (wf_id, wf_id) for wf_id in list_workflows(root)
    ]


def organizations_with_workflow(root: Path, workflow_id: str) -> list[str]:
    return [
        org_id
        for org_id in list_organizations(root)
        if workflow_available_for_org(root, org_id, workflow_id)
    ]


def workflow_unavailable_hint(root: Path, org_id: str, workflow_id: str) -> str:
    others = [
        oid for oid in organizations_with_workflow(root, workflow_id) if oid != org_id
    ]
    lines = [
        f"ワークフロー `{workflow_id}` は組織 `{org_id}` では未設定です。",
        "設定タブの `workflow_bindings` に追加してください。",
    ]
    if others:
        lines.append(f"設定済みの組織: {', '.join(f'`{o}`' for o in others)}")
    return "\n".join(lines)


def workflow_unavailable_note(root: Path, org_id: str, workflow_id: str) -> str:
    return f"**⚠️ ワークフロー未設定**\n\n{workflow_unavailable_hint(root, org_id, workflow_id)}"


def workflow_dropdown_choices_for_org(root: Path, org_id: str) -> list[tuple[str, str]]:
    """Chat tab: show only workflows executable by the selected organization."""
    choices: list[tuple[str, str]] = [(DIRECT_WORKFLOW_LABEL, DIRECT_WORKFLOW_VALUE)]
    choices.extend((wf_id, wf_id) for wf_id in available_workflows_for_org(root, org_id))
    return choices


def resolve_workflow_value_for_org(
    root: Path,
    org_id: str,
    current_value: str | None = None,
) -> str:
    normalized = current_value or ""
    if normalized:
        if normalized in list_workflows(root) and workflow_available_for_org(root, org_id, normalized):
            return normalized
    elif workflow_available_for_org(root, org_id, None):
        return DIRECT_WORKFLOW_VALUE

    default_wf = _org_default_workflow(root, org_id)
    if default_wf and workflow_available_for_org(root, org_id, default_wf):
        return default_wf
    return DIRECT_WORKFLOW_VALUE


def _org_default_workflow(root: Path, org_id: str) -> str:
    if not org_id:
        return ""
    try:
        from studio.config_store import load_config

        org = load_config("organization", org_id, root)
        return str(org.get("default_workflow") or "").strip()
    except (ValueError, OSError, KeyError):
        return ""


def initial_workflow_for_org(root: Path, org_id: str, requested: str | None = None) -> str:
    """起動時の選択。指定（--workflow）→ 組織の default_workflow → 直接送信 の順。"""
    for candidate in (requested, _org_default_workflow(root, org_id)):
        if candidate and workflow_available_for_org(root, org_id, candidate):
            return candidate
    return DIRECT_WORKFLOW_VALUE


def workflow_dropdown_for_org(
    root: Path,
    org_id: str,
    current_value: str | None = None,
) -> tuple[list[tuple[str, str]], str]:
    choices = workflow_dropdown_choices_for_org(root, org_id)
    value = resolve_workflow_value_for_org(root, org_id, current_value)
    allowed = {item_value for _, item_value in choices}
    if value not in allowed:
        value = DIRECT_WORKFLOW_VALUE
    return choices, value


def upload_limits_from_config(studio_config: dict | None) -> dict[str, int]:
    limits = (studio_config or {}).get("upload_limits")
    if isinstance(limits, dict):
        return limits
    return {}


def gradio_file_paths(files) -> list[Path]:
    return [Path(path) for path in normalize_uploaded_files(files)]


def resolve_user_input_with_attachments(
    user_text: str,
    files,
    limits: dict[str, int],
) -> tuple[str, str, str, list[str]]:
    """Resolve prompt text, chat display text, attachment context, and file names."""
    text = (user_text or "").strip()
    paths = gradio_file_paths(files)
    attachment_context = ""
    attachment_names: list[str] = []

    if paths:
        attachment_context, report = read_attachment_files(paths, limits)
        if not report.ok:
            raise StudioValidationError(report.errors)
        attachment_names = [path.name for path in paths]

    if not text and attachment_names:
        text = FILE_ONLY_DEFAULT

    if not text:
        return "", "", "", []

    display = text
    if attachment_names:
        display = f"{text}\n\n📎 添付: {', '.join(attachment_names)}"

    return text, display, attachment_context, attachment_names


def resolve_reply_with_attachments(
    user_text: str,
    files,
    limits: dict[str, int],
) -> tuple[str, str, str, list[str]]:
    """質問への返答用。返答文、チャット表示、追加する添付内容、ファイル名を返す。"""
    reply = (user_text or "").strip()
    paths = gradio_file_paths(files)
    attachment_context = ""
    attachment_names: list[str] = []

    if paths:
        attachment_context, report = read_attachment_files(paths, limits)
        if not report.ok:
            raise StudioValidationError(report.errors)
        attachment_names = [path.name for path in paths]

    if not reply and attachment_names:
        reply = REPLY_FILE_ONLY_DEFAULT

    display = reply
    if reply and attachment_names:
        display = f"{reply}\n\n📎 添付: {', '.join(attachment_names)}"

    return reply, display, attachment_context, attachment_names


def _append_attachment_context(session: "WebSession", attachment_context: str) -> None:
    state = session.engine.state if session.engine is not None else None
    if state is None or not attachment_context:
        return
    state.attachment_context = (
        f"{state.attachment_context}\n\n{attachment_context}" if state.attachment_context else attachment_context
    )


def _voice_credits(ctx: SessionContext) -> dict[str, str]:
    """人材 ID → 「エンジン名: キャラ名」や「声なし」などの表記。読めないときは空。"""
    try:
        return {tid: status.text for tid, status in voice_statuses(ctx.root, ctx.org_id).items()}
    except (OSError, ValueError):
        return {}


def talents_markdown(ctx: SessionContext) -> str:
    voices = _voice_credits(ctx)
    roles: dict[str, list[str]] = {}
    for slot, ids in (getattr(ctx, "slot_bindings", None) or {}).items():
        if slot == DIRECT_SLOT:
            continue
        for tid in ids:
            roles.setdefault(tid, []).append(slot)
    ids = ctx.org.get("talent_ids") or []
    names = {tid: ctx.talents.get(tid, {}).get("name", tid) for tid in ids}
    return _participant_markdown(ids, names, ctx.model_mapping, roles, voices)


def _participant_markdown(
    ids: Iterable[str],
    names: dict[str, str],
    models: dict[str, dict[str, Any]],
    roles: dict[str, list[str]],
    voices: dict[str, str],
) -> str:
    lines = ["**参加人材**", ""]
    for talent_id in ids:
        name = names.get(talent_id, talent_id)
        mapping = models.get(talent_id, {})
        assistant = mapping.get("assistant", "?")
        model = mapping.get("model")
        model_part = f" / {model}" if model else ""
        line = f"- {name} (`{talent_id}`)"
        if talent_id in roles:
            line += f"<br>　　{escape(', '.join(roles[talent_id]))}"
        line += f"<br>　　{escape(assistant)}{escape(model_part)}"
        if talent_id in voices:
            # 読み上げチェックが ON のときだけ CSS（studio-voice-credit）で見せる。改行も span の中に入れて、非表示時に空行を残さない
            line += f'<span class="studio-voice-credit"><br>　　{escape(voices[talent_id])}</span>'
        lines.append(line)
    if len(lines) == 2:
        lines.append("（なし）")
    return "\n".join(lines)


@dataclass
class PendingInteraction:
    kind: str
    event: EngineEvent
    generator: Iterator[EngineEvent]


@dataclass
class ChatEventRenderer:
    """Convert engine events into Gradio Chatbot messages (type='messages')."""

    messages: list[dict[str, str]] = field(default_factory=list)
    _emoji_map: dict[str, str] = field(default_factory=dict)
    _active_idx: int | None = None
    _active_placeholder: str = ""
    _last_display_name: dict[str, str] = field(default_factory=dict)
    last_done_idx: int | None = None

    def copy_messages(self) -> list[dict[str, str]]:
        return [dict(message) for message in self.messages]

    def add_user(self, text: str) -> None:
        self.messages.append({"role": "user", "content": text})

    def _emoji_for(self, talent_id: str) -> str:
        if talent_id not in self._emoji_map:
            self._emoji_map[talent_id] = SPEAKER_EMOJIS[len(self._emoji_map) % len(SPEAKER_EMOJIS)]
        return self._emoji_map[talent_id]

    def _assistant_header(self, display_name: str, talent_id: str) -> str:
        return f"{self._emoji_for(talent_id)} **{display_name}**"

    def _start_assistant_bubble(self, display_name: str, talent_id: str, *, placeholder: str = "") -> None:
        self._last_display_name[talent_id] = display_name
        header = self._assistant_header(display_name, talent_id)
        body = f"\n\n{placeholder}" if placeholder else ""
        self.messages.append({"role": "assistant", "content": f"{header}{body}"})
        self._active_idx = len(self.messages) - 1
        self._active_placeholder = placeholder

    def _append_active(self, text: str) -> None:
        if self._active_idx is None:
            return
        content = self.messages[self._active_idx]["content"]
        if self._active_placeholder:
            content = content.removesuffix(self._active_placeholder)
            self._active_placeholder = ""
        self.messages[self._active_idx]["content"] = content + text

    def _replace_placeholder(self, text: str) -> None:
        if self._active_idx is None or not self._active_placeholder:
            return
        content = self.messages[self._active_idx]["content"]
        self.messages[self._active_idx]["content"] = content.removesuffix(self._active_placeholder) + text
        self._active_placeholder = text

    def _set_active_body(
        self,
        display_name: str,
        talent_id: str,
        text: str,
        metrics: str = "",
    ) -> None:
        header = self._assistant_header(display_name, talent_id)
        footer = f"\n\n_{metrics}_" if metrics else ""
        if self._active_idx is not None:
            self.messages[self._active_idx]["content"] = f"{header}\n\n{text}{footer}"
            self.last_done_idx = self._active_idx
        else:
            self.messages.append({"role": "assistant", "content": f"{header}\n\n{text}{footer}"})
            self.last_done_idx = len(self.messages) - 1
        self._active_idx = None

    def _add_system_note(self, text: str) -> None:
        note = {"role": "assistant", "content": f"_{text}_"}
        if self._active_idx is not None:
            self.messages.insert(self._active_idx, note)
            self._active_idx += 1
            if self.last_done_idx is not None and self.last_done_idx >= self._active_idx - 1:
                self.last_done_idx += 1
        else:
            self.messages.append(note)

    def add_note(self, text: str) -> None:
        self._add_system_note(text)

    def apply(self, event: EngineEvent) -> str | None:
        if event.type == "session_start":
            payload = event.payload
            wf = payload.get("workflow") or DIRECT_WORKFLOW_LABEL
            resumed = payload.get("resumed_from")
            branch = f"（`{resumed}` から再開）" if resumed else ""
            self._add_system_note(
                f"セッション開始 `{payload.get('session_id')}` — "
                f"{payload.get('org')} / {wf}{branch}"
            )
            return None

        if event.type == "phase_start" and not event.payload.get("phase_end"):
            phase_type = event.payload.get("phase_type", "serial")
            iteration = event.payload.get("iteration")
            suffix = f"（反復 {iteration}）" if iteration else ""
            self._add_system_note(f"phase: {phase_type}{suffix}")
            return None

        if event.type == "loop_check":
            payload = event.payload
            self._add_system_note(
                f"loop 反復 {payload.get('iteration')}: "
                f"{payload.get('exit_type')} → {payload.get('result')}"
            )
            return None

        if event.type == "step_start":
            payload = event.payload
            self._start_assistant_bubble(
                payload.get("display_name", payload.get("talent_id", "?")),
                payload.get("talent_id", "?"),
                placeholder="回答を待っています…",
            )
            return None

        if event.type == "receiving":
            self._replace_placeholder("回答を受信中…")
            return None

        if event.type == "chunk":
            self._append_active(event.payload.get("text", ""))
            return None

        if event.type == "step_done":
            payload = event.payload
            if payload.get("desk_raw_response"):
                if self._active_idx is not None:
                    self.messages.pop(self._active_idx)
                    self._active_idx = None
                    self._active_placeholder = ""
                return None
            metrics = format_step_metrics_line(payload)
            talent_id = payload.get("talent_id", "?")
            display_name = payload.get("display_name") or self._last_display_name.get(talent_id, talent_id)
            self._set_active_body(display_name, talent_id, payload.get("text", ""), metrics=metrics)
            return None

        if event.type == "desk_speech":
            payload = event.payload
            talent_id = payload.get("talent_id", "?")
            display_name = payload.get("display_name") or self._last_display_name.get(talent_id, talent_id)
            self._set_active_body(display_name, talent_id, payload.get("text", ""))
            return None

        if event.type == "notice":
            self._add_system_note(str(event.payload.get("text") or ""))
            return None

        if event.type == "step_error":
            payload = event.payload
            self._replace_placeholder("回答を取得できませんでした")
            self._add_system_note(f"❌ {payload.get('talent_id')}: {payload.get('error')}")
            self._active_idx = None
            return None

        if event.type == "session_done":
            for line in format_session_end_lines(event.payload):
                if line.strip():
                    self._add_system_note(line.strip())
            return None

        if event.type == "await_text":
            payload = event.payload
            if payload.get("interrupt"):
                speaker = payload.get("prior_speaker", "AI")
                prior = payload.get("prior_text", "")
                hint = f"**{speaker}** からの質問に答えてください。"
                if prior:
                    hint = f"{hint}\n\n--- 直前の発言 ---\n{prior}"
                self._add_system_note(hint)
                return "await_text"
            self._replace_placeholder("入力を待っています…")
            briefing = payload.get("briefing") or ""
            name = payload.get("display_name", payload.get("talent_id", "human"))
            hint = f"**{name}** として発言してください。"
            if briefing:
                hint = f"{hint}\n\n{briefing}"
            self._add_system_note(hint)
            return "await_text"

        if event.type == "await_choice":
            prompt = event.payload.get("prompt", "続けますか？")
            self._add_system_note(f"{prompt}（続行 / 終了）")
            return "await_choice"

        return None


@dataclass
class WebSession:
    root: Path
    org_id: str = ""
    workflow_id: str | None = None
    stream: bool = True
    temperature: float = 0.7
    user_context: bool = True
    user_context_rag: bool = True
    ui_settings: dict[str, bool] = field(default_factory=dict)
    logged_ui_settings: dict[str, bool] = field(default_factory=dict)
    engine: SessionEngine | None = None
    pending: PendingInteraction | None = None
    renderer: ChatEventRenderer = field(default_factory=ChatEventRenderer)
    voicevox_url: str = DEFAULT_BASE_URL
    voicevox_url_from_config: bool = False
    voice_engine_configured: tuple[str, ...] | None = None
    mapping_profile: str | None = None
    # スレッドを持つため gr.State の deepcopy 後に遅延生成する
    voice: VoiceReader | None = None
    relay: AudioRelay | None = None
    voice_enabled: bool = False
    voice_requested: bool = False
    voice_org: str = ""
    voice_stack: list[tuple[VoiceReader | None, str, tuple[str, ...] | None, bool | None]] = field(default_factory=list)
    participant_entry: str = ""
    called_participants: list[str] = field(default_factory=list)
    participants_dirty: bool = False
    # None: UI チェックボックス準拠 / True: 読み上げ許可 / False: 読み上げ停止
    director_voice_override: bool | None = None
    published_playing: int | tuple[int | None, float, float] | None = None
    playing_seq: int = 0
    published_timing: str = ""
    # 再開したセッションの ID。タイミング記録があれば、チャット画面で再生できる
    replay_session_id: str = ""
    # ユーザー入力の wav など、再生に必要な音声が揃っているか（再開時の再生成待ち）
    replay_audio_ready: bool = True
    replay_regeneration_token: str = ""
    replay_regeneration_notice: str = ""
    # reset_chat のたびに増やす。実行中だった古い生成が、新しい画面を上書きしないための印
    epoch: int = 0
    # 読み上げ関連の部品（LED・プレーヤー・止めるボタン）の、最後に送った表示状態
    reading_ui_shown: bool | None = None
    published_led: str = ""

    def replay_chart_shown(self) -> bool:
        return self.published_timing.startswith("replay")

    def live_chart_shown(self) -> bool:
        return bool(self.published_timing) and not self.published_timing.startswith("replay")

    def add_called_participants(self, ctx: SessionContext) -> None:
        name = escape(str(ctx.org.get("name") or ctx.org_id))
        workflow = escape(str((ctx.workflow or {}).get("name") or ctx.workflow_id or "直接送信"))
        roster = talents_markdown(ctx).removeprefix("**参加人材**\n\n")
        section = f"**呼び出し先: {name} / {workflow}**\n\n{roster}"
        if section not in self.called_participants:
            self.called_participants.append(section)
            self.participants_dirty = True

    def participants_update(self):
        if not self.participants_dirty:
            return gr.update()
        self.participants_dirty = False
        return self.participants_markdown()

    def participants_markdown(self) -> str:
        return "\n\n".join([self.participant_entry, *self.called_participants])

    def restore_called_participants(self, session_id: str) -> None:
        from studio.session_report import read_jsonl, session_log_path
        from studio.session_resume import load_effective_records

        for record in load_effective_records(self.root, session_id):
            if record.get("type") != "secretary_handoff":
                continue
            child_id = record.get("child_session_id")
            if not isinstance(child_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", child_id):
                self.renderer.add_note("⚠️ 呼び出し先の参加人材を復元できません: セッション ID が不正です。")
                continue
            try:
                child_records = read_jsonl(session_log_path(self.root, child_id))
            except (OSError, ValueError) as exc:
                self.renderer.add_note(f"⚠️ 呼び出し先 {child_id} の参加人材を復元できません: {exc}")
                continue
            meta = next((item for item in child_records if item.get("type") == "session_meta"), None)
            if meta is None:
                self.renderer.add_note(f"⚠️ 呼び出し先 {child_id} の参加人材の記録がありません。")
                continue
            names = meta.get("talents") or {}
            labels = meta.get("voices") or {}
            engines = meta.get("voice_engines") or {}
            voices = {tid: credit_text(engines.get(tid), label) for tid, label in labels.items()}
            try:
                audio_records = read_jsonl(self.root / "sessions" / "audio" / child_id / "timeline.jsonl")
            except (OSError, ValueError) as exc:
                self.renderer.add_note(f"⚠️ 呼び出し先 {child_id} の音声クレジットを復元できません: {exc}")
                audio_records = []
            for item in audio_records:
                talent_id = item.get("talent_id")
                if item.get("kind") == "utterance_text" and talent_id in names and talent_id not in voices:
                    voices[talent_id] = credit_text(engines.get(talent_id), "")
            roster = _participant_markdown(
                names, names, meta.get("models") or {}, meta.get("roles") or {}, voices,
            ).removeprefix("**参加人材**\n\n")
            org = escape(str(meta.get("organization") or record.get("organization") or "?"))
            workflow = escape(str(meta.get("workflow") or "直接送信"))
            section = f"**呼び出し先: {org} / {workflow}（記録）**\n\n{roster}"
            if section not in self.called_participants:
                self.called_participants.append(section)
                self.participants_dirty = True

    def close_voice(self) -> None:
        voice, relay = self.voice, self.relay
        self.voice = None
        self.voice_enabled = False
        self.voice_requested = False
        if voice is not None:
            voice.close(wait=False)
        for saved, _, _, _ in self.voice_stack:
            if saved is not None:
                saved.close(wait=False)
        self.voice_stack.clear()
        if relay is not None:
            relay.clear()

    def configure_voice(self, enabled: bool, *, org_id: str | None = None, session_id: str | None = None) -> str:
        """読み上げを有効化し、設定ファイル由来の ENGINE は保存後に更新する。"""
        self.voice_requested = enabled
        self.voice_enabled = False
        if not enabled:
            return ""
        org_id = org_id or (self.engine.ctx.org_id if self.engine is not None else self.org_id)
        if self.voicevox_url_from_config:
            try:
                self.voicevox_url = expand_engine_spec(None, self.root, DEFAULT_BASE_URL)
            except EngineConfigError as exc:
                return f"VOICEVOX ENGINE 設定を読み込めません: {exc}"

        note = ""
        configured = parse_voicevox_urls(self.voicevox_url)
        reload_engines = self.voice is None or (
            self.voicevox_url_from_config and tuple(configured) != self.voice_engine_configured
        )
        if reload_engines:
            mapping = load_voice_mapping(self.root, org_id)
            if not mapping:
                self.voice_enabled = self.relay is not None
                return f"組織 {org_id} に声のある人材（人材の voice か voice_mapping.json）がいないため読み上げません"
            urls = [url for url in configured if engine_available(url)]
            if not urls:
                self.voice_enabled = self.relay is not None
                return f"VOICEVOX ({self.voicevox_url}) に接続できないため読み上げません"
            skipped = [url for url in configured if url not in urls]
            if skipped:
                note = f"接続できない VOICEVOX を外しました: {', '.join(skipped)}"
            monitor = engine_monitor(configured)
            monitor.start()

            if self.voice is None:
                relay = self.relay or AudioRelay()

                def push_segment(segment: AudioSegment) -> None:
                    relay.push(segment, voice.tags.get(segment.path), timeline=voice.timeline)

                def finish_utterance(path: Path) -> None:
                    voice.tags.pop(path, None)

                voice = VoiceReader(
                    self.root,
                    mapping,
                    base_url=urls,
                    play=False,
                    dictionary=load_voice_dictionary(self.root, org_id),
                    roles=load_voice_roles(self.root, org_id),
                    on_utterance=finish_utterance,
                    on_segment=push_segment,
                    monitor=monitor,
                    standby=skipped,
                    reload_enabled_engines=self.voicevox_url_from_config,
                )
                state = self.engine.state if self.engine is not None else None
                self.voice = voice
                self.relay = relay
                relay.timeline = voice.timeline
                if session_id:
                    self.voice.begin_session(session_id)
                elif state is not None and state.logger is not None:
                    self.voice.begin_session(state.logger.session_id)
            else:
                self.voice.update_engine_urls(urls, standby=skipped, monitor=monitor)
            self.voice_engine_configured = tuple(configured)
            self.voice_org = org_id
        self.voice_enabled = self.director_voice_override is not False
        silent = silent_talents_note(self.root, org_id)
        if silent:
            note = (note + "\n" if note else "") + silent
        if self.director_voice_override is False:
            return (note + "\n" if note else "") + "ディレクター設定により読み上げ停止中です"
        return note

    def _is_director_talent(self, talent_id: str) -> bool:
        if self.engine is None or self.engine.ctx is None:
            return False
        bindings = self.engine.ctx.slot_bindings or {}
        return talent_id in (bindings.get("director") or [])

    def _extract_voice_switch(self, text: str) -> bool | None:
        normalized = unicodedata.normalize("NFKC", text or "")
        m = VOICE_SWITCH_PATTERN.search(normalized)
        if not m:
            return None
        token = m.group(1).lower()
        if token in ("on", "オン", "有効", "1"):
            return True
        if token in ("off", "オフ", "無効", "0"):
            return False
        return None

    def _apply_director_voice_switch(self, event: EngineEvent) -> None:
        if event.type != "step_done":
            return
        talent_id = event.payload.get("talent_id", "")
        if not talent_id or not self._is_director_talent(talent_id):
            return
        text = event.payload.get("text", "")
        switch = self._extract_voice_switch(text)
        if switch is None:
            normalized = unicodedata.normalize("NFKC", text)
            if "音声設定" in normalized or "読み上げ設定" in normalized:
                self.renderer.add_note(
                    "音声設定コマンドを解釈できませんでした（例: 音声設定: ON / 音声設定: OFF）"
                )
            return
        self.director_voice_override = switch
        self.voice_enabled = bool(switch and self.voice is not None)
        state_text = "ON" if switch else "OFF"
        self.renderer.add_note(f"ディレクター指示で読み上げを {state_text} に切替えました")

    def feed_voice(self, event: EngineEvent) -> None:
        if event.type == "desk_voice_enter" and self.voice_requested:
            if self.voice is not None:
                self.voice.drain()
            operation = event.payload["operation"]
            if operation == "call":
                self.voice_stack.append((self.voice, self.voice_org, self.voice_engine_configured, self.director_voice_override))
            elif self.voice is not None:
                self.voice.close()
            self.voice = None
            self.voice_engine_configured = None
            self.director_voice_override = None
            note = self.configure_voice(True, org_id=event.payload["context"].org_id, session_id=event.payload["session_id"])
            if note:
                self.renderer.add_note(f"⚠️ {note}")
            return
        if event.type == "desk_voice_exit" and self.voice_stack:
            saved = self.voice_stack[-1]
            if self.voice is not None:
                self.voice.close()
            if not self.voice_stack or self.voice_stack[-1] is not saved:
                return
            self.voice, self.voice_org, self.voice_engine_configured, self.director_voice_override = saved
            self.voice_enabled = self.voice_requested and self.director_voice_override is not False
            if self.relay is not None and self.voice is not None:
                self.relay.timeline = self.voice.timeline
            self.voice_stack.pop()
            return
        self._apply_director_voice_switch(event)
        if self.voice is not None and (self.voice_enabled or event.type == "turn_start"):
            tag = self.renderer.last_done_idx if event.type in ("step_done", "desk_speech") else None
            self.voice.handle(event, tag)
            if event.type == "step_start" and self.stream and self.voice_enabled:
                self.voice.begin_stream_speech(event.payload["talent_id"])
        elif self.voice is not None and event.type in ("step_done", "step_error"):
            self.voice.discard_stream_speech()

    def _attach_stream_speech(self, engine: SessionEngine) -> None:
        def on_chunk(talent_id: str, text: str) -> None:
            voice = self.voice
            if self.engine is engine and self.stream and self.voice_enabled and voice is not None:
                voice.stream_speech_chunk(talent_id, text)

        engine.on_stream_chunk = on_chunk

    def mark_turn_end(self) -> None:
        if self.voice is not None:
            self.voice.mark_turn_end()

    def close_engine(self) -> str:
        if self.engine is None or self.engine.state is None or not self.engine.state.started:
            return ""
        end_event = self.engine.finish()
        lines = format_session_end_lines(end_event.payload)
        return "\n".join(line.strip() for line in lines if line.strip())

    def reset_chat(self) -> str:
        self.epoch += 1
        summary = self.close_engine()
        self.close_voice()
        self.director_voice_override = None
        self.replay_session_id = ""
        self.replay_audio_ready = True
        self.replay_regeneration_token = ""
        self.replay_regeneration_notice = ""
        self.published_timing = ""
        self.published_playing = None
        self.reading_ui_shown = None
        self.engine = None
        self.pending = None
        self.renderer = ChatEventRenderer()
        self.logged_ui_settings = {}
        self.participant_entry = ""
        self.called_participants.clear()
        self.participants_dirty = False
        return summary

    def save_ui_settings(self) -> None:
        state = self.engine.state if self.engine is not None else None
        if state is not None and state.logger is not None and self.ui_settings != self.logged_ui_settings:
            state.logger.log_ui_settings(self.ui_settings)
            self.logged_ui_settings = dict(self.ui_settings)

    def load_context(self, org_id: str, workflow_value: str) -> SessionContext:
        workflow_id = workflow_value or None
        return load_session_context(
            org_id, self.root, workflow_id=workflow_id, mapping_profile=self.mapping_profile
        )

    def ensure_engine(self, org_id: str, workflow_value: str, stream: bool, temperature: float) -> None:
        workflow_id = workflow_value or None
        if (
            self.engine is not None
            and self.org_id == org_id
            and self.workflow_id == workflow_id
        ):
            self.stream = stream
            self.temperature = temperature
            if self.engine.state is not None:
                self.engine.state.stream = stream
                self.engine.state.temperature = temperature
            return

        self.reset_chat()
        ctx = self.load_context(org_id, workflow_value)
        MockAssistant.reset()
        from studio.desk_session import create_session_engine

        self.engine = create_session_engine(ctx)
        self._attach_stream_speech(self.engine)
        self.participant_entry = talents_markdown(ctx)
        self.participants_dirty = True
        self.org_id = org_id
        self.workflow_id = workflow_id
        self.stream = stream
        self.temperature = temperature

    def resume_branch(
        self,
        resumed,
        ctx: SessionContext,
        *,
        stream: bool,
        temperature: float,
        user_context: bool = True,
        user_context_rag: bool = True,
    ) -> None:
        import time

        from studio.engine import EngineState, SessionEngine
        from studio.session_resume import ResumedSession
        from studio.user_context import resolve_user_context
        from studio.user_context_rag import session_rag_enabled

        if not isinstance(resumed, ResumedSession):
            raise TypeError("resumed must be ResumedSession")
        uc_resolution = resolve_user_context(
            ctx.root,
            ctx.studio_config,
            no_user_context=not user_context,
        )
        rag_enabled = session_rag_enabled(
            ctx.studio_config,
            no_user_context=not user_context,
            no_user_context_rag=not user_context_rag,
        )
        self.user_context_rag = user_context_rag
        self.user_context = user_context
        self.reset_chat()
        self.org_id = resumed.org_id
        self.workflow_id = resumed.workflow_id
        self.stream = stream
        self.temperature = temperature
        self.renderer = ChatEventRenderer()
        self.renderer.messages = list(resumed.replay_messages)
        self.renderer.messages.append(
            {
                "role": "assistant",
                "content": (
                    f"_再開 `{resumed.parent_session_id}` から。"
                    " 続きを入力してください。_"
                ),
            }
        )
        from studio.desk_session import create_session_engine

        self.engine = create_session_engine(ctx)
        self._attach_stream_speech(self.engine)
        self.participant_entry = talents_markdown(ctx)
        self.restore_called_participants(resumed.parent_session_id)
        self.engine.state = EngineState(
            ctx=ctx,
            logger=None,
            histories=resumed.histories,
            step_number=resumed.step_number,
            stream=stream,
            temperature=temperature,
            user_context_enabled=uc_resolution.enabled,
            user_context_text=uc_resolution.text,
            user_context_rag_enabled=rag_enabled,
            parent_session_id=resumed.parent_session_id,
            follow_up_ready=resumed.follow_up_ready,
            follow_up_context=list(resumed.follow_up_context),
            session_wall_start=time.perf_counter(),
        )


def _regenerate_quietly(
    root: Path, session_id: str, urls: list[str], web: WebSession | None = None,
    progress: RegenerationTimeline | None = None, token: str = "",
) -> None:
    notice = ""
    try:
        result = regenerate_audio(root, session_id, urls=urls, progress=progress)
        if result.failed or result.log_error:
            notice = result.message
    except Exception as exc:
        notice = f"音声の再生成に失敗しました: {exc}"
        print(f"[voice] {notice}", file=sys.stderr)
    finally:
        if token:
            unregister_regeneration_timeline(token)
        if web is not None and web.replay_session_id == session_id and (
            not token or web.replay_regeneration_token == token
        ):
            web.replay_audio_ready = True
            web.replay_regeneration_token = ""
            web.replay_regeneration_notice = notice
            web.published_timing = ""


def apply_session_resume(
    web: WebSession,
    session_id: str,
    *,
    stream: bool,
    temperature: float,
    user_context: bool = True,
    user_context_rag: bool = True,
    ui_settings: dict[str, bool] | None = None,
) -> tuple[
    WebSession,
    list[dict[str, str]],
    str,
    str,
    dict,
    dict,
    str,
    str,
    str,
    str,
]:
    from studio.session_resume import UI_SETTINGS_LABELS, load_resumed_session

    resumed = load_resumed_session(web.root, session_id)
    settings = dict(ui_settings or {})
    settings.update(resumed.ui_settings)
    audio_dir = web.root / "sessions" / "audio" / session_id
    voice_inferred = (
        "voice" not in resumed.ui_settings
        and (audio_dir / "timeline.jsonl").is_file()
        and any(audio_dir.glob("*.wav"))
    )
    if voice_inferred:
        settings["voice"] = True
    workflow_value = resumed.workflow_id or ""
    ctx = load_session_context(
        resumed.org_id, web.root, workflow_id=resumed.workflow_id, mapping_profile=web.mapping_profile
    )
    MockAssistant.reset()
    web.resume_branch(
        resumed,
        ctx,
        stream=settings.get("stream", stream),
        temperature=temperature,
        user_context=settings.get("user_context", user_context),
        user_context_rag=settings.get("user_context_rag", user_context_rag),
    )
    web.ui_settings = settings
    web.replay_session_id = session_id
    missing = missing_audio_files(web.root, session_id)
    web.replay_audio_ready = not missing
    if missing:
        progress = RegenerationTimeline()
        token = register_regeneration_timeline(progress)
        web.replay_regeneration_token = token
        threading.Thread(
            target=_regenerate_quietly,
            args=(web.root, session_id, parse_voicevox_urls(web.voicevox_url), web, progress, token),
            daemon=True,
        ).start()
    choices, wf_value = workflow_dropdown_for_org(web.root, resumed.org_id, workflow_value)
    talents = web.participants_update() if web.participants_dirty else web.participant_entry
    status = (
        f"再開 `{resumed.parent_session_id}` — "
        "メッセージを送ると分岐セッションを開始します"
    )
    msg = (
        f"**再開** — `{resumed.parent_session_id}` をチャットタブに読み込みました。"
        " 続きを入力してください。"
    )
    if missing:
        msg += f" 音声が無い発言 {len(missing)} 件を、バックグラウンドで再生成します。"
    if voice_inferred:
        notice = "読み上げは保存されていないため、音声記録から ON と推定しました（最後の設定は不明）"
        status += f"\n{notice}"
        msg += f" {notice}。"
    missing_settings = [
        label for key, label in UI_SETTINGS_LABELS.items()
        if key not in resumed.ui_settings and not (key == "voice" and voice_inferred)
    ]
    if missing_settings:
        notice = "保存されていない設定は現在値を維持: " + "、".join(missing_settings)
        status += f"\n{notice}"
        msg += f" {notice}。"
    return (
        web,
        web.renderer.copy_messages(),
        status,
        resumed.org_id,
        gr.update(value=resumed.org_id),
        gr.update(choices=choices, value=wf_value),
        talents,
        wf_value,
        "",
        msg,
    )


def _status_from_event(event: EngineEvent) -> str:
    if event.type == "session_start":
        return f"セッション {event.payload.get('session_id')}"
    if event.type == "step_start":
        return f"{event.payload.get('display_name')} の回答を待っています…"
    if event.type == "receiving":
        return f"{event.payload.get('display_name')} の回答を受信中…"
    if event.type == "phase_start" and event.payload.get("phase_type") == "parallel":
        return "並列の回答を待っています…"
    if event.type == "chunk":
        return "応答を出力中…"
    if event.type == "step_done":
        return "応答完了"
    if event.type == "notice":
        return "案内"
    if event.type == "step_error":
        return "エラーが発生しました"
    if event.type == "loop_check":
        payload = event.payload
        if payload.get("result") == "exit":
            return "ループ終了"
        return f"反復 {payload.get('iteration')} 完了"
    if event.type == "session_done":
        return IDLE_STATUS
    return "実行中…"


def _idle_ui(session: WebSession) -> UIUpdate:
    return (
        session.renderer.copy_messages(),
        IDLE_STATUS,
        False,
        "メッセージを入力…",
        False,
    )


def _pending_ui(session: WebSession, kind: str, event: EngineEvent) -> UIUpdate:
    if kind == "await_text":
        if event.payload.get("interrupt"):
            return (
                session.renderer.copy_messages(),
                "質問に答えてください",
                False,
                "回答を入力…",
                False,
            )
        name = event.payload.get("display_name", "human")
        return (
            session.renderer.copy_messages(),
            f"{name} として入力してください",
            False,
            f"{name} として発言…",
            False,
        )
    return (
        session.renderer.copy_messages(),
        "続行または終了を選んでください",
        True,
        "メッセージを入力…",
        False,
    )


def _next_event_with_receiving(
    generator: Iterator[EngineEvent],
    engine: SessionEngine,
    step: EngineEvent,
) -> Iterator[EngineEvent]:
    events: Queue[EngineEvent | BaseException | None] = Queue()
    previous_callback = engine.on_stream_chunk
    signalled = False

    def on_chunk(talent_id: str, text: str) -> None:
        nonlocal signalled
        if text and not signalled and talent_id == step.payload.get("talent_id"):
            signalled = True
            events.put(EngineEvent("receiving", {"display_name": step.payload.get("display_name")}))
        if previous_callback is not None:
            previous_callback(talent_id, text)

    def advance() -> None:
        engine.on_stream_chunk = on_chunk
        try:
            result: EngineEvent | BaseException | None = next(generator, None)
        except BaseException as exc:
            result = exc
        finally:
            if engine.on_stream_chunk is on_chunk:
                engine.on_stream_chunk = previous_callback
        events.put(result)

    threading.Thread(target=advance, daemon=True).start()
    while True:
        item = events.get()
        if isinstance(item, BaseException):
            raise item
        if item is None:
            return
        yield item
        if item.type != "receiving":
            return


def process_events(
    session: WebSession,
    generator: Iterator[EngineEvent],
    first_event: EngineEvent | None = None,
) -> Generator[UIUpdate, None, None]:
    epoch = session.epoch
    event = first_event if first_event is not None else next(generator)
    last_chunk_yield = 0.0
    while True:
        if session.epoch != epoch:
            generator.close()
            return
        if session.ui_settings:
            session.save_ui_settings()
        if event.type == "desk_voice_enter":
            session.add_called_participants(event.payload["context"])
        if event.type == "desk_jump":
            session.logged_ui_settings = {}
        pending_kind = session.renderer.apply(event)
        session.feed_voice(event)
        if pending_kind:
            session.pending = PendingInteraction(pending_kind, event, generator)
            yield _pending_ui(session, pending_kind, event)
            return

        now = time.monotonic()
        if event.type != "chunk" or now - last_chunk_yield >= CHUNK_UI_INTERVAL:
            if event.type == "chunk":
                last_chunk_yield = now
            yield (
                session.renderer.copy_messages(),
                _status_from_event(event),
                False,
                "メッセージを入力…",
                False,
            )

        if event.type == "step_start" and session.stream and session.engine is not None:
            for next_event in _next_event_with_receiving(generator, session.engine, event):
                if next_event.type != "receiving":
                    event = next_event
                    break
                if session.epoch != epoch:
                    return
                session.renderer.apply(next_event)
                yield (
                    session.renderer.copy_messages(),
                    _status_from_event(next_event),
                    False,
                    "メッセージを入力…",
                    False,
                )
            else:
                break
        else:
            try:
                event = next(generator)
            except StopIteration:
                break

    if session.epoch != epoch:
        return
    session.mark_turn_end()
    yield _idle_ui(session)


def resume_after_reply(session: WebSession, reply: str) -> Generator[UIUpdate, None, None]:
    pending = session.pending
    if pending is None:
        return
    session.pending = None
    try:
        event = pending.generator.send(reply)
    except StopIteration:
        session.mark_turn_end()
        yield _idle_ui(session)
        return
    yield from process_events(session, pending.generator, first_event=event)


def run_user_message(
    session: WebSession,
    display_text: str,
    prompt_text: str,
    *,
    org_id: str,
    workflow_value: str,
    stream: bool,
    temperature: float,
    user_context: bool = True,
    user_context_rag: bool = True,
    attachment_context: str = "",
    attachment_names: list[str] | None = None,
    web_search: bool = False,
    voice: bool = False,
) -> Generator[UIUpdate, None, None]:
    session.ensure_engine(org_id, workflow_value, stream, temperature)
    voice_note = session.configure_voice(voice)
    if voice_note:
        session.renderer.add_note(f"⚠️ {voice_note}")
    session.stream = stream
    session.temperature = temperature
    session.user_context = user_context
    session.user_context_rag = user_context_rag
    assert session.engine is not None
    try:
        from studio.loader import load_studio_config

        session.engine.ctx.studio_config = load_studio_config(session.root)
    except StudioValidationError:
        pass
    session.renderer.add_user(display_text)
    yield (
        session.renderer.copy_messages(),
        "実行中…",
        False,
        "メッセージを入力…",
        True,
    )

    generator = session.engine.run_turn(
        prompt_text,
        attachment_context=attachment_context,
        attachments=attachment_names,
        stream=stream,
        temperature=temperature,
        no_user_context=not user_context,
        no_user_context_rag=not user_context_rag,
        web_search=web_search,
    )
    yield from process_events(session, generator)


def handle_chat_submit(
    session: WebSession,
    user_text: str,
    *,
    org_id: str,
    workflow_value: str,
    stream: bool,
    temperature: float,
    user_context: bool = True,
    user_context_rag: bool = True,
    files=None,
    upload_limits: dict[str, int] | None = None,
    web_search: bool = False,
    voice: bool = False,
    image_observer: str | None = None,
) -> Generator[UIUpdate, None, None] | UIUpdate:
    text = (user_text or "").strip()
    limits = upload_limits or {}
    paths = gradio_file_paths(files)
    images = [path for path in paths if path.suffix.lower() in IMAGE_SUFFIXES]

    if session.pending is not None:
        if session.pending.event.payload.get("desk_confirmation") and paths:
            yield (session.renderer.copy_messages(), "呼び出しの確認時には添付できません。依頼内容を入力してください。",
                   False, "回答を入力…", False)
            return
        if images:
            yield (session.renderer.copy_messages(), "画像は会議の回答待ち中には添付できません。次のメッセージで送信してください。",
                   False, "メッセージを入力…", False)
            return
        if session.pending.kind == "await_choice":
            yield (
                session.renderer.copy_messages(),
                "続行または終了ボタンを使ってください",
                True,
                "メッセージを入力…",
                False,
            )
            return
        try:
            reply, reply_display, reply_context, _ = resolve_reply_with_attachments(text, files, limits)
        except StudioValidationError as exc:
            yield (
                session.renderer.copy_messages(),
                exc.format_all(),
                False,
                "メッセージを入力…",
                False,
            )
            return
        if not reply:
            name = session.pending.event.payload.get("display_name", "human")
            yield (
                session.renderer.copy_messages(),
                "発言を入力してください",
                False,
                f"{name} として発言…",
                False,
            )
            return
        _append_attachment_context(session, reply_context)
        session.renderer.add_user(reply_display)
        yield (
            session.renderer.copy_messages(),
            "実行中…",
            False,
            "メッセージを入力…",
            True,
        )
        yield from resume_after_reply(session, reply)
        return

    if images and len(paths) > limits.get("max_files", 5):
        yield (session.renderer.copy_messages(), "添付ファイル数が上限を超えています。", False, "メッセージを入力…", False)
        return

    try:
        prompt_text, display_text, attachment_context, attachment_names = (
            resolve_user_input_with_attachments(text, [str(path) for path in paths if path not in images], limits)
        )
    except StudioValidationError as exc:
        yield (
            session.renderer.copy_messages(),
            exc.format_all(),
            False,
            "メッセージを入力…",
            False,
        )
        return

    if images:
        if not image_observer:
            yield (session.renderer.copy_messages(), "画像の観察役を選んでください。候補がない場合は設定で画像対応モデルを割り当て、ページを再読込してください。", False, "メッセージを入力…", False)
            return
        try:
            if session.engine is not None and session.org_id == org_id and session.workflow_id == (workflow_value or None):
                ctx = session.engine.ctx
            else:
                ctx = session.load_context(org_id, workflow_value)
        except StudioValidationError as exc:
            yield (session.renderer.copy_messages(), exc.format_all(), False, "メッセージを入力…", False)
            return
        if not prompt_text:
            prompt_text = FILE_ONLY_DEFAULT
        yield (session.renderer.copy_messages(), "画像を観察中…", False, "メッセージを入力…", False)
        try:
            description = describe_images(ctx, image_observer, images, prompt_text)
        except ImageInputError as exc:
            yield (session.renderer.copy_messages(), f"画像を処理できません: {exc}", False, "メッセージを入力…", False)
            return
        except Exception as exc:
            yield (
                session.renderer.copy_messages(),
                f"画像の観察に失敗しました（{type(exc).__name__}）。画像入力対応モデルと接続設定を確認してください。",
                False,
                "メッセージを入力…",
                False,
            )
            return
        attachment_names = [path.name for path in paths]
        observer_name = ctx.talents.get(image_observer, {}).get("name", image_observer)
        observation = f"【画像の観察結果（{observer_name}）】\n{description}"
        prompt_text = f"{prompt_text}\n\n{observation}"
        display_text = f"{text or FILE_ONLY_DEFAULT}\n\n📎 添付: {', '.join(attachment_names)}\n\n{observation}"

    if not prompt_text:
        yield (
            session.renderer.copy_messages(),
            "メッセージを入力してください",
            False,
            "メッセージを入力…",
            False,
        )
        return

    yield from run_user_message(
        session,
        display_text,
        prompt_text,
        org_id=org_id,
        workflow_value=workflow_value,
        stream=stream,
        temperature=temperature,
        user_context=user_context,
        user_context_rag=user_context_rag,
        attachment_context=attachment_context,
        attachment_names=attachment_names or None,
        web_search=web_search,
        voice=voice,
    )


_LED_COLORS = {"off": "#555555", "idle": "#2ecc40", "busy": "#ff4136"}
_LED_LABELS = {"off": "未検出", "idle": "待機", "busy": "合成中"}


def engine_led_html(states: list[tuple[str, str]]) -> str:
    """ENGINE ごとの LED（消灯=未検出 / 緑=待機 / 赤=合成中）。ホバーで URL と状態を表示する。"""
    if not states:
        return ""
    leds = "".join(
        f'<span title="{escape(url)}: {_LED_LABELS[state]}" style="display:inline-block;width:14px;height:14px;'
        f"border-radius:50%;margin-right:6px;background:{_LED_COLORS[state]};"
        f'box-shadow:{"none" if state == "off" else "0 0 6px " + _LED_COLORS[state]}"></span>'
        for url, state in states
    )
    return f'<div style="display:flex;align-items:center;gap:4px">VOICEVOX&nbsp;{leds}</div>'


def _playing_update(session: WebSession):
    """再生中の発言番号が変わったときだけ、隠し Textbox へ送る値を返す。"""
    playing = session.relay.playing_tag if session.relay is not None else None
    if playing == session.published_playing:
        return gr.skip()
    session.published_playing = playing
    session.playing_seq += 1
    # 同じ発言番号を続けて送っても change が発火するよう、連番を付ける
    if isinstance(playing, tuple):
        tag, start, end = playing
        if tag is not None:
            return f"{session.playing_seq}:{tag}:{start:.6f}:{end:.6f}"
        return f"{session.playing_seq}:"
    return f"{session.playing_seq}:{'' if playing is None else playing}"


def reading_ui_visible(session: WebSession, voice_on: bool) -> bool:
    """読み上げ関連の部品の表示。読み上げが有効で、タイミング再生（独自のプレーヤー）を出していないときだけ出す。"""
    return bool(voice_on) and not session.replay_chart_shown()


def silent_wav():
    """autoplay 用。長さ 0 だとコンポーネントが前の wav を残すことがあるので 1 サンプルだけ置く。"""
    import numpy as np

    return 16000, np.zeros(1, dtype=np.int16)


def _reading_ui_updates(visible: bool):
    """(LED, プレーヤー, 止めるボタン) の表示。プレーヤーは空の音声に置き換え、表示更新で autoplay が最後の音声を鳴らさないようにする。"""
    return gr.update(visible=visible), gr.update(visible=visible, value=silent_wav()), gr.update(visible=visible)


def reading_ui_toggle_update(session: WebSession, voice_on: bool):
    visible = reading_ui_visible(session, voice_on)
    session.reading_ui_shown = visible
    return _reading_ui_updates(visible)


def voice_tick_update(session: WebSession, show: bool, voice_on: bool, led_states):
    """1 秒ごとの更新 (ライブのチャート, LED, プレーヤー, 止めるボタン, 再生中の発言)。変わらない部品は gr.skip()。

    表示状態の送信はここだけが负う（新規チャット・再開で reading_ui_shown が戻っても、次の周期で合わせ直す）。
    """
    timing = live_timing_update(session, show)
    visible = reading_ui_visible(session, voice_on)
    # ライブのチャートが出ている間は、チャート側の ENGINE の灯と重なるので隠す
    led_html = "" if session.live_chart_shown() else engine_led_html(led_states())
    if visible != session.reading_ui_shown:
        # 表示の作り直しと音声の受け渡しが重なると再生が始まらないので、この周期は音声を渡さない
        session.reading_ui_shown = visible
        led, player, stop = _reading_ui_updates(visible)
        if visible:
            led = gr.update(visible=True, value=led_html)
            session.published_led = led_html
        return timing, led, player, stop, _playing_update(session)
    audio, playing = next_audio_update(session)
    led = gr.skip()
    if visible and led_html != session.published_led:
        led = led_html
        session.published_led = led_html
    return timing, led, audio, gr.skip(), playing


def live_timing_update(session: WebSession, show: bool = True):
    """送信ボタン下のチャート。読み上げ中はライブ、再開したセッションに記録があれば再生を出す。show=False で隠す。"""
    parent_voice = session.voice_stack[0][0] if session.voice_stack else None
    active_voice = parent_voice or (session.voice if session.voice_enabled else None)
    timeline = active_voice.timeline if active_voice is not None else None
    key = (timeline.session_id or "") if timeline is not None else ""
    replay_id = session.replay_session_id
    if not key and replay_id and (session.root / "sessions" / "audio" / replay_id / "timeline.jsonl").is_file():
        key = f"replay:{replay_id}" if session.replay_audio_ready else f"replay-wait:{replay_id}"
    if not show:
        key = ""
    if key == session.published_timing:
        return gr.skip()
    session.published_timing = key
    if not key:
        return gr.update(value="", visible=False)
    if key.startswith("replay-wait:"):
        if session.replay_regeneration_token:
            names = replay_data(session.root, replay_id)["names"]
            return gr.update(
                value=regeneration_iframe_html(
                    session.replay_regeneration_token, parse_voicevox_urls(session.voicevox_url), names
                ),
                visible=True,
            )
        return gr.update(
            value=(
                '<div style="padding:12px 16px;color:#c3cad8;background:#161b26;'
                "border:1px solid #2a3140;border-radius:6px;font-size:14px\">"
                "ユーザー入力を含む音声を準備しています…</div>"
            ),
            visible=True,
        )
    if key.startswith("replay:"):
        try:
            notice = (
                f'<div role="alert">⚠️ {escape(session.replay_regeneration_notice)}</div>'
                if session.replay_regeneration_notice else ""
            )
            return gr.update(value=notice + replay_iframe_html(session.root, replay_id, compact=True), visible=True)
        except FileNotFoundError:
            return gr.update(value="", visible=False)
    if timeline is None or timeline.out_dir is None:
        return gr.update(value="", visible=False)
    ctx = session.engine.ctx if session.engine is not None else None
    names = {
        talent_id: info.get("name")
        for talent_id, info in ((ctx.talents if ctx is not None else None) or {}).items()
        if info.get("name")
    }
    return gr.update(
        value=live_iframe_html(
            key,
            timeline.out_dir,
            engines=parse_voicevox_urls(session.voicevox_url),
            names=names,
        ),
        visible=True,
    )


def next_audio_update(session: WebSession):
    """(gr.Audio, 再生中の発言を知らせる隠し Textbox) の更新。チャット本文は書き換えない。変化がなければ gr.skip()。"""
    if not session.voice_enabled or session.relay is None:
        return gr.skip(), _playing_update(session)
    path = session.relay.next_if_idle()
    audio = load_wav_array(path) if path is not None else gr.skip()
    return audio, _playing_update(session)


def audio_started_update(session: WebSession):
    """ブラウザで再生が始まったとき。待ち時間の起点を再生開始に合わせる。"""
    if session.relay is not None:
        session.relay.started()
    return _playing_update(session)


def audio_finished_update(session: WebSession):
    if session.relay is not None:
        session.relay.finished()
    return next_audio_update(session)


def stop_reading_update(session: WebSession):
    """読み上げを止める。待ち行列と合成待ちを捨て、ブラウザ側の再生も止める。次の送信で読み上げは再開する。

    プレーヤーの表示は変えない（隠すと、再開しても voice_tick_update が再表示しない）。
    """
    session.close_voice()
    return gr.update(value=silent_wav()), _playing_update(session)


def handle_choice(
    session: WebSession,
    choice: str,
) -> Generator[UIUpdate, None, None] | UIUpdate:
    if session.pending is None or session.pending.kind != "await_choice":
        yield (
            session.renderer.copy_messages(),
            "選択待ちではありません",
            False,
            "メッセージを入力…",
            False,
        )
        return
    yield from resume_after_reply(session, choice)


def last_rag_injection_preview(session: WebSession) -> str:
    if session.engine is None or session.engine.state is None:
        return last_injection_markdown(())
    return last_injection_markdown(session.engine.state.last_context_chunks)


def load_org_panel(
    root: Path, org_id: str, workflow_value: str, mapping_profile: str | None = None
) -> tuple[str, str]:
    try:
        ctx = load_session_context(
            org_id, root, workflow_id=workflow_value or None, mapping_profile=mapping_profile
        )
        return talents_markdown(ctx), ""
    except StudioValidationError as exc:
        detail = exc.format_all()
        return (
            f"**参加人材**\n\n"
            f"組織 `{org_id}` の読み込みに失敗しました。\n\n"
            f"```\n{detail}\n```",
            detail,
        )


def talents_markdown_from_error(org_id: str) -> str:
    return f"**参加人材**\n\n組織 `{org_id}` の読み込みに失敗しました。"
