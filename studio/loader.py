"""Definition loading and cross-reference validation (design.md 5.2)."""

from __future__ import annotations

import copy
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from studio.bindings import validate_workflow_binding_talent_refs, validate_workflow_bindings
from studio.schema_validate import load_json_file, validate_schema_document
from studio.validation import StudioError, StudioValidationError, ValidationReport
from studio.workflow_validate import validate_workflow_structure
from web_input_utils import SUPPORTED_TEXT_EXTENSIONS

RESERVED_ASSISTANTS = frozenset({"human", "mock"})
AI_ASSISTANTS_FILE = "ai_assistants_config.json"
STUDIO_CONFIG_FILE = "studio_config.json"
STUDIO_CONFIG_EXAMPLE = "studio_config.example.json"


@dataclass
class SessionContext:
    root: Path
    org_id: str
    org: dict[str, Any]
    talents: dict[str, dict[str, Any]]
    model_mapping: dict[str, dict[str, str]]
    assistants: dict[str, dict[str, Any]]
    studio_config: dict[str, Any]
    workflow_id: str | None = None
    workflow: dict[str, Any] | None = None
    slot_bindings: dict[str, list[str]] | None = None
    mapping_profile: str | None = None


@dataclass
class StudioPaths:
    root: Path = field(default_factory=lambda: Path("."))

    @property
    def talents_dir(self) -> Path:
        return self.root / "talents"

    @property
    def organizations_dir(self) -> Path:
        return self.root / "organizations"

    @property
    def workflows_dir(self) -> Path:
        return self.root / "workflows"

    @property
    def schemas_dir(self) -> Path:
        return self.root / "schemas"

    @property
    def sessions_dir(self) -> Path:
        return self.root / "sessions"


def list_organizations(root: Path) -> list[str]:
    org_dir = root / "organizations"
    if not org_dir.is_dir():
        return []
    return sorted(
        name.name
        for name in org_dir.iterdir()
        if name.is_dir() and (name / "config.json").is_file()
    )


def list_workflows(root: Path) -> list[str]:
    wf_dir = root / "workflows"
    if not wf_dir.is_dir():
        return []
    return sorted(path.stem for path in wf_dir.glob("*.json"))


def load_ai_assistants(root: Path, report: ValidationReport) -> dict[str, dict[str, Any]]:
    path = root / AI_ASSISTANTS_FILE
    if not path.exists():
        report.add(
            StudioError(
                code="E401",
                target=AI_ASSISTANTS_FILE,
                message="ファイルが見つかりません",
            )
        )
        return {}
    data = load_json_file(path, report)
    if data is None or not isinstance(data, dict):
        return {}
    return data


_TALENT_CACHE: dict[str, tuple[tuple, dict[str, dict[str, Any]], list[StudioError]]] = {}


def _scan_talents_uncached(talents_dir: Path, report: ValidationReport) -> dict[str, dict[str, Any]]:
    talents: dict[str, dict[str, Any]] = {}
    for path in sorted(talents_dir.glob("*.json")):
        talent_id = path.stem
        data = load_json_file(path, report)
        if data is None:
            continue
        validate_schema_document(data, "talent", f"talents/{path.name}", report)
        talents[talent_id] = data
    return talents


def scan_talents(root: Path, report: ValidationReport) -> dict[str, dict[str, Any]]:
    talents_dir = root / "talents"
    if not talents_dir.is_dir():
        return {}

    # ワークフローの使用可否を何十回も確かめるので、更新時刻が同じ間は走査と検証を使い回す
    with os.scandir(talents_dir) as entries:
        stamps = sorted(
            (entry.name, entry.stat().st_mtime_ns, entry.stat().st_size)
            for entry in entries
            if entry.name.endswith(".json") and entry.is_file()
        )
    fingerprint = tuple(stamps)
    key = str(talents_dir.resolve())
    cached = _TALENT_CACHE.get(key)
    if cached is None or cached[0] != fingerprint:
        local = ValidationReport()
        talents = _scan_talents_uncached(talents_dir, local)
        cached = (fingerprint, talents, list(local.errors))
        _TALENT_CACHE[key] = cached

    report.extend(cached[2])
    return copy.deepcopy(cached[1])


def load_organization_config(org_id: str, root: Path, report: ValidationReport) -> dict[str, Any] | None:
    path = root / "organizations" / org_id / "config.json"
    if not path.exists():
        report.add(
            StudioError(
                code="E201",
                target=f"organizations/{org_id}",
                message=f"組織 '{org_id}' の config.json がありません",
            )
        )
        return None
    data = load_json_file(path, report)
    if data is None:
        return None
    validate_schema_document(data, "organization", f"organizations/{org_id}/config.json", report)
    return data


_MAPPING_PROFILE_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def model_mapping_filename(profile: str | None = None) -> str:
    return f"model_mapping.{profile}.json" if profile else "model_mapping.json"


def list_mapping_profiles(org_id: str, root: Path) -> list[str]:
    org_dir = root / "organizations" / org_id
    names = (p.name for p in org_dir.glob("model_mapping.*.json"))
    profiles = (n[len("model_mapping.") : -len(".json")] for n in names)
    return sorted(p for p in profiles if _MAPPING_PROFILE_RE.match(p) and p != "example")


def load_model_mapping(
    org_id: str, root: Path, report: ValidationReport, profile: str | None = None
) -> dict[str, dict[str, str]]:
    if profile and not _MAPPING_PROFILE_RE.match(profile):
        report.add(
            StudioError(
                code="E202",
                target=f"organizations/{org_id}",
                message=f"マッピング名 '{profile}' が不正です",
                hint="英数字・ハイフン・アンダースコアだけ使えます",
            )
        )
        return {}
    filename = model_mapping_filename(profile)
    path = root / "organizations" / org_id / filename
    example = root / "organizations" / org_id / "model_mapping.example.json"
    if not path.exists():
        if profile:
            available = list_mapping_profiles(org_id, root)
            hint = f"使えるマッピング: {', '.join(available)}" if available else "この組織に model_mapping.<名前>.json がありません"
        else:
            hint = f"{example.name} をコピーして作成してください" if example.exists() else ""
        report.add(
            StudioError(
                code="E202",
                target=f"organizations/{org_id}/{filename}",
                message="モデル割当ファイルがありません",
                hint=hint,
            )
        )
        return {}
    data = load_json_file(path, report)
    if data is None:
        return {}
    validate_schema_document(data, "model_mapping", f"organizations/{org_id}/{filename}", report)
    if isinstance(data, dict):
        return data
    return {}


def load_studio_config(root: Path) -> dict[str, Any]:
    path = root / STUDIO_CONFIG_FILE
    if not path.exists():
        path = root / STUDIO_CONFIG_EXAMPLE
    if not path.exists():
        return {"stream": True, "temperature": 0.7, "max_parallel_calls": 8}
    report = ValidationReport()
    data = load_json_file(path, report)
    if data is None:
        return {"stream": True, "temperature": 0.7, "max_parallel_calls": 8}
    validate_schema_document(data, "studio_config", path.name, report)
    if not report.ok:
        raise StudioValidationError(report.errors)
    return data


def validate_model_mapping(
    org_id: str,
    org: dict[str, Any],
    mapping: dict[str, dict[str, str]],
    assistants: dict[str, dict[str, Any]],
    report: ValidationReport,
) -> None:
    talent_ids = org.get("talent_ids") or []
    for talent_id in talent_ids:
        entry = mapping.get(talent_id)
        if not entry:
            report.add(
                StudioError(
                    code="E202",
                    target=f"organizations/{org_id}",
                    message=f"talent '{talent_id}' のモデル割当がありません",
                    hint="model_mapping.json に追加してください",
                )
            )
            continue

        assistant = entry.get("assistant", "")
        if assistant in RESERVED_ASSISTANTS:
            continue

        if assistant not in assistants:
            report.add(
                StudioError(
                    code="E203",
                    target="model_mapping",
                    message=f"'{assistant}' は {AI_ASSISTANTS_FILE} にありません",
                )
            )
            continue

        if not entry.get("model"):
            report.add(
                StudioError(
                    code="E204",
                    target="model_mapping",
                    message=f"'{talent_id}' の model が未指定です",
                    hint="assistant が human / mock 以外の場合は必須",
                )
            )


def validate_role_directives(org_id: str, org: dict[str, Any], report: ValidationReport) -> None:
    # キーは人材 ID または workflow_bindings の役割（スロット名）
    allowed = set(org.get("talent_ids") or [])
    for bindings in (org.get("workflow_bindings") or {}).values():
        allowed.update(bindings)
    for key in (org.get("role_directives") or {}):
        if key not in allowed:
            report.add(
                StudioError(
                    code="E206",
                    target=f"organizations/{org_id}",
                    message=f"role_directives の '{key}' が talent_ids にも workflow_bindings のスロット名にもありません",
                )
            )


def validate_talent_refs(org_id: str, org: dict[str, Any], talents: dict[str, Any], report: ValidationReport) -> None:
    for talent_id in org.get("talent_ids") or []:
        if talent_id not in talents:
            report.add(
                StudioError(
                    code="E201",
                    target=f"organizations/{org_id}",
                    message=f"talent '{talent_id}' が talents/ にありません",
                    hint=f"talents/{talent_id}.json を作成するか talent_ids から削除してください",
                )
            )


def load_workflow(workflow_id: str, root: Path, report: ValidationReport) -> dict[str, Any] | None:
    path = root / "workflows" / f"{workflow_id}.json"
    if not path.exists():
        report.add(
            StudioError(
                code="E207",
                target=f"workflows/{workflow_id}.json",
                message=f"ワークフロー '{workflow_id}' が workflows/ にありません",
            )
        )
        return None
    data = load_json_file(path, report)
    if data is None:
        return None
    errors_before_schema = len(report.errors)
    validate_schema_document(data, "workflow", f"workflows/{workflow_id}.json", report)
    if len(report.errors) == errors_before_schema:
        validate_workflow_structure(workflow_id, data, report)
    return data


def workflow_web_search_default(root: Path, workflow_id: str | None) -> bool:
    if not workflow_id:
        return False
    report = ValidationReport()
    workflow = load_workflow(workflow_id, root, report)
    if not report.ok:
        raise StudioValidationError(report.errors)
    return bool(workflow and workflow.get("web_search_default", False))


def load_session_context(
    org_id: str,
    root: Path | str = ".",
    *,
    workflow_id: str | None = None,
    mapping_profile: str | None = None,
) -> SessionContext:
    root_path = Path(root)
    report = ValidationReport()

    talents = scan_talents(root_path, report)
    org = load_organization_config(org_id, root_path, report)
    mapping = load_model_mapping(org_id, root_path, report, mapping_profile)
    assistants = load_ai_assistants(root_path, report)

    if org:
        validate_talent_refs(org_id, org, talents, report)
        if mapping or not mapping_profile:  # 指定マッピングが読めないときは、人材ごとの不足エラーを重ねない
            validate_model_mapping(org_id, org, mapping, assistants, report)
        validate_role_directives(org_id, org, report)
        validate_workflow_binding_talent_refs(org_id, org, report)

        workflow = None
        slot_bindings = None
        if workflow_id:
            workflow = load_workflow(workflow_id, root_path, report)
            if workflow:
                slot_bindings = validate_workflow_bindings(
                    org_id, org, workflow_id, workflow, report
                )
    else:
        workflow = None
        slot_bindings = None

    if not report.ok:
        raise StudioValidationError(report.errors)

    studio_config = load_studio_config(root_path)

    return SessionContext(
        root=root_path,
        org_id=org_id,
        org=org or {},
        talents=talents,
        model_mapping=mapping,
        assistants=assistants,
        studio_config=studio_config,
        workflow_id=workflow_id,
        workflow=workflow if workflow_id else None,
        slot_bindings=slot_bindings,
        mapping_profile=mapping_profile or None,
    )


_WORKFLOW_AVAILABILITY_CACHE: dict[
    tuple[str, str], tuple[tuple, dict[str | None, bool]]
] = {}


def _workflow_availability_results(root: Path, org_id: str) -> dict[str | None, bool]:
    stamps = []
    for pattern in (f"organizations/{org_id}/*.json", "workflows/*.json", "talents/*.json", "*.json"):
        for path in sorted(root.glob(pattern)):
            stat = path.stat()
            stamps.append((path.as_posix(), stat.st_mtime_ns, stat.st_size))
    fingerprint = tuple(stamps)

    key = (str(root), org_id)
    cached = _WORKFLOW_AVAILABILITY_CACHE.get(key)
    if cached is None or cached[0] != fingerprint:
        cached = (fingerprint, {})
        _WORKFLOW_AVAILABILITY_CACHE[key] = cached
    return cached[1]


def _workflow_is_available(
    results: dict[str | None, bool],
    root: Path,
    org_id: str,
    workflow_id: str | None,
) -> bool:
    workflow = workflow_id or None
    if workflow not in results:
        try:
            load_session_context(org_id, root, workflow_id=workflow)
            results[workflow] = True
        except StudioValidationError:
            results[workflow] = False
    return results[workflow]


def workflow_available_for_org(root: Path, org_id: str, workflow_id: str | None) -> bool:
    if not org_id:
        return workflow_id in (None, "")
    return _workflow_is_available(
        _workflow_availability_results(root, org_id), root, org_id, workflow_id
    )


def available_workflows_for_org(root: Path, org_id: str) -> list[str]:
    if not org_id:
        return []
    results = _workflow_availability_results(root, org_id)
    return [
        workflow_id
        for workflow_id in list_workflows(root)
        if _workflow_is_available(results, root, org_id, workflow_id)
    ]


def _expand_attachment_path(path: Path) -> list[Path]:
    """ファイルまたはディレクトリを添付読込用のファイル一覧に展開する。"""
    if not path.exists():
        return [path]
    if path.is_file():
        return [path]
    if not path.is_dir():
        return [path]

    files: list[Path] = []
    for child in sorted(path.rglob("*")):
        if not child.is_file():
            continue
        rel_parts = child.relative_to(path).parts
        if any(part.startswith(".") or part == "__pycache__" for part in rel_parts):
            continue
        ext = child.suffix.lower()
        if ext and ext not in SUPPORTED_TEXT_EXTENSIONS:
            continue
        files.append(child)
    return files


def read_attachment_files(
    paths: list[Path],
    limits: dict[str, int],
) -> tuple[str, ValidationReport]:
    report = ValidationReport()
    max_files = limits.get("max_files", 5)
    max_file_size_kb = limits.get("max_file_size_kb", 256)
    max_total_chars = limits.get("max_total_chars", 80000)

    if len(paths) > max_files:
        report.add(
            StudioError(
                code="E402",
                target="--files",
                message=f"添付ファイル数が上限 ({max_files}) を超えています",
            )
        )
        return "", report

    chunks: list[str] = []
    total_chars = 0
    for path in paths:
        expanded = _expand_attachment_path(path)
        if path.is_dir() and path.exists() and not expanded:
            report.add(
                StudioError(
                    code="E101",
                    target=str(path),
                    message="ディレクトリに読み込み可能なテキストファイルがありません",
                )
            )
            continue

        for file_path in expanded:
            if not file_path.exists():
                report.add(
                    StudioError(
                        code="E101",
                        target=str(file_path),
                        message="ファイルが見つかりません",
                    )
                )
                continue
            if not file_path.is_file():
                report.add(
                    StudioError(
                        code="E101",
                        target=str(file_path),
                        message="ファイルではないパスです",
                    )
                )
                continue
            size_kb = file_path.stat().st_size / 1024
            if size_kb > max_file_size_kb:
                report.add(
                    StudioError(
                        code="E402",
                        target=str(file_path),
                        message=f"ファイルサイズが上限 ({max_file_size_kb}KB) を超えています",
                    )
                )
                continue
            try:
                text = file_path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                report.add(
                    StudioError(
                        code="E101",
                        target=str(file_path),
                        message="UTF-8 テキストとして読み込めません",
                    )
                )
                continue
            except OSError as e:
                report.add(
                    StudioError(
                        code="E101",
                        target=str(file_path),
                        message=f"読み込みに失敗しました: {e}",
                    )
                )
                continue
            total_chars += len(text)
            if total_chars > max_total_chars:
                report.add(
                    StudioError(
                        code="E402",
                        target="--files",
                        message=f"添付文字数合計が上限 ({max_total_chars}) を超えています",
                    )
                )
                break
            label = file_path.as_posix()
            chunks.append(f"### {label}\n{text}")
        if total_chars > max_total_chars:
            break

    return "\n\n".join(chunks), report
