"""Durable recovery records under state/recovery/ and the append-only audit log.

Every write is atomic (temp file + rename). The audit log is append-only and fsynced; if it cannot be
written, the caller must not proceed with a state-changing action.
"""

import fcntl
import json
import os
import re
from contextlib import contextmanager
from pathlib import Path

from pydantic import BaseModel

from execution.approval import ApprovalRecord
from execution.schemas import (
    AuthorizationResult, ExecutionRecord, IncidentLedger, RecoveryProposal, VerificationResult, now,
)
from incidents.config import STATE_DIR

RECOVERY_DIR = STATE_DIR / "recovery"
MAX_ERROR_CHARS = 500
_SECRET_PATTERNS = [
    (re.compile(r"(://[^:/\s]+:)[^@\s]+@"), r"\1***@"),  # credentials in URLs
    (re.compile(r"(?i)((?:password|passwd|secret|token)[\w-]*\s*[=:]\s*)\S+"), r"\1***"),
]


class AuditError(RuntimeError):
    """The audit trail could not be written. State-changing work must not continue."""


class ServiceBusy(RuntimeError):
    """Another recovery operation holds the lock for this service."""


def sanitize(text: str | None, limit: int = MAX_ERROR_CHARS) -> str | None:
    if text is None:
        return None
    for pattern, repl in _SECRET_PATTERNS:
        text = pattern.sub(repl, text)
    return text if len(text) <= limit else text[:limit] + "...[truncated]"


class Ledger:
    def __init__(self, root: Path = RECOVERY_DIR) -> None:
        self.root = root
        for sub in ("proposals", "authorizations", "executions", "verifications", "incidents", "claims", "locks",
                    "approvals"):
            (root / sub).mkdir(parents=True, exist_ok=True)
        self.audit_file = root / "audit.jsonl"

    # --- generic -------------------------------------------------------------------------------

    def _path(self, kind: str, record_id: str) -> Path:
        if not re.fullmatch(r"[A-Z]+-[0-9A-Za-z-]{4,64}", record_id):
            raise ValueError(f"invalid record id {record_id!r}")
        return self.root / kind / f"{record_id}.json"

    def _write(self, kind: str, record_id: str, model: BaseModel) -> None:
        path = self._path(kind, record_id)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(model.model_dump_json(indent=2))
        os.replace(tmp, path)

    def _read(self, kind: str, record_id: str, model: type[BaseModel]):
        path = self._path(kind, record_id)
        return model.model_validate_json(path.read_text()) if path.exists() else None

    # --- audit ---------------------------------------------------------------------------------

    def audit(self, event_type: str, *, incident_id: str | None, actor: str, status: str | None = None,
              reason_code: str | None = None, policy_fingerprint: str | None = None, **metadata) -> dict:
        event = {
            "ts": now().isoformat(), "event_type": event_type, "incident_id": incident_id, "actor": actor,
            "status": status, "reason_code": reason_code, "policy_fingerprint": policy_fingerprint,
            **{k: (sanitize(v) if isinstance(v, str) else v) for k, v in metadata.items()},
        }
        try:
            with self.audit_file.open("a") as f:
                f.write(json.dumps(event, default=str) + "\n")
                f.flush()
                os.fsync(f.fileno())
        except OSError as exc:
            raise AuditError(f"audit write failed: {exc}") from exc
        return event

    def audit_events(self, incident_id: str | None = None) -> list[dict]:
        if not self.audit_file.exists():
            return []
        events = [json.loads(line) for line in self.audit_file.read_text().splitlines() if line.strip()]
        return [e for e in events if incident_id is None or e.get("incident_id") == incident_id]

    # --- records -------------------------------------------------------------------------------

    def save_proposal(self, p: RecoveryProposal) -> None:
        self._write("proposals", p.proposal_id, p)

    def load_proposal(self, proposal_id: str) -> RecoveryProposal | None:
        return self._read("proposals", proposal_id, RecoveryProposal)

    def save_authorization(self, a: AuthorizationResult) -> None:
        self._write("authorizations", a.authorization_id, a)

    def save_execution(self, e: ExecutionRecord) -> None:
        self._write("executions", e.execution_id, e)

    def load_execution(self, execution_id: str) -> ExecutionRecord | None:
        return self._read("executions", execution_id, ExecutionRecord)

    def save_approval(self, a: ApprovalRecord) -> None:
        self._write("approvals", a.approval_id, a)

    def save_verification(self, v: VerificationResult) -> None:
        self._write("verifications", v.verification_id, v)

    def incident(self, incident_id: str) -> IncidentLedger:
        return self._read("incidents", incident_id, IncidentLedger) or IncidentLedger(
            incident_id=incident_id, updated_at=now())

    def save_incident(self, ledger: IncidentLedger) -> None:
        self._write("incidents", ledger.incident_id, ledger.model_copy(update={"updated_at": now()}))

    def executions_for(self, incident_id: str) -> list[ExecutionRecord]:
        return [e for eid in self.incident(incident_id).execution_ids if (e := self.load_execution(eid))]

    # --- duplicate protection and locking -------------------------------------------------------

    def claim(self, proposal_id: str) -> bool:
        """Atomically mark a proposal as submitted. Returns False if it was already claimed."""
        try:
            fd = os.open(self._path("claims", proposal_id), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            return False
        os.write(fd, now().isoformat().encode())
        os.close(fd)
        return True

    def claim_result(self, proposal_id: str) -> dict | None:
        path = self.root / "claims" / f"{proposal_id}.result.json"
        return json.loads(path.read_text()) if path.exists() else None

    def save_claim_result(self, proposal_id: str, result: dict) -> None:
        path = self.root / "claims" / f"{proposal_id}.result.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(result, default=str, indent=2))
        os.replace(tmp, path)

    @contextmanager
    def service_lock(self, service: str):
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", service):
            raise ValueError(f"invalid service name {service!r}")
        with (self.root / "locks" / f"{service}.lock").open("w") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ServiceBusy(f"a recovery operation on {service} is already in progress")
            try:
                yield
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
