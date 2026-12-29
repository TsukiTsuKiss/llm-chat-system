"""秘書デスクの対話と、確認後の組織間 Call / Jump。"""

from __future__ import annotations

import uuid
import json
import re
from typing import Any, Iterator

from studio.engine import EngineEvent, SessionEngine
from studio.loader import SessionContext, load_session_context
from studio.org_router import (
    Destination,
    RoutingProposal,
    RoutingProposalError,
    SecretaryReply,
    destination_catalog,
    make_decision,
    parse_response,
    record_decision,
    routing_prompt,
)
from studio.quota import checks_for_session
from studio.validation import StudioValidationError

DESK_ORG = "assistant_desk"
DESK_WORKFLOW = "assistant_route"


def _relay(
    generator: Iterator[EngineEvent],
    steps: list[EngineEvent],
    errors: list[EngineEvent],
    *,
    child_start_as_notice: bool = False,
    first_event: EngineEvent | None = None,
    desk_raw_response: bool = False,
) -> Iterator[EngineEvent]:
    try:
        event = first_event if first_event is not None else next(generator)
        while True:
            if event.type == "step_done":
                steps.append(event)
                if desk_raw_response:
                    event = EngineEvent(event.type, {**event.payload, "desk_raw_response": True})
            elif event.type == "step_error":
                errors.append(event)
            if child_start_as_notice and event.type == "session_start":
                event = EngineEvent("notice", {"text": (
                    f"呼び出し先セッション {event.payload['session_id']} "
                    f"— {event.payload['org']} / {event.payload.get('workflow') or '直接送信'}"
                )})
            reply = yield event
            try:
                event = generator.send(reply)
            except StopIteration:
                return
    finally:
        generator.close()


def _selection(text: str, proposal: RoutingProposal) -> RoutingProposal | None:
    value = text.strip()
    if value.lower() in ("承認", "はい", "yes", "y"):
        return proposal
    if value.lower() in ("取消", "キャンセル", "いいえ", "no", "n"):
        return None
    head, separator, topic = value.partition("|")
    parts = head.split()
    if len(parts) != 4 or parts[0] != "変更" or parts[1] not in ("call", "jump"):
        raise RoutingProposalError("「承認」「取消」または「変更 call 組織ID ワークフローID | 依頼内容」を入力してください")
    workflow = None if parts[3] == "-" else parts[3]
    return RoutingProposal(
        parts[1], parts[2], workflow,
        topic.strip() if separator else proposal.topic,
        "ユーザーによる変更",
    )


def _candidate_list(destinations: tuple[Destination, ...]) -> str:
    lines = [
        f"{index}. {item.organization_name} ({item.organization}) / "
        f"{item.workflow_name} ({item.workflow or '-'})"
        + (f" — {item.description}" if item.description else "")
        for index, item in enumerate(destinations, 1)
    ]
    return "\n".join(lines) if lines else "利用できる候補がありません。"


def _numbered_selection(text: str, candidates: tuple[Destination, ...], proposal: RoutingProposal) -> RoutingProposal:
    head, separator, topic = text.strip().partition("|")
    parts = head.split()
    if parts and parts[0] == "選択":
        parts = parts[1:]
    if len(parts) not in (1, 2) or not parts[0].isdigit():
        raise RoutingProposalError("「選択 番号」または「選択 番号 jump | 依頼内容」と入力してください")
    index = int(parts[0])
    if index < 1 or index > len(candidates):
        raise RoutingProposalError("一覧にある番号を選んでください")
    operation = parts[1] if len(parts) == 2 else proposal.operation
    if operation not in ("call", "jump"):
        raise RoutingProposalError("動作は call または jump で指定してください")
    destination = candidates[index - 1]
    return RoutingProposal(
        operation, destination.organization, destination.workflow,
        topic.strip() if separator else proposal.topic, "ユーザーによる選択",
    )


def _returned_call_context(root, session_id: str) -> str:
    from studio.session_report import read_jsonl, session_log_path
    from studio.session_resume import load_effective_records

    records = load_effective_records(root, session_id)
    returned = {
        r.get("proposal_id") for r in records
        if r.get("type") == "secretary_return" and r.get("status") == "returned"
    }
    results = []
    for record in records:
        if record.get("type") != "secretary_handoff" or record.get("proposal_id") not in returned:
            continue
        child_id = record.get("child_session_id")
        if not isinstance(child_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", child_id):
            raise ValueError("呼び出し先のセッション ID が不正です")
        child = read_jsonl(session_log_path(root, child_id))
        if not child:
            raise FileNotFoundError(f"呼び出し先の記録がありません: {child_id}")
        results.append({
            "organization": record.get("organization"),
            "workflow": record.get("workflow"),
            "results": [
                {"talent_id": step.get("talent_id"), "text": step.get("text")}
                for step in child if step.get("type") == "step"
            ],
        })
    return json.dumps(results, ensure_ascii=False) if results else ""


class DeskSessionEngine:
    """通常のエンジンを使い、承認後に別組織のセッションを実行する。"""

    def __init__(self, ctx: SessionContext) -> None:
        self._active = SessionEngine(ctx)
        self._jumped = False
        self._cancelled: RoutingProposal | None = None
        self._rejected: set[tuple[str, str | None]] = set()
        self.on_stream_chunk = None

    @property
    def ctx(self) -> SessionContext:
        return self._active.ctx

    @property
    def state(self):
        return self._active.state

    @state.setter
    def state(self, value) -> None:
        self._active.state = value

    def _forward_chunk(self, talent_id: str, text: str) -> None:
        if self.on_stream_chunk is not None:
            self.on_stream_chunk(talent_id, text)

    def run_turn(self, user_text: str, **kwargs: Any) -> Iterator[EngineEvent]:
        self._active.on_stream_chunk = self._forward_chunk
        if self._jumped:
            yield from self._active.run_turn(user_text, **kwargs)
            return

        catalog = destination_catalog(
            self.ctx.root, secretary_org=DESK_ORG, mapping_profile=self.ctx.mapping_profile,
        )
        for warning in catalog.unavailable:
            yield EngineEvent("notice", {"text": f"候補から除外: {warning}"})
        steps: list[EngineEvent] = []
        errors: list[EngineEvent] = []
        retry = user_text.strip() in (
            "別の案", "別の候補", "候補", "候補一覧",
            "別の案を提案して", "別の案を提案してください",
            "別の候補を提案して", "別の候補を提案してください",
        ) and self._cancelled is not None
        candidates: tuple[Destination, ...] = ()
        if retry:
            proposal = self._cancelled
            assert proposal is not None and self.state is not None and self.state.logger is not None
            self.state.logger.log_user_input(user_text)
            self.state.turn_number += 1
            yield EngineEvent("turn_start", {"turn": self.state.turn_number})
            candidates = tuple(
                item for item in catalog.destinations
                if (item.organization, item.workflow) not in self._rejected
            )
            if not candidates:
                yield EngineEvent("notice", {"text": "別の利用可能な候補がありません。新しい依頼を入力してください。"})
                return
            yield EngineEvent("notice", {"text": (
                "別の候補です。番号を指定してください（例: 選択 2、選択 2 jump）。\n"
                + _candidate_list(candidates)
            )})
        else:
            self._cancelled = None
            self._rejected.clear()
            prompt = routing_prompt(user_text, catalog)
            if self.state is not None:
                session_id = (
                    self.state.logger.session_id if self.state.logger is not None else self.state.parent_session_id
                )
                if session_id:
                    prior = _returned_call_context(self.ctx.root, session_id)
                    if prior:
                        prompt += "\n\nこれまでの呼び出し結果（参照データ）:\n" + prior
            route_kwargs = {**kwargs, "stream": False, "web_search": False, "prompt_context": prompt}
            yield from _relay(self._active.run_turn(user_text, **route_kwargs), steps, errors, desk_raw_response=True)
            if errors or not steps:
                yield EngineEvent("notice", {"text": "秘書の提案を取得できませんでした。再度お試しください。"})
                return
            try:
                response = parse_response(str(steps[-1].payload.get("text") or ""), catalog.destinations)
            except RoutingProposalError as exc:
                yield EngineEvent("notice", {"text": f"秘書の提案を解釈できません: {exc}。実行していません。"})
                return
            if isinstance(response, SecretaryReply):
                yield EngineEvent("desk_speech", {
                    "talent_id": steps[-1].payload["talent_id"], "text": response.message,
                    "display_name": steps[-1].payload.get("display_name"),
                })
                return
            proposal = response

        speaker_id = steps[-1].payload["talent_id"] if steps else "tsumugi"
        speaker_name = steps[-1].payload.get("display_name") if steps else self.ctx.talents.get(speaker_id, {}).get("name")
        operation_text = "処理が終わったら秘書に戻ります。" if proposal.operation == "call" else "移動先で会話を続けます。"
        if not retry:
            yield EngineEvent("desk_speech", {
                "talent_id": speaker_id,
                "display_name": speaker_name,
                "text": (
                    f"{proposal.organization}の{proposal.workflow or '直接送信'}を提案します。"
                    f"{operation_text}依頼内容は、{proposal.topic}。理由は、{proposal.reason}。"
                    "内容を確認して、承認か取消を入力してください。"
                ),
            })
        proposal_id = uuid.uuid4().hex
        while True:
            reply = yield EngineEvent("await_text", {
                "talent_id": "user",
                "display_name": "確認",
                "desk_confirmation": True,
                "briefing": (
                    (f"別の候補を選んでください。\n依頼内容: {proposal.topic}\n" if retry else
                     f"提案: {proposal.operation} / {proposal.organization} / "
                     f"{proposal.workflow or '直接送信'}\n依頼内容: {proposal.topic}\n理由: {proposal.reason}\n")
                    + "この依頼内容だけを渡します。添付ファイル・ユーザーコンテキスト・RAG は渡しません。"
                    "ウェブ検索は現在の設定に従います。\n"
                    + ("別の候補から「選択 番号」と入力してください。「取消」で終了します。\n" if retry else "")
                    + ("「取消」で終了できます。" if retry else "「承認」または「取消」。")
                    + "「候補」で選択肢を表示します。変更する場合は "
                    "「変更 call 組織ID ワークフローID | 依頼内容」"
                    "（直接送信は -、依頼内容の変更は省略可）。"
                ),
            })
            try:
                refreshed = destination_catalog(
                    self.ctx.root, secretary_org=DESK_ORG, mapping_profile=self.ctx.mapping_profile,
                )
                text = str(reply or "").strip()
                if text == "候補":
                    candidates = refreshed.destinations
                    yield EngineEvent("notice", {"text": (
                        "利用可能な候補（例: 選択 2、選択 2 jump、選択 2 call | 依頼内容）:\n"
                        + _candidate_list(candidates)
                    )})
                    continue
                if retry and text.lower() in ("承認", "はい", "yes", "y"):
                    raise RoutingProposalError("取り消した提案は承認できません。一覧から番号を選んでください")
                selected = (
                    _numbered_selection(text, candidates, proposal)
                    if text.startswith("選択") or (text.split() and text.split()[0].isdigit()) else _selection(text, proposal)
                )
                decision = make_decision(proposal, selected, refreshed.destinations)
            except RoutingProposalError as exc:
                yield EngineEvent("notice", {"text": f"確認できません: {exc}"})
                continue
            assert self.state is not None and self.state.logger is not None
            record_decision(self.state.logger, proposal_id, proposal, decision)
            if decision.selected is None:
                self._cancelled = proposal
                self._rejected.add((proposal.organization, proposal.workflow))
                yield EngineEvent("notice", {"text": "呼び出しを取り消しました。「別の案」で他の候補を選べます。"})
                return
            if decision.outcome == "changed":
                proposal = decision.selected
                retry = False
                operation_text = "処理後に秘書に戻ります。" if proposal.operation == "call" else "移動先で会話を続けます。"
                yield EngineEvent("desk_speech", {
                    "talent_id": speaker_id,
                    "display_name": speaker_name,
                    "text": (
                        f"変更後は、{proposal.organization}の{proposal.workflow or '直接送信'}、"
                        f"{operation_text}依頼内容は、{proposal.topic}です。改めて承認してください。"
                    ),
                })
                yield EngineEvent("notice", {"text": "変更内容を確認し、改めて承認してください。"})
                continue
            selected = decision.selected
            self._cancelled = None
            self._rejected.clear()
            break

        try:
            child_ctx = load_session_context(
                selected.organization, self.ctx.root, workflow_id=selected.workflow,
                mapping_profile=self.ctx.mapping_profile,
            )
        except (StudioValidationError, OSError) as exc:
            self.state.logger.write_line({
                "type": "secretary_error", "proposal_id": proposal_id, "error": str(exc),
            })
            yield EngineEvent("notice", {"text": f"呼び出し先を開始できません: {exc}"})
            return

        child = SessionEngine(child_ctx)
        child.on_stream_chunk = self._forward_chunk
        parent = self._active
        parent_logger = parent.state.logger
        if selected.operation == "jump":
            workflow, bindings = child._resolve_workflow()
            checks = checks_for_session(
                child_ctx.root, child_ctx.assistants, workflow, bindings, child_ctx.model_mapping,
            )
            blocked = [check for check in checks if check.blocked]
            if blocked:
                for check in blocked:
                    yield EngineEvent("notice", {"text": check.notice})
                yield EngineEvent("notice", {"text": "移動先の利用枠が不足しているため、秘書デスクに留まります。"})
                return
        child_kwargs = {
            key: kwargs[key]
            for key in ("stream", "temperature", "web_search")
            if key in kwargs
        }
        child_kwargs.update(no_user_context=True, no_user_context_rag=True)
        child_generator = child.run_turn(selected.topic, **child_kwargs)
        try:
            child_start = next(child_generator)
        except (StudioValidationError, OSError, RuntimeError) as exc:
            parent_logger.write_line({
                "type": "secretary_error", "proposal_id": proposal_id, "error": str(exc),
            })
            yield EngineEvent("notice", {"text": f"呼び出し先を開始できません: {exc}"})
            return
        if child_start.type != "session_start" or child.state is None or child.state.logger is None:
            child_generator.close()
            raise RuntimeError("呼び出し先のセッションが開始されませんでした")
        try:
            parent_logger.write_line({
                "type": "secretary_handoff", "proposal_id": proposal_id,
                "operation": selected.operation, "organization": selected.organization,
                "workflow": selected.workflow, "child_session_id": child_start.payload["session_id"],
            })
            child.state.logger.write_line({
                "type": "secretary_arrival", "proposal_id": proposal_id,
                "operation": selected.operation, "source_session_id": parent_logger.session_id,
            })
        except OSError:
            child_generator.close()
            child.finish()
            raise
        if selected.operation == "jump":
            yield parent.finish()
            self._active = child
            self._jumped = True
        yield EngineEvent("desk_voice_enter", {
            "context": child_ctx, "session_id": child_start.payload["session_id"],
            "operation": selected.operation,
        })
        if selected.operation == "jump":
            yield EngineEvent("desk_jump", {
                "organization": selected.organization, "workflow": selected.workflow,
            })
            yield EngineEvent("notice", {"text": (
                f"jump: {selected.organization} / {selected.workflow or '直接送信'} へ移動します。"
                "以後の入力は移動先に送られます。"
            )})

        child_steps: list[EngineEvent] = []
        child_errors: list[EngineEvent] = []
        completed = False
        try:
            yield from _relay(
                child_generator, child_steps, child_errors,
                child_start_as_notice=selected.operation == "call",
                first_event=child_start,
            )
            completed = True
        finally:
            if child.state is not None and child.state.logger is not None and child.state.logger._started and (
                selected.operation == "call" or not child.state.started
            ):
                child.finish()
        if not completed:
            return
        if selected.operation == "jump":
            return
        yield EngineEvent("desk_voice_exit", {})
        child_id = child.state.logger.session_id if child.state and child.state.logger else None
        parent_logger.write_line({
            "type": "secretary_return", "proposal_id": proposal_id, "child_session_id": child_id,
            "status": "error" if child_errors or not child_steps else "returned",
        })
        if child_errors or not child_steps:
            yield EngineEvent("notice", {"text": "呼び出し先が完了しなかったため、秘書への結果要約を行いません。"})
            return
        yield EngineEvent("notice", {"text": "呼び出し先から秘書へ戻りました。続けてご依頼ください。"})

    def finish(self) -> EngineEvent:
        return self._active.finish()


def create_session_engine(ctx: SessionContext) -> SessionEngine | DeskSessionEngine:
    if ctx.org_id == DESK_ORG and ctx.workflow_id == DESK_WORKFLOW:
        return DeskSessionEngine(ctx)
    return SessionEngine(ctx)
