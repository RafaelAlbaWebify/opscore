from __future__ import annotations

import json
import sqlite3
from contextlib import closing, suppress
from pathlib import Path
from uuid import uuid4

from opscore.assessment import InvestigationAssessment
from opscore.history import (
    IncidentHistoryStore,
    IncidentRevision,
    IncidentRevisionMetadata,
    RevisionType,
)
from opscore.models import EvidenceItem, IncidentAnalysis, IncidentBundle
from opscore.reports import render_markdown


class EvidenceConflict(ValueError):
    """Evidence identity is already present or ambiguous."""


class EvidenceTargetError(ValueError):
    """Evidence target is not in the service inventory."""


class IncidentMissing(LookupError):
    """Incident does not exist."""


class IncidentStore:
    """Current JSON persistence plus append-only SQLite incident history."""

    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace
        self.incidents_dir = workspace / "incidents"
        self.analyses_dir = workspace / "analyses"
        self.assessments_dir = workspace / "assessments"
        self.reports_dir = workspace / "reports"
        for directory in (
            self.incidents_dir,
            self.analyses_dir,
            self.assessments_dir,
            self.reports_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)
        self.history = IncidentHistoryStore(workspace)

    def _bundle_path(self, incident_id: str) -> Path:
        IncidentHistoryStore.validate_incident_id(incident_id)
        return self.incidents_dir / f"{incident_id}.json"

    def _analysis_path(self, incident_id: str) -> Path:
        IncidentHistoryStore.validate_incident_id(incident_id)
        return self.analyses_dir / f"{incident_id}.json"

    def _assessment_path(self, incident_id: str) -> Path:
        IncidentHistoryStore.validate_incident_id(incident_id)
        return self.assessments_dir / f"{incident_id}.json"

    def _report_path(self, incident_id: str) -> Path:
        IncidentHistoryStore.validate_incident_id(incident_id)
        return self.reports_dir / f"{incident_id}.md"

    @staticmethod
    def _write_text_atomic(path: Path, content: str) -> None:
        IncidentStore._write_bytes_atomic(path, content.encode())

    @staticmethod
    def _write_bytes_atomic(path: Path, content: bytes) -> None:
        temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
        try:
            temporary.write_bytes(content)
            temporary.replace(path)
        finally:
            with suppress(FileNotFoundError):
                temporary.unlink()

    def bundle_exists(self, incident_id: str) -> bool:
        return self._bundle_path(incident_id).exists()

    def _persist_bundle(self, bundle: IncidentBundle, connection: sqlite3.Connection) -> Path:
        incident_id = bundle.incident.incident_id
        path = self._bundle_path(incident_id)
        payload = bundle.model_dump(mode="json")
        before = path.read_bytes() if path.exists() else None
        # Refuse further writes if the current JSON diverges from recorded history.
        row = connection.execute(
            "SELECT payload_json FROM incident_revisions "
            "WHERE incident_id = ? AND revision_type = 'bundle' "
            "ORDER BY revision_number DESC LIMIT 1", (incident_id,),
        ).fetchone()
        if row is not None and (before is None or json.loads(before) != json.loads(row[0])):
            raise RuntimeError("Current incident JSON differs from latest bundle revision")
        published = False
        try:
            self.history.append(incident_id, RevisionType.BUNDLE, payload, connection=connection)
            self._write_text_atomic(path, json.dumps(payload, indent=2, sort_keys=True))
            published = True
            connection.commit()
        except BaseException:
            if published and connection.in_transaction:
                if before is None:
                    path.unlink()
                else:
                    self._write_bytes_atomic(path, before)
            raise
        return path

    def save_bundle(self, bundle: IncidentBundle, *, create_only: bool = False) -> Path:
        with closing(self.history._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if create_only and self.bundle_exists(bundle.incident.incident_id):
                raise EvidenceConflict("incident already exists")
            return self._persist_bundle(bundle, connection)

    def append_evidence(
        self, incident_id: str, items: list[EvidenceItem], *, require_service: bool = True,
    ) -> IncidentBundle:
        with closing(self.history._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            bundle = self.load_bundle(incident_id)
            if bundle is None:
                raise IncidentMissing("incident not found")
            service_ids = {service.service_id for service in bundle.services}
            if require_service and any(item.target_reference not in service_ids for item in items):
                raise EvidenceTargetError("target_reference is not an incident service")
            existing_ids = {item.evidence_id for item in bundle.evidence}
            incoming_ids = [item.evidence_id for item in items]
            if (
                len(set(incoming_ids)) != len(incoming_ids)
                or existing_ids.intersection(incoming_ids)
            ):
                raise EvidenceConflict("evidence already exists")
            # Older preview imports lack a format. Do not silently duplicate them.
            for item in items:
                if item.source_system != "opscore-operational-import":
                    continue
                if any(
                    old.source_system == item.source_system
                    and old.evidence_type == item.evidence_type
                    and old.target_reference == item.target_reference
                    and old.normalized_data.get("source_sha256")
                    == item.normalized_data.get("source_sha256")
                    and "input_format" not in old.normalized_data
                    for old in bundle.evidence
                ):
                    raise EvidenceConflict("legacy operational import requires review")
            updated = IncidentBundle.model_validate({
                **bundle.model_dump(), "evidence": [*bundle.evidence, *items],
            })
            self._persist_bundle(updated, connection)
            return updated

    def load_bundle(self, incident_id: str) -> IncidentBundle | None:
        path = self._bundle_path(incident_id)
        if not path.exists():
            return None
        return IncidentBundle.model_validate_json(path.read_text(encoding="utf-8"))

    def list_bundles(self) -> list[IncidentBundle]:
        return [
            IncidentBundle.model_validate_json(path.read_text(encoding="utf-8"))
            for path in sorted(self.incidents_dir.glob("inc-*.json"))
        ]

    def save_analysis(self, analysis: IncidentAnalysis) -> tuple[Path, Path]:
        incident_id = analysis.incident.incident_id
        analysis_path = self._analysis_path(incident_id)
        report_path = self._report_path(incident_id)
        payload = analysis.model_dump(mode="json")
        serialized = json.dumps(payload, indent=2, sort_keys=True)
        report = render_markdown(analysis, self.load_assessment(incident_id))
        with self.history._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                self.history.append(
                    incident_id,
                    RevisionType.ANALYSIS,
                    payload,
                    connection=connection,
                )
                self._write_text_atomic(analysis_path, serialized)
                self._write_text_atomic(report_path, report)
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return analysis_path, report_path

    def load_analysis(self, incident_id: str) -> IncidentAnalysis | None:
        path = self._analysis_path(incident_id)
        if not path.exists():
            return None
        return IncidentAnalysis.model_validate_json(path.read_text(encoding="utf-8"))

    def save_assessment(self, assessment: InvestigationAssessment) -> Path:
        incident_id = assessment.incident_id
        path = self._assessment_path(incident_id)
        payload = assessment.model_dump(mode="json")
        serialized = json.dumps(payload, indent=2, sort_keys=True)
        analysis = self.load_analysis(incident_id)
        with self.history._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                self.history.append(
                    incident_id,
                    RevisionType.ASSESSMENT,
                    payload,
                    created_at=assessment.assessed_at,
                    connection=connection,
                )
                self._write_text_atomic(path, serialized)
                if analysis is not None:
                    self._write_text_atomic(
                        self._report_path(incident_id),
                        render_markdown(analysis, assessment),
                    )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return path

    def load_assessment(self, incident_id: str) -> InvestigationAssessment | None:
        path = self._assessment_path(incident_id)
        if not path.exists():
            return None
        return InvestigationAssessment.model_validate_json(path.read_text(encoding="utf-8"))

    def load_report(self, incident_id: str) -> str | None:
        path = self._report_path(incident_id)
        if not path.exists():
            return None
        return path.read_text(encoding="utf-8")

    def list_revisions(self, incident_id: str) -> list[IncidentRevisionMetadata]:
        return self.history.list_revisions(incident_id)

    def get_revision(
        self, incident_id: str, revision_number: int
    ) -> IncidentRevision | None:
        return self.history.get_revision(incident_id, revision_number)
