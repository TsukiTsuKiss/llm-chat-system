"""Gradio sessions tab (design.md §8.5)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import gradio as gr

from studio.artifacts import apply_session_artifacts, save_sandbox_from_session
from studio.minutes import save_minutes_from_session
from studio.session_report import (
    FlowTheme,
    call_child_session_id,
    export_session_markdown,
    load_session_markdown,
    read_jsonl,
    session_dropdown_choices,
    session_filter_options,
    session_log_path,
)
from studio.user_context_update import (
    apply_context_draft,
    load_draft_preview,
    save_context_draft_from_session,
)
from studio.validation import StudioValidationError
from studio.voice import parse_voicevox_urls
from studio.voice_check import (
    adopt_pending,
    is_katakana_reading,
    list_pending,
    reject_pending,
    session_org,
    suggest_for_session,
)
from studio.voice_regen import missing_audio_files, regenerate_audio
from studio.voice_timeline import (
    RegenerationTimeline,
    regeneration_iframe_html,
    register_regeneration_timeline,
    replay_data,
    replay_iframe_html,
    unregister_regeneration_timeline,
)
from studio.web_ui import apply_session_resume

_ACTION_BTN = dict(variant="primary", size="sm", elem_classes=["studio-action-btn"])
_SAVE_BTN = dict(variant="primary", elem_classes=["studio-save-btn"])
_DEFAULT_FLOW_THEME = "ダーク"

_JS_AFTER_RESUME = """
() => {
  const activateChatTab = () => {
    const tabs = Array.from(document.querySelectorAll('[role="tab"]'));
    const chatTab = tabs.find((t) => (t.textContent || "").includes("チャット"));
    if (chatTab && chatTab.getAttribute("aria-selected") !== "true") chatTab.click();
  };
  const scrollChatBottom = () => {
    const root = document.getElementById("studio-chatbot");
    if (!root) return;
    const scrollAll = (el) => {
      if (el.scrollHeight > el.clientHeight + 2) el.scrollTop = el.scrollHeight;
      for (const child of el.children) scrollAll(child);
    };
    scrollAll(root);
    const last = root.querySelector(".message:last-child, .bubble-wrap:last-child");
    if (last) last.scrollIntoView({ block: "end", behavior: "instant" });
  };
  activateChatTab();
  scrollChatBottom();
  [50, 150, 400, 800].forEach((ms) => {
    setTimeout(() => { activateChatTab(); scrollChatBottom(); }, ms);
  });
}
"""


@dataclass
class SessionsHandles:
    session_state: Any
    org_dd: gr.Dropdown
    wf_dd: gr.Dropdown
    wf_note_md: gr.Markdown
    chatbot: gr.Chatbot
    status_tb: gr.Textbox
    talents_md: gr.Markdown
    choice_row: gr.Row
    valid_wf_state: Any
    pending_wf_hint_state: Any
    stream_cb: gr.Checkbox
    user_context_cb: gr.Checkbox
    user_context_rag_cb: gr.Checkbox
    web_search_cb: gr.Checkbox
    voice_cb: gr.Checkbox
    timing_cb: gr.Checkbox
    merge_cb: gr.Checkbox
    temp_sl: gr.Slider


def _flow_theme_key(label: str) -> FlowTheme:
    return "dark" if label == "ダーク" else "light"


def _filter_choices(options: list[str]) -> list[tuple[str, str]]:
    return [("すべて", "")] + [(item, item) for item in options]


def _pending_label(surface: str, reading: str, review: bool, heard: str) -> str:
    before = f"{heard} → " if heard else "→ "
    return f"{surface}：{before}{reading}" + ("（要確認・承認まで未適用）" if review else "")


def _pending_choices(root: Path, session_id: str | None) -> list[tuple[str, str]]:
    org = session_org(root, session_id) if session_id else None
    return (
        [(_pending_label(*item), item[0]) for item in list_pending(root, org)]
        if org
        else []
    )


def build_sessions_tab(root: Path, handles: SessionsHandles, _demo: gr.Blocks) -> None:
    initial_choices = session_dropdown_choices(root)
    initial_orgs, initial_workflows = session_filter_options(root)
    initial_session_id = initial_choices[0][1] if initial_choices else None
    initial_flow_theme = _flow_theme_key(_DEFAULT_FLOW_THEME)
    initial_report = (
        load_session_markdown(root, initial_session_id, flow_theme=initial_flow_theme)
        if initial_session_id
        else "_セッションがありません_"
    )

    with gr.Tab("📄 セッション") as sessions_tab:
        with gr.Column(elem_id="studio-session-panel", elem_classes=["studio-settings-panel"]):
            gr.Markdown(
                "`sessions/*.jsonl` の一覧表示、Markdown レポート閲覧、エクスポート（§8.5）。"
                " 下段は **JSONL から生成したレポート**（生ログではありません）。"
                " フロー図の Call／Jump を選ぶと呼び出し先を表示し、「親に戻る」で元のレポートに戻れます。"
                " **再開** は分岐セッションとしてチャットタブへ読み込みます（§7.2）。"
                " **議事録** は JSON 正本 + Markdown 派生（§7.3）。"
                " **成果物採用** は sandbox → 作業ツリー + Git コミット（§7.6）。"
                " **コンテキスト更新案 / コンテキスト採用** はユーザーコンテキスト（付録D.7）の承認式追記。"
            )
            with gr.Row():
                # 絞り込みで choices が狭まった直後に、古い値の後続イベントが Gradio の
                # 入力検証に弾かれるため、3つとも allow_custom_value=True にして
                # サーバー側（on_refresh / refresh_session_list）で値を検証する
                filter_org_dd = gr.Dropdown(
                    label="組織で絞り込み",
                    choices=_filter_choices(initial_orgs),
                    value="",
                    allow_custom_value=True,
                    scale=1,
                )
                filter_wf_dd = gr.Dropdown(
                    label="ワークフローで絞り込み",
                    choices=_filter_choices(initial_workflows),
                    value="",
                    allow_custom_value=True,
                    scale=1,
                )
                session_dd = gr.Dropdown(
                    label="セッション",
                    choices=initial_choices,
                    value=initial_session_id,
                    allow_custom_value=True,
                    scale=3,
                )
                flow_theme_radio = gr.Radio(
                    choices=["ライト", "ダーク"],
                    value=_DEFAULT_FLOW_THEME,
                    label="フロー図テーマ",
                    scale=1,
                )
                refresh_btn = gr.Button("一覧更新", **_ACTION_BTN)
                parent_btn = gr.Button("親に戻る", interactive=False, **_ACTION_BTN)
            call_navigation = gr.Textbox(visible="hidden", elem_id="studio-call-navigation")
            navigation_history = gr.State([])
            with gr.Column(elem_classes=["studio-session-report-wrap"]):
                report_md = gr.Markdown(initial_report, elem_classes=["studio-session-report"])
            with gr.Row(elem_id="studio-session-actions"):
                resume_btn = gr.Button("再開", **_SAVE_BTN)
                minutes_btn = gr.Button("議事録 (.json + .md)", **_SAVE_BTN)
                export_btn = gr.Button("エクスポート (.md)", **_SAVE_BTN)
                sandbox_btn = gr.Button("sandbox に保存", **_SAVE_BTN)
                adopt_btn = gr.Button("成果物採用", **_SAVE_BTN)
                timing_btn = gr.Button("タイミング再生", **_SAVE_BTN)
                timing_regen_btn = gr.Button("音声を作り直して再生", **_SAVE_BTN)
            with gr.Row(elem_id="studio-session-context-actions"):
                context_draft_btn = gr.Button("コンテキスト更新案", **_SAVE_BTN)
                context_apply_btn = gr.Button("コンテキスト採用", **_SAVE_BTN)
            with gr.Row(elem_id="studio-session-voice-actions"):
                voice_suggest_btn = gr.Button("読みを点検（誤読候補）", **_SAVE_BTN)
                pending_adopt_btn = gr.Button("選択を辞書へ本登録", **_SAVE_BTN)
                pending_reject_btn = gr.Button("選択を却下", **_SAVE_BTN)
            pending_cbg = gr.CheckboxGroup(
                label="未承認辞書の候補（表記：元の読み → 提案の読み）。本登録すると組織の voice_dictionary.json へ入る。聴き直しは「音声を作り直して再生」",
                choices=_pending_choices(root, initial_session_id),
                value=[],
            )
            pending_reading_tb = gr.Textbox(
                label="読みの修正（候補を1件だけ選ぶと入力できる。カタカナ。本登録でこの読みを使う）",
                value="",
                interactive=False,
            )
            session_msg = gr.Markdown("")
            timing_html = gr.HTML("", visible=False, elem_id="studio-session-timing")
            export_file = gr.File(label="エクスポート結果", interactive=False, visible=False)

    def _hide_export() -> dict:
        return gr.update(value=None, visible=False)

    def _show_export(path: str) -> dict:
        return gr.update(value=path, visible=True)

    def refresh_session_list(
        current: str | None, org: str, workflow: str
    ) -> tuple[list[tuple[str, str]], str | None]:
        choices = session_dropdown_choices(root, organization=org or "", workflow=workflow or "")
        values = [session_id for _label, session_id in choices]
        value = current if current in values else (values[0] if values else None)
        return choices, value

    def on_session_select(session_id: str | None, theme_label: str):
        if not session_id:
            return "_セッションを選択してください_", _hide_export(), ""
        return (
            load_session_markdown(
                root,
                session_id,
                flow_theme=_flow_theme_key(theme_label),
            ),
            _hide_export(),
            "",
        )

    def navigate_to(target: str, history: list[str], theme_label: str, org: str, workflow: str):
        choices = session_dropdown_choices(root, organization=org or "", workflow=workflow or "")
        org_update, workflow_update = gr.skip(), gr.skip()
        if target not in {session_id for _, session_id in choices}:
            choices = session_dropdown_choices(root)
            if target not in {session_id for _, session_id in choices}:
                return (gr.skip(), gr.skip(), gr.skip(), "セッション記録が見つかりません。", gr.skip(), gr.skip(), gr.skip(), gr.skip())
            organizations, workflows = session_filter_options(root)
            org_update = gr.update(choices=_filter_choices(organizations), value="")
            workflow_update = gr.update(choices=_filter_choices(workflows), value="")
        report, export, message = on_session_select(target, theme_label)
        return (
            gr.update(choices=choices, value=target), report, export, message,
            org_update, workflow_update, history, gr.update(interactive=bool(history)),
        )

    def on_call_navigation(request: str, current: str | None, history: list[str], theme_label: str, org: str, workflow: str):
        try:
            payload = json.loads(request)
            target = payload.get("id") if isinstance(payload, dict) else None
            available = {session_id for _, session_id in session_dropdown_choices(root)}
            if current not in available:
                raise ValueError("表示中のセッションが見つかりません。")
            records = read_jsonl(session_log_path(root, current))
            if not isinstance(target, str) or target not in {call_child_session_id(record) for record in records}:
                raise ValueError("このセッションに指定された呼び出し先はありません。")
            return navigate_to(target, [*history, current], theme_label, org, workflow)
        except (OSError, ValueError) as exc:
            return (gr.skip(), gr.skip(), gr.skip(), f"セッションを開けません: {exc}", gr.skip(), gr.skip(), history, gr.update(interactive=bool(history)))

    def on_parent_navigation(history: list[str], theme_label: str, org: str, workflow: str):
        if not history:
            return (gr.skip(), gr.skip(), gr.skip(), "戻る親セッションがありません。", gr.skip(), gr.skip(), history, gr.update(interactive=False))
        try:
            return navigate_to(history[-1], history[:-1], theme_label, org, workflow)
        except (OSError, ValueError) as exc:
            return (gr.skip(), gr.skip(), gr.skip(), f"親セッションを開けません: {exc}", gr.skip(), gr.skip(), history, gr.update(interactive=True))

    def on_refresh(current: str | None, theme_label: str, org: str, workflow: str):
        # 一覧とフィルタの選択肢を再計算する。組織とワークフローは互いに相手の選択で絞られる
        # （どちらを先に選んでもよい）。選択肢から消えた値は「すべて」に戻す
        org = org or ""
        workflow = workflow or ""
        organizations, workflows = session_filter_options(root, organization=org, workflow=workflow)
        if org and org not in organizations:
            org = ""
            organizations, workflows = session_filter_options(root, workflow=workflow)
        if workflow and workflow not in workflows:
            workflow = ""
            organizations, workflows = session_filter_options(root, organization=org)
        choices, session_id = refresh_session_list(current, org, workflow)
        report, file_upd, _msg = on_session_select(session_id, theme_label)
        return (
            gr.update(choices=choices, value=session_id),
            report,
            file_upd,
            "",
            gr.update(choices=_filter_choices(organizations), value=org),
            gr.update(choices=_filter_choices(workflows), value=workflow),
        )

    def on_export(session_id: str | None, theme_label: str):
        if not session_id:
            return _hide_export(), "セッションを選択してください"
        try:
            path = export_session_markdown(
                root,
                session_id,
                flow_theme=_flow_theme_key(theme_label),
            )
        except OSError as exc:
            return _hide_export(), f"エクスポート失敗: {exc}"
        return _show_export(str(path)), f"`{path.name}` を出力しました（`sessions/exports/`）"

    def on_resume(
        session_id: str | None,
        web_session,
        stream: bool,
        user_context: bool,
        user_context_rag: bool,
        web_search: bool,
        voice: bool,
        timing: bool,
        merge: bool,
    ):
        current_settings = dict(zip(
            ("stream", "user_context", "user_context_rag", "web_search", "voice", "timing", "merge"),
            (stream, user_context, user_context_rag, web_search, voice, timing, merge),
        ))
        if not session_id:
            return (
                web_session,
                gr.update(),
                gr.update(),
                gr.update(),
                gr.update(),
                gr.update(),
                gr.update(),
                gr.update(),
                gr.update(),
                gr.update(visible=False),
                "セッションを選択してください",
                *[gr.update()] * 7,
            )
        try:
            (
                web_session,
                messages,
                status,
                _org,
                org_upd,
                wf_upd,
                talents,
                wf_value,
                _hint_clear,
                msg,
            ) = apply_session_resume(
                web_session,
                session_id,
                stream=stream,
                temperature=web_session.temperature,
                user_context=user_context,
                user_context_rag=user_context_rag,
                ui_settings=current_settings,
            )
        except StudioValidationError as exc:
            return (
                web_session,
                gr.update(),
                gr.update(),
                gr.update(),
                gr.update(),
                gr.update(),
                gr.update(),
                gr.update(),
                gr.update(),
                gr.update(visible=False),
                exc.format_all(),
                *[gr.update()] * 7,
            )
        return (
            web_session,
            gr.update(value=messages),
            gr.update(value=status),
            org_upd,
            wf_upd,
            talents,
            wf_value,
            "",
            gr.update(value=""),
            gr.update(visible=False),
            msg,
            *(gr.update(value=web_session.ui_settings[key]) for key in current_settings),
        )

    def on_minutes(session_id: str | None):
        if not session_id:
            return "セッションを選択してください"
        result = save_minutes_from_session(
            root,
            session_id,
            topic=None,
            commit=True,
        )
        if not result.ok:
            return result.message
        return f"**議事録** — {result.message}"

    def on_save_sandbox(session_id: str | None):
        if not session_id:
            return "セッションを選択してください"
        result = save_sandbox_from_session(root, session_id)
        if not result.ok:
            return result.message
        return f"**sandbox に保存** — {result.message}"

    def on_adopt(session_id: str | None):
        if not session_id:
            return "セッションを選択してください"
        result = apply_session_artifacts(root, session_id, commit=True)
        if not result.ok:
            return result.message
        return f"**成果物採用** — {result.message}"

    def _show_timing(session_id: str | None, web_session, force: bool):
        if not session_id:
            yield gr.update(value="", visible=False), "セッションを選択してください"
            return
        notice = ""
        try:
            if force or missing_audio_files(root, session_id, allow_unrecorded=True):
                urls = parse_voicevox_urls(web_session.voicevox_url)
                names = replay_data(root, session_id, allow_unrecorded=True)["names"]
                progress = RegenerationTimeline()
                token = register_regeneration_timeline(progress)
                try:
                    yield (
                        gr.update(value=regeneration_iframe_html(token, urls, names), visible=True),
                        "音声を作り直しています…（長いセッションでは 1〜2 分かかることがあります）",
                    )
                    notice = regenerate_audio(
                        root, session_id, urls=urls, force=force, progress=progress, allow_unrecorded=True,
                    ).message
                finally:
                    unregister_regeneration_timeline(token)
            html = replay_iframe_html(root, session_id, allow_unrecorded=True)
        except FileNotFoundError as exc:
            yield (
                gr.update(value="", visible=False),
                str(exc),
            )
            return
        yield gr.update(value=html, visible=True), notice

    def on_timing(session_id: str | None, web_session):
        yield from _show_timing(session_id, web_session, False)

    def on_timing_regen(session_id: str | None, web_session):
        yield from _show_timing(session_id, web_session, True)

    def on_context_draft(session_id: str | None):
        if not session_id:
            return "セッションを選択してください"
        result = save_context_draft_from_session(root, session_id)
        if not result.ok:
            return result.message
        preview = load_draft_preview(root, session_id)
        body = f"\n\n```markdown\n{preview}\n```" if preview else ""
        return f"**ユーザーコンテキスト更新案** — {result.message}{body}"

    def on_context_apply(session_id: str | None):
        if not session_id:
            return "セッションを選択してください"
        result = apply_context_draft(root, session_id)
        if not result.ok:
            return result.message
        return f"**ユーザーコンテキスト採用** — {result.message}"

    def on_pending_refresh(session_id: str | None):
        return gr.update(choices=_pending_choices(root, session_id), value=[])

    def on_voice_suggest(session_id: str | None, web_session):
        if not session_id:
            yield gr.update(), "セッションを選択してください"
            return
        yield gr.update(), "読みを点検しています…（VOICEVOX で読みを取得し、LLM で誤読候補を探します）"
        try:
            _org, model_label, entries = suggest_for_session(
                root, session_id, urls=parse_voicevox_urls(web_session.voicevox_url)
            )
        except Exception as exc:  # LLM・VOICEVOX など外部呼び出しの失敗は画面に出す
            yield gr.update(), f"読みの点検に失敗しました: {exc}"
            return
        note = f"{len(entries)} 件の誤読候補を未承認辞書へ追記しました" if entries else "新しい誤読候補はありません"
        yield on_pending_refresh(session_id), f"**読み点検** — {note}（{model_label}）"

    def _pending_action(action, label: str, session_id: str | None, surfaces: list[str], **kwargs):
        org = session_org(root, session_id) if session_id else None
        if not org:
            return gr.update(), "セッションを選択してください"
        if not surfaces:
            return gr.update(), "候補を選択してください"
        done = action(root, org, surfaces, **kwargs)
        return on_pending_refresh(session_id), f"**{label}** — {len(done)} 件（{', '.join(done)}）"

    def on_pending_select(session_id: str | None, surfaces: list[str]):
        org = session_org(root, session_id) if session_id else None
        if not org or len(surfaces or []) != 1:
            return gr.update(value="", interactive=False)
        reading = next((r for s, r, _review, _heard in list_pending(root, org) if s == surfaces[0]), "")
        return gr.update(value=reading, interactive=True)

    def on_pending_adopt(session_id: str | None, surfaces: list[str], edited: str):
        override: dict[str, str] = {}
        edited = (edited or "").strip()
        if len(surfaces or []) == 1 and edited:
            if not is_katakana_reading(edited):
                return gr.update(), "読みはカタカナで入力してください（長音「ー」可）"
            override[surfaces[0]] = edited
        return _pending_action(adopt_pending, "辞書へ本登録", session_id, surfaces, readings_override=override)

    def on_pending_reject(session_id: str | None, surfaces: list[str]):
        return _pending_action(reject_pending, "候補を却下", session_id, surfaces)

    refresh_btn.click(
        on_refresh,
        inputs=[session_dd, flow_theme_radio, filter_org_dd, filter_wf_dd],
        outputs=[session_dd, report_md, export_file, session_msg, filter_org_dd, filter_wf_dd],
    )
    # .input はユーザー操作だけで発火する（on_refresh の値更新でループしない）
    for filter_dd in (filter_org_dd, filter_wf_dd):
        filter_dd.input(
            on_refresh,
            inputs=[session_dd, flow_theme_radio, filter_org_dd, filter_wf_dd],
            outputs=[session_dd, report_md, export_file, session_msg, filter_org_dd, filter_wf_dd],
        )
    navigation_outputs = [
        session_dd, report_md, export_file, session_msg, filter_org_dd, filter_wf_dd,
        navigation_history, parent_btn,
    ]
    call_navigation.change(
        on_call_navigation,
        inputs=[call_navigation, session_dd, navigation_history, flow_theme_radio, filter_org_dd, filter_wf_dd],
        outputs=navigation_outputs,
    )
    parent_btn.click(
        on_parent_navigation,
        inputs=[navigation_history, flow_theme_radio, filter_org_dd, filter_wf_dd],
        outputs=navigation_outputs,
    )
    for selector in (session_dd, filter_org_dd, filter_wf_dd):
        selector.input(lambda: ([], gr.update(interactive=False)), outputs=[navigation_history, parent_btn])
    session_dd.change(
        on_session_select,
        inputs=[session_dd, flow_theme_radio],
        outputs=[report_md, export_file, session_msg],
    )
    flow_theme_radio.change(
        on_session_select,
        inputs=[session_dd, flow_theme_radio],
        outputs=[report_md, export_file, session_msg],
    )
    export_btn.click(
        on_export,
        inputs=[session_dd, flow_theme_radio],
        outputs=[export_file, session_msg],
    )
    resume_btn.click(
        on_resume,
        inputs=[
            session_dd,
            handles.session_state,
            handles.stream_cb,
            handles.user_context_cb,
            handles.user_context_rag_cb,
            handles.web_search_cb,
            handles.voice_cb,
            handles.timing_cb,
            handles.merge_cb,
        ],
        outputs=[
            handles.session_state,
            handles.chatbot,
            handles.status_tb,
            handles.org_dd,
            handles.wf_dd,
            handles.talents_md,
            handles.valid_wf_state,
            handles.pending_wf_hint_state,
            handles.wf_note_md,
            handles.choice_row,
            session_msg,
            handles.stream_cb,
            handles.user_context_cb,
            handles.user_context_rag_cb,
            handles.web_search_cb,
            handles.voice_cb,
            handles.timing_cb,
            handles.merge_cb,
        ],
    ).then(
        fn=None,
        inputs=None,
        outputs=None,
        js=_JS_AFTER_RESUME,
    )
    minutes_btn.click(
        on_minutes,
        inputs=[session_dd],
        outputs=[session_msg],
    )
    sandbox_btn.click(
        on_save_sandbox,
        inputs=[session_dd],
        outputs=[session_msg],
    )
    adopt_btn.click(
        on_adopt,
        inputs=[session_dd],
        outputs=[session_msg],
    )
    timing_btn.click(
        on_timing,
        inputs=[session_dd, handles.session_state],
        outputs=[timing_html, session_msg],
    )
    timing_regen_btn.click(
        on_timing_regen,
        inputs=[session_dd, handles.session_state],
        outputs=[timing_html, session_msg],
    )
    session_dd.change(
        lambda: gr.update(value="", visible=False),
        outputs=[timing_html],
        queue=False,
    )
    context_draft_btn.click(
        on_context_draft,
        inputs=[session_dd],
        outputs=[session_msg],
    )
    context_apply_btn.click(
        on_context_apply,
        inputs=[session_dd],
        outputs=[session_msg],
    )
    voice_suggest_btn.click(
        on_voice_suggest,
        inputs=[session_dd, handles.session_state],
        outputs=[pending_cbg, session_msg],
    )
    pending_adopt_btn.click(
        on_pending_adopt,
        inputs=[session_dd, pending_cbg, pending_reading_tb],
        outputs=[pending_cbg, session_msg],
    )
    pending_cbg.change(on_pending_select, inputs=[session_dd, pending_cbg], outputs=[pending_reading_tb], queue=False)
    pending_reject_btn.click(
        on_pending_reject,
        inputs=[session_dd, pending_cbg],
        outputs=[pending_cbg, session_msg],
    )
    session_dd.change(on_pending_refresh, inputs=[session_dd], outputs=[pending_cbg], queue=False)
    # タブを開いたときに、起動後にできたセッションを一覧へ反映する
    sessions_tab.select(
        on_refresh,
        inputs=[session_dd, flow_theme_radio, filter_org_dd, filter_wf_dd],
        outputs=[session_dd, report_md, export_file, session_msg, filter_org_dd, filter_wf_dd],
    ).then(on_pending_refresh, inputs=[session_dd], outputs=[pending_cbg])
