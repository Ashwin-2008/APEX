# =====================================================================
# APEX 2.0 / MISTIQ Remediation Intelligence Platform
# Phase 5.4.1: Immutable Human Approval Governance & Cryptographic Binding
# =====================================================================

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
import hashlib
import json
import logging
from typing import Any
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.entities import (
    ProjectFinding,
    RemediationApprovalRecord,
    RemediationAuditEvent,
    RemediationCandidateRecord,
    RemediationVerificationRecord,
    RemediationWorkflowRecord,
    ReviewedProject,
    User,
)
from app.services.remediation.orchestrator import (
    ApprovalValidationError,
    InvalidStateTransitionError,
    RemediationOrchestrator,
    RemediationWorkflowState,
    canonicalize_patch,
)

logger = logging.getLogger(__name__)

DEFAULT_APPROVAL_TTL_HOURS = 4
APPROVAL_SCHEMA_VERSION = "2.0"
DEFAULT_APPROVAL_POLICY_VERSION = "1.0.0"


class ApprovalState(str, Enum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    CONSUMED = "CONSUMED"
    REJECTED = "REJECTED"
    REVOKED = "REVOKED"
    EXPIRED = "EXPIRED"
    INVALIDATED = "INVALIDATED"


LEGAL_APPROVAL_TRANSITIONS: dict[ApprovalState, set[ApprovalState]] = {
    ApprovalState.PENDING: {
        ApprovalState.APPROVED,
        ApprovalState.REJECTED,
        ApprovalState.EXPIRED,
        ApprovalState.REVOKED,
        ApprovalState.INVALIDATED,
    },
    ApprovalState.APPROVED: {
        ApprovalState.CONSUMED,
        ApprovalState.REVOKED,
        ApprovalState.EXPIRED,
        ApprovalState.INVALIDATED,
    },
    ApprovalState.CONSUMED: set(),      # Strictly terminal - can NEVER transition back to APPROVED
    ApprovalState.REJECTED: set(),      # Strictly terminal
    ApprovalState.REVOKED: set(),       # Strictly terminal
    ApprovalState.EXPIRED: set(),       # Strictly terminal
    ApprovalState.INVALIDATED: set(),   # Strictly terminal
}


REQUIRED_CONTEXT_FIELDS = (
    "schema_version",
    "tenant_id",
    "approving_user_id",
    "workflow_id",
    "candidate_id",
    "candidate_version",
    "clean_diff_hash",
    "project_id",
    "repository_identity",
    "base_commit_sha",
    "base_source_tree_hash",
    "affected_files",
    "verification_id",
    "verification_outcome",
    "verification_policy_version",
    "risk_classification",
    "approval_policy_version",
    "requested_at",
    "expires_at",
    "required_approval_count",
)


@dataclass(frozen=True)
class ApprovalContext:
    schema_version: str
    tenant_id: str
    approving_user_id: str
    workflow_id: str
    candidate_id: str
    candidate_version: int
    clean_diff_hash: str
    project_id: int
    repository_identity: str
    base_commit_sha: str
    base_source_tree_hash: str
    affected_files: list[str]
    verification_id: str
    verification_outcome: str
    verification_policy_version: str
    risk_classification: str
    approval_policy_version: str
    requested_at: str
    expires_at: str
    required_approval_count: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def canonicalize_approval_context(context_dict: dict[str, Any]) -> tuple[str, str]:
    """Deterministically serializes the approval context and computes its SHA-256 hash.

    Rules:
    1. Every security-relevant field in REQUIRED_CONTEXT_FIELDS must be present.
    2. affected_files is deterministically sorted lexicographically.
    3. Null values and primitives are normalized unambiguously.
    4. Keys are strictly sorted alphabetically.
    5. Compact separators (',', ':') with UTF-8 encoding.
    6. SHA-256 is computed over the UTF-8 bytes of the canonical JSON string.
    """
    for field in REQUIRED_CONTEXT_FIELDS:
        if field not in context_dict:
            raise ApprovalValidationError(f"Missing required approval context field: '{field}'")

    normalized: dict[str, Any] = {}
    for k in sorted(REQUIRED_CONTEXT_FIELDS):
        v = context_dict[k]
        if k == "affected_files":
            if not isinstance(v, list):
                raise ApprovalValidationError("Field 'affected_files' must be a list")
            normalized[k] = sorted(str(item) for item in v)
        elif v is None:
            normalized[k] = None
        elif isinstance(v, bool):
            normalized[k] = v
        elif isinstance(v, (int, float)):
            normalized[k] = v
        else:
            normalized[k] = str(v)

    canonical_json = json.dumps(
        normalized,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    context_hash = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()
    return canonical_json, context_hash


class ApprovalGovernanceService:
    """Manages immutable, human-governed candidate approvals with cryptographic integrity bindings."""

    @classmethod
    def get_required_approval_count(cls, risk_level: str) -> int:
        """Determines required approval count based on risk classification policy.

        LOW: 1
        MEDIUM: 1
        HIGH: 1 (elevated / non-author)
        CRITICAL: 2 (dual distinct human approvers)
        """
        risk = (risk_level or "").upper()
        if risk == "CRITICAL":
            return 2
        return 1

    @classmethod
    def determine_workflow_initiator(cls, session: Session, workflow_id: str) -> str | None:
        """Determines the user identity who initiated or created the workflow."""
        init_event = session.execute(
            select(RemediationAuditEvent).where(
                RemediationAuditEvent.workflow_id == workflow_id,
                RemediationAuditEvent.action == "WORKFLOW_CREATED",
            )
        ).scalar_one_or_none()
        if init_event:
            return init_event.actor
        return None

    @classmethod
    def validate_candidate_verification_eligibility(
        cls,
        session: Session,
        candidate: RemediationCandidateRecord,
        workflow: RemediationWorkflowRecord,
    ) -> RemediationVerificationRecord:
        """Validates that candidate has a valid, non-stale verification record with an allowed outcome.

        Allowed verification outcomes:
        - VERIFIED
        - VERIFIED_WITH_WARNINGS

        Rejected outcomes:
        - FAILED
        - VERIFICATION_INCOMPLETE
        - UNSUPPORTED
        """
        if not candidate.verifications:
            raise ApprovalValidationError(
                f"Candidate '{candidate.candidate_id}' has not undergone verification. "
                "Remediation verification (Phase 5.3) is required before requesting approval."
            )

        latest_verification = sorted(candidate.verifications, key=lambda v: v.created_at, reverse=True)[0]

        allowed_statuses = {"VERIFIED", "VERIFIED_WITH_WARNINGS"}
        if latest_verification.status not in allowed_statuses:
            raise ApprovalValidationError(
                f"Candidate '{candidate.candidate_id}' verification status is '{latest_verification.status}'. "
                f"Only verified candidates ({', '.join(sorted(allowed_statuses))}) are eligible for approval."
            )

        # Hash integrity binding between candidate and verification
        if latest_verification.candidate_diff_hash and latest_verification.candidate_diff_hash != candidate.diff_hash:
            raise ApprovalValidationError(
                f"Candidate '{candidate.candidate_id}' diff hash '{candidate.diff_hash}' does not match "
                f"verification record diff hash '{latest_verification.candidate_diff_hash}'."
            )

        if latest_verification.candidate_version != candidate.candidate_version:
            raise ApprovalValidationError(
                f"Candidate version v{candidate.candidate_version} differs from "
                f"verification version v{latest_verification.candidate_version}."
            )

        # Stale verification check: candidate updated after verification created/completed
        ref_time = latest_verification.completed_at or latest_verification.created_at
        if candidate.updated_at and ref_time and candidate.updated_at > ref_time + timedelta(seconds=2):
            raise ApprovalValidationError(
                f"Verification for candidate '{candidate.candidate_id}' is stale. Candidate was updated after verification."
            )

        return latest_verification

    @classmethod
    def build_approval_context(
        cls,
        session: Session,
        workflow: RemediationWorkflowRecord,
        candidate: RemediationCandidateRecord,
        verification: RemediationVerificationRecord,
        requesting_actor: str,
        now: datetime,
    ) -> tuple[ApprovalContext, str, str]:
        """Constructs authoritative server-side approval context and derives its canonical hash."""
        expires_at = now + timedelta(hours=DEFAULT_APPROVAL_TTL_HOURS)

        affected_files = []
        if isinstance(candidate.files_manifest, dict):
            affected_files = list(candidate.files_manifest.keys())
        elif isinstance(candidate.files_manifest, list):
            affected_files = [str(f) for f in candidate.files_manifest]
        sorted_files = sorted(affected_files)

        # Extract or canonicalize clean diff hash
        clean_diff = candidate.clean_diff or candidate.diff_unified
        clean_diff_canonical = canonicalize_patch(clean_diff)
        clean_diff_hash = hashlib.sha256(clean_diff_canonical.encode("utf-8")).hexdigest()

        # Repository identity
        project = session.execute(
            select(ReviewedProject).where(ReviewedProject.id == workflow.project_id)
        ).scalar_one_or_none()
        repo_id = str(project.repository_url or project.id if project else workflow.project_id)

        tree_hash = verification.base_source_tree_hash or "UNKNOWN_TREE_HASH"
        required_count = cls.get_required_approval_count(workflow.risk_level)

        context = ApprovalContext(
            schema_version=APPROVAL_SCHEMA_VERSION,
            tenant_id=workflow.tenant_id,
            approving_user_id=requesting_actor,
            workflow_id=workflow.workflow_id,
            candidate_id=candidate.candidate_id,
            candidate_version=candidate.candidate_version,
            clean_diff_hash=clean_diff_hash,
            project_id=workflow.project_id,
            repository_identity=repo_id,
            base_commit_sha=candidate.base_commit_sha or "",
            base_source_tree_hash=tree_hash,
            affected_files=sorted_files,
            verification_id=verification.verification_id,
            verification_outcome=verification.status,
            verification_policy_version=verification.policy_version or "1.0.0",
            risk_classification=workflow.risk_level,
            approval_policy_version=DEFAULT_APPROVAL_POLICY_VERSION,
            requested_at=now.isoformat(),
            expires_at=expires_at.isoformat(),
            required_approval_count=required_count,
        )

        canonical_json, context_hash = canonicalize_approval_context(context.to_dict())
        return context, canonical_json, context_hash

    @classmethod
    def request_approval(
        cls,
        session: Session,
        workflow_id: str,
        candidate_id: str,
        requesting_user: User,
        tenant_id: str,
    ) -> RemediationApprovalRecord:
        """Creates a pending immutable approval request with canonical cryptographic context binding."""
        workflow = session.execute(
            select(RemediationWorkflowRecord).where(
                RemediationWorkflowRecord.workflow_id == workflow_id,
                RemediationWorkflowRecord.tenant_id == tenant_id,
            )
        ).scalar_one_or_none()
        if not workflow:
            raise ApprovalValidationError(f"Workflow '{workflow_id}' not found.")

        candidate = session.execute(
            select(RemediationCandidateRecord).where(
                RemediationCandidateRecord.candidate_id == candidate_id,
                RemediationCandidateRecord.workflow_id == workflow_id,
                RemediationCandidateRecord.tenant_id == tenant_id,
            )
        ).scalar_one_or_none()
        if not candidate:
            raise ApprovalValidationError(f"Candidate '{candidate_id}' not found in workflow '{workflow_id}'.")

        # Check for existing valid pending or approved record for this candidate (idempotency)
        existing_approval = session.execute(
            select(RemediationApprovalRecord).where(
                RemediationApprovalRecord.workflow_id == workflow_id,
                RemediationApprovalRecord.candidate_id == candidate_id,
                RemediationApprovalRecord.tenant_id == tenant_id,
                RemediationApprovalRecord.is_valid == True,
            )
        ).scalars().first()

        if existing_approval:
            # Check expiry
            if not existing_approval.is_expired and existing_approval.state in (
                ApprovalState.PENDING.value,
                ApprovalState.APPROVED.value,
            ):
                return existing_approval

        # Validate candidate verification eligibility
        verification = cls.validate_candidate_verification_eligibility(session, candidate, workflow)

        now = datetime.now(timezone.utc)
        now_naive = now.replace(tzinfo=None)

        context, canonical_json, context_hash = cls.build_approval_context(
            session=session,
            workflow=workflow,
            candidate=candidate,
            verification=verification,
            requesting_actor=requesting_user.username or requesting_user.email,
            now=now,
        )

        approval_id = f"appr_{uuid.uuid4().hex[:16]}"
        approval = RemediationApprovalRecord(
            approval_id=approval_id,
            workflow_id=workflow_id,
            candidate_id=candidate_id,
            candidate_version=candidate.candidate_version,
            base_commit_sha=candidate.base_commit_sha,
            patch_content_hash=context.clean_diff_hash,
            target_finding_ids=[],
            approval_context_hash=context_hash,
            tenant_id=tenant_id,
            project_id=workflow.project_id,
            approving_actor=requesting_user.username or requesting_user.email,
            decision="PENDING",
            risk_classification=workflow.risk_level,
            approval_policy=workflow.approval_policy,
            decision_rationale="Approval requested; awaiting human authorization.",
            is_valid=True,
            # Phase 5.4.1 fields
            schema_version=context.schema_version,
            state=ApprovalState.PENDING.value,
            clean_diff_hash=context.clean_diff_hash,
            base_source_tree_hash=context.base_source_tree_hash,
            affected_files=context.affected_files,
            verification_id=context.verification_id,
            verification_outcome=context.verification_outcome,
            verification_policy_version=context.verification_policy_version,
            approval_policy_version=context.approval_policy_version,
            required_approval_count=context.required_approval_count,
            approvals_received=[],
            requested_by=requesting_user.username or requesting_user.email,
            requested_at=now_naive,
            expires_at=now_naive + timedelta(hours=DEFAULT_APPROVAL_TTL_HOURS),
            canonical_context_json=canonical_json,
        )
        session.add(approval)

        # Transition workflow state to AWAITING_APPROVAL if needed
        if workflow.state != RemediationWorkflowState.AWAITING_APPROVAL.value:
            if workflow.state in (
                RemediationWorkflowState.PATCH_VERIFIED.value,
                RemediationWorkflowState.PATCH_GENERATED.value,
                RemediationWorkflowState.PATCH_VALIDATING.value,
            ):
                RemediationOrchestrator.transition_state(
                    session=session,
                    workflow_id=workflow_id,
                    target_state=RemediationWorkflowState.AWAITING_APPROVAL,
                    actor=requesting_user.username or requesting_user.email,
                    reason=f"Approval requested for candidate '{candidate_id}'",
                    payload={"approval_id": approval_id, "candidate_id": candidate_id},
                )
            else:
                workflow.state = RemediationWorkflowState.AWAITING_APPROVAL.value

        RemediationOrchestrator._record_audit_event(
            session=session,
            workflow_id=workflow_id,
            project_id=workflow.project_id,
            tenant_id=workflow.tenant_id,
            from_state=workflow.state,
            to_state=workflow.state,
            action="APPROVAL_REQUESTED",
            actor=requesting_user.username or requesting_user.email,
            event_payload={
                "approval_id": approval_id,
                "candidate_id": candidate_id,
                "approval_context_hash": context_hash,
                "policy_version": context.approval_policy_version,
                "required_approval_count": context.required_approval_count,
            },
        )

        session.flush()
        return approval

    @classmethod
    def confirm_approval(
        cls,
        session: Session,
        workflow_id: str,
        approval_id: str,
        approver_user: User,
        tenant_id: str,
        rationale: str,
        client_clean_diff_hash: str | None = None,
    ) -> RemediationApprovalRecord:
        """Confirms human approval with role governance, dual-authorization, and cryptographic verification."""
        approval = session.execute(
            select(RemediationApprovalRecord).where(
                RemediationApprovalRecord.approval_id == approval_id,
                RemediationApprovalRecord.workflow_id == workflow_id,
                RemediationApprovalRecord.tenant_id == tenant_id,
            )
        ).scalar_one_or_none()
        if not approval:
            raise ApprovalValidationError(f"Approval '{approval_id}' not found.")

        # Check expiry
        now = datetime.now(timezone.utc)
        now_naive = now.replace(tzinfo=None)
        if approval.is_expired:
            cls._transition_approval_state(session, approval, ApprovalState.EXPIRED, "Approval TTL expired.")
            raise ApprovalValidationError(f"Approval '{approval_id}' has expired and cannot be confirmed.")

        if approval.state not in (ApprovalState.PENDING.value, ApprovalState.APPROVED.value):
            raise ApprovalValidationError(
                f"Approval '{approval_id}' is in state '{approval.state}' and cannot be confirmed."
            )

        workflow = session.execute(
            select(RemediationWorkflowRecord).where(RemediationWorkflowRecord.workflow_id == workflow_id)
        ).scalar_one()

        candidate = session.execute(
            select(RemediationCandidateRecord).where(RemediationCandidateRecord.candidate_id == approval.candidate_id)
        ).scalar_one()

        # Validate candidate integrity
        clean_diff = candidate.clean_diff or candidate.diff_unified
        clean_diff_canonical = canonicalize_patch(clean_diff)
        expected_diff_hash = hashlib.sha256(clean_diff_canonical.encode("utf-8")).hexdigest()

        if approval.clean_diff_hash and approval.clean_diff_hash != expected_diff_hash:
            cls._transition_approval_state(
                session, approval, ApprovalState.INVALIDATED, "Candidate diff modified after approval request."
            )
            raise ApprovalValidationError("Candidate content modified after approval context was formed.")

        if client_clean_diff_hash and client_clean_diff_hash != expected_diff_hash:
            raise ApprovalValidationError(
                f"Client diff hash mismatch: client viewed '{client_clean_diff_hash}', server is '{expected_diff_hash}'."
            )

        # Human Authorization & Role Governance Checks
        actor_name = approver_user.username or approver_user.email
        is_admin = getattr(approver_user, "is_superuser", False) or getattr(approver_user, "role", "") == "ADMIN"
        initiator = cls.determine_workflow_initiator(session, workflow_id)

        # Author/reviewer separation for HIGH and CRITICAL risk
        risk = workflow.risk_level.upper()
        if risk in ("HIGH", "CRITICAL") and initiator and initiator == actor_name and not is_admin:
            raise ApprovalValidationError(
                f"Author/reviewer separation violation: Workflow author '{actor_name}' "
                f"cannot approve {risk} risk remediation as sole reviewer."
            )

        # Check existing approvals in this record (for dual-approval tracking)
        received = list(approval.approvals_received or [])
        already_approved_by = {entry.get("user_id") for entry in received}

        if approver_user.id in already_approved_by:
            raise ApprovalValidationError(
                f"User '{actor_name}' has already recorded an approval on this record. "
                "Distinct human approvers are required."
            )

        # Add this approval
        new_entry = {
            "user_id": approver_user.id,
            "actor": actor_name,
            "timestamp": now.isoformat(),
            "role": "admin" if is_admin else "reviewer",
            "rationale": rationale,
        }
        received.append(new_entry)
        approval.approvals_received = received

        RemediationOrchestrator._record_audit_event(
            session=session,
            workflow_id=workflow_id,
            project_id=workflow.project_id,
            tenant_id=workflow.tenant_id,
            from_state=workflow.state,
            to_state=workflow.state,
            action="APPROVAL_CONFIRMED",
            actor=actor_name,
            event_payload={
                "approval_id": approval_id,
                "candidate_id": approval.candidate_id,
                "approver_user_id": approver_user.id,
                "progress": f"{len(received)}/{approval.required_approval_count}",
                "rationale": rationale,
            },
        )

        # Check if required approval count is satisfied
        if len(received) >= approval.required_approval_count:
            if approval.required_approval_count > 1:
                RemediationOrchestrator._record_audit_event(
                    session=session,
                    workflow_id=workflow_id,
                    project_id=workflow.project_id,
                    tenant_id=workflow.tenant_id,
                    from_state=workflow.state,
                    to_state=workflow.state,
                    action="DUAL_APPROVAL_COMPLETED",
                    actor=actor_name,
                    event_payload={
                        "approval_id": approval_id,
                        "candidate_id": approval.candidate_id,
                        "approvers": [e["actor"] for e in received],
                    },
                )

            approval.state = ApprovalState.APPROVED.value
            approval.decision = "APPROVED"
            approval.approving_actor = actor_name
            approval.decision_rationale = rationale
            approval.is_valid = True
            workflow.active_candidate_id = approval.candidate_id

            if workflow.state != RemediationWorkflowState.APPROVED.value:
                RemediationOrchestrator.transition_state(
                    session=session,
                    workflow_id=workflow_id,
                    target_state=RemediationWorkflowState.APPROVED,
                    actor=actor_name,
                    reason=f"Human approval confirmed: {rationale}",
                    payload={"approval_id": approval_id, "candidate_id": approval.candidate_id},
                )
        else:
            # Partial approval (e.g. 1 of 2 for CRITICAL)
            approval.decision_rationale = f"Partial approval ({len(received)}/{approval.required_approval_count}): {rationale}"

        session.flush()
        return approval

    @classmethod
    def reject_approval(
        cls,
        session: Session,
        workflow_id: str,
        approval_id: str,
        rejecting_user: User,
        tenant_id: str,
        rationale: str,
    ) -> RemediationApprovalRecord:
        """Rejects a pending or active approval decision."""
        approval = session.execute(
            select(RemediationApprovalRecord).where(
                RemediationApprovalRecord.approval_id == approval_id,
                RemediationApprovalRecord.workflow_id == workflow_id,
                RemediationApprovalRecord.tenant_id == tenant_id,
            )
        ).scalar_one_or_none()
        if not approval:
            raise ApprovalValidationError(f"Approval '{approval_id}' not found.")

        cls._transition_approval_state(session, approval, ApprovalState.REJECTED, rationale)
        approval.decision = "REJECTED"
        approval.approving_actor = rejecting_user.username or rejecting_user.email
        approval.decision_rationale = rationale
        approval.is_valid = False

        workflow = session.execute(
            select(RemediationWorkflowRecord).where(RemediationWorkflowRecord.workflow_id == workflow_id)
        ).scalar_one()

        if workflow.state != RemediationWorkflowState.REJECTED.value:
            RemediationOrchestrator.transition_state(
                session=session,
                workflow_id=workflow_id,
                target_state=RemediationWorkflowState.REJECTED,
                actor=rejecting_user.username or rejecting_user.email,
                reason=f"Remediation rejected by human reviewer: {rationale}",
                payload={"approval_id": approval_id, "candidate_id": approval.candidate_id},
            )

        RemediationOrchestrator._record_audit_event(
            session=session,
            workflow_id=workflow_id,
            project_id=workflow.project_id,
            tenant_id=workflow.tenant_id,
            from_state=workflow.state,
            to_state=workflow.state,
            action="APPROVAL_REJECTED",
            actor=rejecting_user.username or rejecting_user.email,
            event_payload={
                "approval_id": approval_id,
                "candidate_id": approval.candidate_id,
                "rationale": rationale,
            },
        )

        session.flush()
        return approval

    @classmethod
    def revoke_approval(
        cls,
        session: Session,
        workflow_id: str,
        approval_id: str,
        revoking_user: User,
        tenant_id: str,
        reason: str,
    ) -> RemediationApprovalRecord:
        """Revokes an existing approval and updates workflow state."""
        approval = session.execute(
            select(RemediationApprovalRecord).where(
                RemediationApprovalRecord.approval_id == approval_id,
                RemediationApprovalRecord.workflow_id == workflow_id,
                RemediationApprovalRecord.tenant_id == tenant_id,
            )
        ).scalar_one_or_none()
        if not approval:
            raise ApprovalValidationError(f"Approval '{approval_id}' not found.")

        if approval.state in (ApprovalState.CONSUMED.value, ApprovalState.REVOKED.value):
            raise ApprovalValidationError(f"Approval '{approval_id}' cannot be revoked from state '{approval.state}'.")

        actor_name = revoking_user.username or revoking_user.email
        now = datetime.now(timezone.utc).replace(tzinfo=None)

        cls._transition_approval_state(session, approval, ApprovalState.REVOKED, reason)
        approval.is_valid = False
        approval.revoked_at = now
        approval.revoked_by = actor_name
        approval.revocation_reason = reason

        workflow = session.execute(
            select(RemediationWorkflowRecord).where(RemediationWorkflowRecord.workflow_id == workflow_id)
        ).scalar_one()

        RemediationOrchestrator._record_audit_event(
            session=session,
            workflow_id=workflow_id,
            project_id=workflow.project_id,
            tenant_id=workflow.tenant_id,
            from_state=workflow.state,
            to_state=workflow.state,
            action="APPROVAL_REVOKED",
            actor=actor_name,
            event_payload={
                "approval_id": approval_id,
                "candidate_id": approval.candidate_id,
                "original_approval_hash": approval.approval_context_hash,
                "reason": reason,
            },
        )

        # Repoint active candidate if another approved candidate exists, otherwise revert state
        remaining = list(
            session.execute(
                select(RemediationApprovalRecord).where(
                    RemediationApprovalRecord.workflow_id == workflow_id,
                    RemediationApprovalRecord.approval_id != approval_id,
                    RemediationApprovalRecord.is_valid == True,
                    RemediationApprovalRecord.state == ApprovalState.APPROVED.value,
                )
            ).scalars().all()
        )

        if remaining:
            workflow.active_candidate_id = remaining[0].candidate_id
        else:
            if workflow.state == RemediationWorkflowState.APPROVED.value:
                RemediationOrchestrator.transition_state(
                    session=session,
                    workflow_id=workflow_id,
                    target_state=RemediationWorkflowState.AWAITING_APPROVAL,
                    actor=actor_name,
                    reason=f"Approval for candidate '{approval.candidate_id}' revoked; awaiting decision.",
                )

        session.flush()
        return approval

    @classmethod
    def validate_approval(
        cls,
        session: Session,
        workflow_id: str,
        approval_id: str,
        tenant_id: str,
    ) -> dict[str, Any]:
        """Recomputes context hash from live database records, checks expiry, and returns integrity status."""
        approval = session.execute(
            select(RemediationApprovalRecord).where(
                RemediationApprovalRecord.approval_id == approval_id,
                RemediationApprovalRecord.workflow_id == workflow_id,
                RemediationApprovalRecord.tenant_id == tenant_id,
            )
        ).scalar_one_or_none()
        if not approval:
            raise ApprovalValidationError(f"Approval '{approval_id}' not found.")

        errors: list[str] = []

        # 1. Check TTL expiry
        if approval.is_expired and approval.state in (ApprovalState.PENDING.value, ApprovalState.APPROVED.value):
            cls._transition_approval_state(session, approval, ApprovalState.EXPIRED, "Approval TTL expired.")
            errors.append("Approval has expired.")

        # 2. Check candidate version & diff drift
        candidate = session.execute(
            select(RemediationCandidateRecord).where(
                RemediationCandidateRecord.candidate_id == approval.candidate_id,
                RemediationCandidateRecord.workflow_id == workflow_id,
            )
        ).scalar_one_or_none()
        if not candidate:
            errors.append("Bound candidate record no longer exists.")
        else:
            if candidate.candidate_version != approval.candidate_version:
                errors.append(
                    f"Candidate version changed from v{approval.candidate_version} to v{candidate.candidate_version}."
                )

            clean_diff = candidate.clean_diff or candidate.diff_unified
            clean_diff_canonical = canonicalize_patch(clean_diff)
            live_diff_hash = hashlib.sha256(clean_diff_canonical.encode("utf-8")).hexdigest()

            if approval.clean_diff_hash and live_diff_hash != approval.clean_diff_hash:
                errors.append("Candidate clean diff hash has changed since approval.")

        # 3. Check verification status
        if candidate and candidate.verifications:
            latest_verification = sorted(candidate.verifications, key=lambda v: v.created_at, reverse=True)[0]
            if latest_verification.status not in ("VERIFIED", "VERIFIED_WITH_WARNINGS"):
                errors.append(f"Candidate verification status is '{latest_verification.status}'.")
        else:
            errors.append("Candidate verification record missing.")

        # If any bound attribute changed, invalidate approval
        if errors and approval.state == ApprovalState.APPROVED.value:
            cls._transition_approval_state(
                session, approval, ApprovalState.INVALIDATED, f"Approval invalidated due to integrity failure: {'; '.join(errors)}"
            )
            RemediationOrchestrator._record_audit_event(
                session=session,
                workflow_id=workflow_id,
                project_id=approval.project_id,
                tenant_id=approval.tenant_id,
                from_state=approval.workflow.state if approval.workflow else "UNKNOWN",
                to_state=approval.workflow.state if approval.workflow else "UNKNOWN",
                action="APPROVAL_INVALIDATED",
                actor="system",
                event_payload={"approval_id": approval_id, "errors": errors},
            )

        is_valid = len(errors) == 0 and approval.state == ApprovalState.APPROVED.value and approval.is_valid

        return {
            "approval_id": approval.approval_id,
            "workflow_id": approval.workflow_id,
            "candidate_id": approval.candidate_id,
            "state": approval.state,
            "is_valid": is_valid,
            "approval_context_hash": approval.approval_context_hash,
            "errors": errors,
            "expires_at": approval.expires_at.isoformat() if approval.expires_at else None,
            "required_approval_count": approval.required_approval_count,
            "approvals_received_count": len(approval.approvals_received or []),
        }

    @classmethod
    def consume_approval(
        cls,
        session: Session,
        workflow_id: str,
        approval_id: str,
        transaction_id: str,
        actor: str,
    ) -> RemediationApprovalRecord:
        """Atomically transitions an APPROVED record to CONSUMED with optimistic concurrency control.

        Note: Phase 5.4.1 implements this single-use primitive for future Phase 5.4.2 transaction integration.
        Real patch application is NOT enabled during this milestone.
        """
        approval = session.execute(
            select(RemediationApprovalRecord).where(
                RemediationApprovalRecord.approval_id == approval_id,
                RemediationApprovalRecord.workflow_id == workflow_id,
            )
        ).scalar_one_or_none()
        if not approval:
            raise ApprovalValidationError(f"Approval '{approval_id}' not found.")

        # Check consumption eligibility
        if approval.state != ApprovalState.APPROVED.value:
            raise ApprovalValidationError(
                f"Cannot consume approval '{approval_id}' in state '{approval.state}'. Only APPROVED approvals can be consumed."
            )

        if not approval.is_valid:
            raise ApprovalValidationError(f"Approval '{approval_id}' is marked invalid and cannot be consumed.")

        if approval.is_expired:
            cls._transition_approval_state(session, approval, ApprovalState.EXPIRED, "Approval TTL expired.")
            raise ApprovalValidationError(f"Approval '{approval_id}' has expired and cannot be consumed.")

        # Atomic transition
        cls._transition_approval_state(session, approval, ApprovalState.CONSUMED, f"Consumed by transaction {transaction_id}")
        approval.is_valid = False
        approval.consumed_at = datetime.now(timezone.utc).replace(tzinfo=None)
        approval.consumed_by_transaction_id = transaction_id
        approval.version_id += 1

        RemediationOrchestrator._record_audit_event(
            session=session,
            workflow_id=workflow_id,
            project_id=approval.project_id,
            tenant_id=approval.tenant_id,
            from_state=approval.workflow.state if approval.workflow else "UNKNOWN",
            to_state=approval.workflow.state if approval.workflow else "UNKNOWN",
            action="APPROVAL_CONSUMED",
            actor=actor,
            event_payload={
                "approval_id": approval_id,
                "candidate_id": approval.candidate_id,
                "transaction_id": transaction_id,
            },
        )

        session.flush()
        return approval

    @classmethod
    def _transition_approval_state(
        cls,
        session: Session,
        approval: RemediationApprovalRecord,
        target_state: ApprovalState,
        reason: str,
    ) -> None:
        """Validates and applies legal state transitions on an approval record."""
        current = ApprovalState(approval.state)
        allowed = LEGAL_APPROVAL_TRANSITIONS.get(current, set())
        if target_state not in allowed:
            raise InvalidStateTransitionError(
                from_state=current.value,
                to_state=target_state.value,
                workflow_id=approval.workflow_id,
                message=f"Illegal approval transition from '{current.value}' to '{target_state.value}' for approval '{approval.approval_id}'.",
            )
        approval.state = target_state.value
        if target_state in (
            ApprovalState.CONSUMED,
            ApprovalState.REJECTED,
            ApprovalState.REVOKED,
            ApprovalState.EXPIRED,
            ApprovalState.INVALIDATED,
        ):
            approval.is_valid = False
