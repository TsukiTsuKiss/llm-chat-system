"""Session report generation parity tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from studio.session_report import (
    DIRECT_WORKFLOW_LABEL,
    export_session_markdown,
    generate_session_markdown,
    list_sessions,
    load_session_markdown,
    parse_session_timestamp,
    read_jsonl,
    session_dropdown_choices,
    session_filter_options,
    summarize_session,
)


def _write_sample_log(path: Path, *, organization: str = "solo", workflow: str | None = None) -> None:
    records = [
        {
            "type": "session_meta",
            "organization": organization,
            "workflow": workflow,
            "parent_session_id": None,
            "talents": {"solo_bot": "ソロBot"},
            "models": {"solo_bot": {"assistant": "mock"}},
            "generation": {"stream": True, "temperature": 0.7},
        },
        {"type": "user_input", "text": "hello"},
        {
            "type": "step",
            "talent_id": "solo_bot",
            "assistant": "mock",
            "action": "reply",
            "text": "MOCK:solo_bot:step1",
            "stream": True,
            "elapsed": 0.0,
            "tokens": {"in": 0, "out": 0, "source": "none"},
            "cost": 0.0,
        },
        {
            "type": "session_end",
            "total_elapsed": 0.1,
            "total_cost": 0.0,
            "by_model": {},
        },
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def test_parse_session_timestamp() -> None:
    assert parse_session_timestamp("20260714_020216") == "2026-07-14 02:02:16"


def test_list_sessions_newest_first(tmp_path: Path) -> None:
    older = tmp_path / "sessions" / "20260101_120000.jsonl"
    newer = tmp_path / "sessions" / "20260201_120000.jsonl"
    _write_sample_log(older)
    _write_sample_log(newer)

    summaries = list_sessions(tmp_path)
    assert [item.session_id for item in summaries] == ["20260201_120000", "20260101_120000"]


def test_session_dropdown_choices_filters_by_org_and_workflow(tmp_path: Path) -> None:
    _write_sample_log(tmp_path / "sessions" / "20260101_120000.jsonl")
    _write_sample_log(
        tmp_path / "sessions" / "20260201_120000.jsonl",
        organization="broadcast_studio",
        workflow="broadcast_news_digest",
    )

    assert len(session_dropdown_choices(tmp_path)) == 2
    by_org = session_dropdown_choices(tmp_path, organization="solo")
    assert [sid for _label, sid in by_org] == ["20260101_120000"]
    by_wf = session_dropdown_choices(tmp_path, workflow="broadcast_news_digest")
    assert [sid for _label, sid in by_wf] == ["20260201_120000"]
    direct = session_dropdown_choices(tmp_path, workflow=DIRECT_WORKFLOW_LABEL)
    assert [sid for _label, sid in direct] == ["20260101_120000"]
    assert session_dropdown_choices(tmp_path, organization="solo", workflow="broadcast_news_digest") == []


def test_session_filter_options_newest_first(tmp_path: Path) -> None:
    _write_sample_log(tmp_path / "sessions" / "20260101_120000.jsonl")
    _write_sample_log(
        tmp_path / "sessions" / "20260201_120000.jsonl",
        organization="broadcast_studio",
        workflow="broadcast_news_digest",
    )

    organizations, workflows = session_filter_options(tmp_path)
    assert organizations == ["broadcast_studio", "solo"]
    assert workflows == ["broadcast_news_digest", DIRECT_WORKFLOW_LABEL]

    # ファセット: 組織を指定するとワークフロー側が、ワークフローを指定すると組織側が絞られる
    organizations, workflows = session_filter_options(tmp_path, organization="solo")
    assert organizations == ["broadcast_studio", "solo"]
    assert workflows == [DIRECT_WORKFLOW_LABEL]

    organizations, workflows = session_filter_options(tmp_path, workflow="broadcast_news_digest")
    assert organizations == ["broadcast_studio"]
    assert workflows == ["broadcast_news_digest", DIRECT_WORKFLOW_LABEL]

    organizations, workflows = session_filter_options(
        tmp_path, organization="solo", workflow=DIRECT_WORKFLOW_LABEL
    )
    assert organizations == ["solo"]
    assert workflows == [DIRECT_WORKFLOW_LABEL]


def test_summarize_session_label(tmp_path: Path) -> None:
    path = tmp_path / "sessions" / "20260714_020216.jsonl"
    _write_sample_log(path)
    summary = summarize_session(path)
    assert summary is not None
    assert summary.organization == "solo"
    assert "2026-07-14 02:02:16" in summary.label
    assert "solo" in summary.label


def test_generate_session_markdown_includes_mermaid_and_table(tmp_path: Path) -> None:
    path = tmp_path / "sessions" / "20260714_020216.jsonl"
    _write_sample_log(path)
    markdown = generate_session_markdown(read_jsonl(path), session_id=path.stem)
    assert "```mermaid" in markdown
    assert "%%{init:" in markdown
    assert "primaryTextColor" in markdown
    assert "flowchart TD" in markdown
    assert "## 応答時間サマリ" in markdown
    assert "MOCK:solo_bot:step1" in markdown
    assert "hello" in markdown


def test_generate_session_markdown_participants_table(tmp_path: Path) -> None:
    records = [
        {
            "type": "session_meta",
            "organization": "demo",
            "workflow": "wf",
            "talents": {"a": "かずま", "b": "みずき"},
            "models": {"a": {"assistant": "ChatGPT", "model": "gpt-5.4"}, "b": {"assistant": "Groq"}},
            "roles": {"a": ["planner", "analyst"]},
            "voices": {"a": "玄野武宏"},
            "generation": {},
        },
    ]
    markdown = generate_session_markdown(records, session_id="20260719_000000")
    assert "| 人材 | ID | 役割 | プロバイダ | モデル | 音声 |" in markdown
    assert "| かずま | `a` | planner, analyst | ChatGPT | gpt-5.4 | VOICEVOX: 玄野武宏 |" in markdown
    assert "| みずき | `b` | - | Groq | - | - |" in markdown


def test_generate_session_markdown_mermaid_parallel_branch(tmp_path: Path) -> None:
    path = tmp_path / "sessions" / "20260713_161936.jsonl"
    records = [
        {
            "type": "session_meta",
            "organization": "nokuru",
            "workflow": "meeting",
            "parent_session_id": None,
            "talents": {"hinata": "ひなた", "satsuki": "さつき", "kaede": "かえで"},
            "models": {},
            "generation": {"stream": False, "temperature": 0.7},
        },
        {"type": "user_input", "text": "秋キャンプ"},
        {
            "type": "step",
            "talent_id": "hinata",
            "assistant": "mock",
            "action": "議題提示",
            "text": "論点",
            "stream": False,
            "elapsed": 0.0,
            "tokens": {"in": 0, "out": 0, "source": "none"},
            "cost": 0.0,
            "phase_type": "serial",
        },
        {
            "type": "step",
            "talent_id": "satsuki",
            "assistant": "mock",
            "action": "意見",
            "text": "A",
            "stream": False,
            "elapsed": 0.0,
            "tokens": {"in": 0, "out": 0, "source": "none"},
            "cost": 0.0,
            "phase_type": "parallel",
        },
        {
            "type": "step",
            "talent_id": "kaede",
            "assistant": "mock",
            "action": "意見",
            "text": "B",
            "stream": False,
            "elapsed": 0.0,
            "tokens": {"in": 0, "out": 0, "source": "none"},
            "cost": 0.0,
            "phase_type": "parallel",
        },
        {
            "type": "session_end",
            "total_elapsed": 1.0,
            "total_cost": 0.0,
            "by_model": {},
        },
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    markdown = generate_session_markdown(records, session_id=path.stem)
    assert "parallel" in markdown
    assert "sync" in markdown
    assert "satsuki" in markdown
    assert "kaede" in markdown


def test_generate_session_markdown_mermaid_dark_theme(tmp_path: Path) -> None:
    path = tmp_path / "sessions" / "20260714_020216.jsonl"
    _write_sample_log(path)
    markdown = generate_session_markdown(
        read_jsonl(path),
        session_id=path.stem,
        flow_theme="dark",
    )
    assert '"darkMode": true' in markdown
    assert "#f8fafc" in markdown


def test_call_flow_shows_destination_and_child_result(tmp_path: Path) -> None:
    parent = [
        {"type": "session_meta", "organization": "assistant_desk", "talents": {"tsumugi": "つむぎ"}},
        {"type": "user_input", "text": "相談"},
        {"type": "step", "talent_id": "tsumugi", "text": "提案"},
        {
            "type": "secretary_handoff", "proposal_id": "p1", "operation": "call",
            "organization": "broadcast_studio", "workflow": "broadcast_news_digest", "child_session_id": "child1",
        },
        {"type": "secretary_return", "proposal_id": "p1", "child_session_id": "child1", "status": "returned"},
        {"type": "user_input", "text": "結果を整理"},
        {"type": "step", "talent_id": "tsumugi", "text": "まとめ"},
    ]
    child = [
        {"type": "session_meta", "organization": "broadcast_studio"},
        {"type": "step", "talent_id": "akari", "text": "ニュースの結果です。"},
    ]
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    for session_id, records in (("parent", parent), ("child1", child)):
        (sessions / f"{session_id}.jsonl").write_text(
            "\n".join(json.dumps(item, ensure_ascii=False) for item in records) + "\n", encoding="utf-8"
        )
    markdown = load_session_markdown(tmp_path, "parent")
    assert 'N3[["CALL | 組織: broadcast_studio | ワークフロー: broadcast_news_digest | セッション: child1"]]' in markdown
    assert 'N4["結果: 返却 | akari: ニュースの結果です。"]' in markdown
    assert "N2 --> N3" in markdown and "N3 --> N4" in markdown and "N4 --> N5" in markdown
    assert "### CALL: broadcast_studio / broadcast_news_digest" in markdown
    assert "> akari: ニュースの結果です。" in markdown
    assert "ニュースの結果です。" in export_session_markdown(tmp_path, "parent").read_text(encoding="utf-8")


def test_call_flow_distinguishes_failure_jump_and_incomplete() -> None:
    records = [
        {"type": "session_meta", "organization": "assistant_desk"},
        {"type": "secretary_handoff", "proposal_id": "p1", "operation": "call", "organization": "bad"},
        {"type": "secretary_return", "proposal_id": "p1", "status": "error"},
        {"type": "secretary_handoff", "proposal_id": "p2", "operation": "call", "organization": "waiting"},
        {"type": "secretary_handoff", "proposal_id": "p3", "operation": "jump", "organization": "next"},
    ]
    markdown = generate_session_markdown(records, session_id="parent")
    assert "結果: 失敗" in markdown
    assert "結果: 未帰還（実行中または中断）" in markdown
    assert "JUMP | 組織: next | ワークフロー: 直接送信" in markdown
    assert "**状態**: 移動先で継続" in markdown


def test_interactive_call_flow_uses_recorded_result() -> None:
    records = [
        {"type": "session_meta", "organization": "solo"},
        {
            "type": "call_start", "call_kind": "interactive", "call_id": "x",
            "organization": "team", "workflow": "meeting", "child_session_id": "child",
        },
        {"type": "call_end", "call_kind": "interactive", "call_id": "x", "status": "returned", "result": "最終結果"},
    ]
    markdown = generate_session_markdown(records, session_id="parent")
    assert "CALL | 組織: team | ワークフロー: meeting" in markdown
    assert "結果: 返却 | 最終結果" in markdown


def test_call_flow_only_marks_valid_interactive_session_ids() -> None:
    records = [
        {"type": "session_meta", "organization": "solo"},
        {"type": "secretary_handoff", "child_session_id": "../outside"},
        {"type": "call_start", "call_kind": "interactive", "child_session_id": "valid_child"},
    ]
    markdown = generate_session_markdown(records, session_id="parent")
    assert "studio-call-valid_child" in markdown
    assert "studio-call-../outside" not in markdown


def test_call_flow_renders_in_web_session_tab(studio_root: Path) -> None:
    import socket

    import MultiRoleStudioWeb as web
    from playwright.sync_api import sync_playwright

    executable = Path("/usr/bin/chromium")
    if not executable.is_file():
        pytest.skip("システム Chromium がありません")
    sessions = studio_root / "sessions"
    sessions.mkdir()
    parent = [
        {"type": "session_meta", "organization": "solo"},
        {"type": "user_input", "text": "相談"},
        {"type": "secretary_handoff", "proposal_id": "p", "operation": "call", "organization": "team",
         "workflow": "meeting", "child_session_id": "a_child"},
        {"type": "secretary_return", "proposal_id": "p", "child_session_id": "a_child", "status": "returned"},
        {"type": "secretary_handoff", "proposal_id": "missing", "operation": "call", "organization": "team",
         "workflow": "meeting", "child_session_id": "missing_child"},
    ]
    child = [
        {"type": "session_meta", "organization": "team"},
        {"type": "step", "talent_id": "member", "text": '背景は "詳しい" A < B & #1 > 0 です。'},
        {"type": "secretary_handoff", "proposal_id": "p2", "operation": "jump", "organization": "third",
         "workflow": "analysis", "child_session_id": "b_grandchild"},
    ]
    grandchild = [
        {"type": "session_meta", "organization": "third"},
        {"type": "step", "talent_id": "expert", "text": "子の子の結果"},
    ]
    for session_id, records in (("z_parent", parent), ("a_child", child), ("b_grandchild", grandchild)):
        (sessions / f"{session_id}.jsonl").write_text(
            "\n".join(json.dumps(item, ensure_ascii=False) for item in records) + "\n", encoding="utf-8"
        )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    demo = web.build_ui(studio_root, cli_org="solo")
    try:
        demo.launch(server_name="127.0.0.1", server_port=port, prevent_thread_lock=True, quiet=True,
                    head=web.STUDIO_HEAD, css=web.STUDIO_WEB_CSS)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=str(executable))
            try:
                page = browser.new_page()
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.get_by_role("tab", name="📄 セッション").click()
                chart = page.locator(".studio-session-report .mermaid svg")
                page.wait_for_function(
                    "() => document.querySelector('.studio-session-report .mermaid svg')"
                    "?.textContent?.includes('CALL')",
                    timeout=30000,
                )
                text = chart.text_content() or ""
                assert "CALL" in text
                assert "meeting" in text
                assert "結果: 返却" in text
                assert '背景は "詳しい" A < B & #1 > 0 です。' in text

                report = page.locator(".studio-session-report").first
                back = page.get_by_role("button", name="親に戻る")
                assert back.is_disabled()
                assert page.locator(".studio-session-report-wrap").evaluate("(e) => e.clientHeight") >= 160
                org_filter = page.get_by_label("組織で絞り込み", exact=True)
                org_filter.click()
                page.get_by_role("option", name="solo", exact=True).click()
                page.get_by_role("link", name="呼び出し先セッション a_child を開く").click()
                page.wait_for_function(
                    "() => document.querySelector('.studio-session-report h1')?.textContent?.includes('a_child')",
                    timeout=15000,
                )
                assert back.is_enabled()
                assert org_filter.input_value() == "すべて"
                assert "a_child" in page.get_by_label("セッション", exact=True).input_value()
                assert "背景は" in report.inner_text()
                page.get_by_role("link", name="呼び出し先セッション b_grandchild を開く").focus()
                page.keyboard.press("Enter")
                page.wait_for_function(
                    "() => document.querySelector('.studio-session-report h1')?.textContent?.includes('b_grandchild')",
                    timeout=15000,
                )
                assert "子の子の結果" in report.inner_text()
                back.click()
                page.wait_for_function(
                    "() => document.querySelector('.studio-session-report h1')?.textContent?.includes('a_child')",
                    timeout=15000,
                )
                back.click()
                page.wait_for_function(
                    "() => document.querySelector('.studio-session-report h1')?.textContent?.includes('z_parent')",
                    timeout=15000,
                )
                assert back.is_disabled()
                page.get_by_role("link", name="呼び出し先セッション missing_child を開く").click()
                page.get_by_text("セッション記録が見つかりません。").wait_for(timeout=15000)
                assert "z_parent" in report.locator("h1").inner_text()
                assert back.is_disabled()
                page.get_by_role("link", name="呼び出し先セッション a_child を開く").click()
                page.wait_for_function(
                    "() => document.querySelector('.studio-session-report h1')?.textContent?.includes('a_child')",
                    timeout=15000,
                )
                session_dropdown = page.get_by_label("セッション", exact=True)
                session_dropdown.click()
                page.get_by_role("option").filter(has_text="z_parent").click()
                page.wait_for_function(
                    "() => document.querySelector('.studio-session-report h1')?.textContent?.includes('z_parent')",
                    timeout=15000,
                )
                assert back.is_disabled()
            finally:
                browser.close()
    finally:
        demo.close()


def test_load_and_export_session_markdown(tmp_path: Path) -> None:
    path = tmp_path / "sessions" / "20260714_020216.jsonl"
    _write_sample_log(path)
    markdown = load_session_markdown(tmp_path, "20260714_020216")
    assert "セッションレポート" in markdown

    exported = export_session_markdown(tmp_path, "20260714_020216")
    assert exported.is_file()
    assert exported.name == "20260714_020216.md"
    assert "セッションレポート" in exported.read_text(encoding="utf-8")
