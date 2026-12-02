"""Session report generation parity tests."""

from __future__ import annotations

import json
from pathlib import Path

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


def test_load_and_export_session_markdown(tmp_path: Path) -> None:
    path = tmp_path / "sessions" / "20260714_020216.jsonl"
    _write_sample_log(path)
    markdown = load_session_markdown(tmp_path, "20260714_020216")
    assert "セッションレポート" in markdown

    exported = export_session_markdown(tmp_path, "20260714_020216")
    assert exported.is_file()
    assert exported.name == "20260714_020216.md"
    assert "セッションレポート" in exported.read_text(encoding="utf-8")
