"""Multi-File Remediation Transaction Engine for APEX 2.0.

Provides atomic multi-file patch transactions with:
1. Transaction manifests and persistent journal logging.
2. Pre-modification cryptographic backups with SHA-256 verification.
3. Multi-file staging with atomic per-file os.replace swaps.
4. Auto-rollback of partially swapped files if any step fails during application.
5. Hardened rollback with conflict detection (never overwrites third-party modifications).
6. Multi-file post-apply verification and state persistence across DB and disk.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.services.remediation.patch_generator import CodePatch
from app.services.remediation.patch_integrity import compute_content_sha256
from app.services.remediation.repository_lock import RepositoryLockContext, RepositoryLockManager
from app.services.remediation.semantic_verifier import SemanticVerifier
import hashlib
import re
from sqlalchemy import select
from app.services.remediation.repository_lock import LockAcquisitionError

logger = logging.getLogger(__name__)


class TransactionState(str, Enum):
    PREPARED = "PREPARED"
    STAGED = "STAGED"
    APPLYING = "APPLYING"
    PARTIALLY_APPLIED = "PARTIALLY_APPLIED"
    POST_VERIFYING = "POST_VERIFYING"
    COMMITTED = "COMMITTED"
    ROLLING_BACK = "ROLLING_BACK"
    ROLLED_BACK = "ROLLED_BACK"
    FAILED = "FAILED"
    MANUAL_RECONCILIATION_REQUIRED = "MANUAL_RECONCILIATION_REQUIRED"


VALID_TRANSACTION_TRANSITIONS: dict[TransactionState, set[TransactionState]] = {
    TransactionState.PREPARED: {
        TransactionState.STAGED,
        TransactionState.FAILED,
    },
    TransactionState.STAGED: {
        TransactionState.APPLYING,
        TransactionState.FAILED,
    },
    TransactionState.APPLYING: {
        TransactionState.PARTIALLY_APPLIED,
        TransactionState.POST_VERIFYING,
        TransactionState.COMMITTED,
        TransactionState.ROLLING_BACK,
        TransactionState.FAILED,
        TransactionState.MANUAL_RECONCILIATION_REQUIRED,
    },
    TransactionState.PARTIALLY_APPLIED: {
        TransactionState.ROLLING_BACK,
        TransactionState.FAILED,
        TransactionState.MANUAL_RECONCILIATION_REQUIRED,
    },
    TransactionState.POST_VERIFYING: {
        TransactionState.COMMITTED,
        TransactionState.ROLLING_BACK,
        TransactionState.FAILED,
        TransactionState.MANUAL_RECONCILIATION_REQUIRED,
    },
    TransactionState.COMMITTED: {
        TransactionState.ROLLING_BACK,
    },
    TransactionState.ROLLING_BACK: {
        TransactionState.ROLLED_BACK,
        TransactionState.FAILED,
        TransactionState.MANUAL_RECONCILIATION_REQUIRED,
    },
    TransactionState.ROLLED_BACK: set(),  # Terminal
    TransactionState.FAILED: set(),       # Terminal
    TransactionState.MANUAL_RECONCILIATION_REQUIRED: {
        TransactionState.ROLLING_BACK,
        TransactionState.ROLLED_BACK,
        TransactionState.FAILED,
    },
}


def validate_transaction_transition(current: str | TransactionState, target: str | TransactionState) -> None:
    """Validates that a proposed transaction state transition is legally permissible."""
    curr_state = TransactionState(current) if isinstance(current, str) else current
    target_state = TransactionState(target) if isinstance(target, str) else target
    if curr_state == target_state:
        return
    allowed = VALID_TRANSACTION_TRANSITIONS.get(curr_state, set())
    if target_state not in allowed:
        raise ValueError(
            f"Invalid transaction state transition from '{curr_state.value}' to '{target_state.value}'"
        )


class RollbackConflictError(Exception):
    """Raised when attempting to roll back a transaction whose files were modified after application."""

    def __init__(self, message: str, conflicts: list[dict[str, Any]]):
        super().__init__(message)
        self.message = message
        self.conflicts = conflicts

    def to_dict(self) -> dict[str, Any]:
        return {
            "error": "ROLLBACK_CONFLICT",
            "message": self.message,
            "conflicts": self.conflicts,
        }


@dataclass
class FilePatchPlan:
    rel_path: str
    target_abs_path: str
    pre_content: str
    pre_hash: str
    post_content: str
    post_hash: str
    staged_path: str = ""
    backup_path: str = ""
    status: str = "PENDING"  # PENDING, STAGED, SWAPPED, RESTORED, CONFLICT

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class MultiFileTransactionEngine:
    """Orchestrates atomic multi-file code modifications with rollback & journal safety."""

    @classmethod
    def _verify_mutation_guard(
        cls,
        session: Session | None,
        project_id: int,
        repo_root: Path,
        transaction_id: str,
        expected_worker_id: str | None = None,
        expected_fencing_token: int | None = None,
    ) -> None:
        """Validates lock ownership, lease expiration, transaction ownership, and fencing token before EVERY mutation."""
        from app.services.remediation.orchestrator import LeaseFencingError

        # 1. Lock check
        lock_info = RepositoryLockManager.inspect_lock(project_id=project_id, repo_path=repo_root, db=session)
        if not lock_info.get("is_locked"):
            raise LeaseFencingError(
                transaction_id,
                f"Mutation aborted: repository {project_id} is not locked under an active lease lock."
            )
        if lock_info.get("is_stale"):
            raise LeaseFencingError(
                transaction_id,
                f"Mutation aborted: repository {project_id} lease lock has expired or process is dead."
            )
        holder_txn = lock_info.get("transaction_id")
        if holder_txn and holder_txn != transaction_id:
            raise LeaseFencingError(
                transaction_id,
                f"Mutation aborted: repository lock held by transaction '{holder_txn}', expected '{transaction_id}'."
            )

        # 2. If DB session and expected tokens provided, check workflow record
        if session is not None and (expected_worker_id is not None or expected_fencing_token is not None):
            from app.models.entities import RemediationTransaction, RemediationWorkflowRecord
            db_txn = session.query(RemediationTransaction).filter_by(transaction_id=transaction_id).first()
            wf_id = db_txn.workflow_id if db_txn else None
            if wf_id:
                workflow = session.query(RemediationWorkflowRecord).filter_by(workflow_id=wf_id).first()
                if workflow:
                    if expected_fencing_token is not None and workflow.fencing_token != expected_fencing_token:
                        raise LeaseFencingError(
                            wf_id,
                            f"Mutation aborted: authoritative fencing token mismatch (workflow has {workflow.fencing_token}, caller has {expected_fencing_token})."
                        )
                    if expected_worker_id is not None and workflow.worker_instance_id and workflow.worker_instance_id != expected_worker_id:
                        raise LeaseFencingError(
                            wf_id,
                            f"Mutation aborted: worker instance ID mismatch (workflow has '{workflow.worker_instance_id}', caller has '{expected_worker_id}')."
                        )

    @classmethod
    def _crash_safe_restore_file(
        cls,
        repo_root: Path,
        transaction_id: str,
        file_info: dict[str, Any],
        session: Session | None = None,
        project_id: int = 1,
        worker_instance_id: str | None = None,
        fencing_token: int | None = None,
        allow_conflict_override: bool = False,
    ) -> None:
        """Executes the strict 12-step per-file restoration sequence ensuring atomic rollback without partial write corruption."""
        rel_path = file_info["rel_path"]
        target_p = Path(file_info["target_abs_path"])
        backup_p = Path(file_info["backup_path"])

        # Step 1: Pre-restoration verification of backup file integrity
        if not backup_p.is_file():
            raise FileNotFoundError(f"Missing backup file for '{rel_path}' at '{backup_p}'")
        backup_content = backup_p.read_text(encoding="utf-8", errors="ignore")
        backup_hash = compute_content_sha256(backup_content)
        if backup_hash != file_info["pre_hash"]:
            raise ValueError(
                f"Corrupted backup file for '{rel_path}': expected {file_info['pre_hash'][:8]}, found {backup_hash[:8]}"
            )

        # Step 8 check early (Verify target file state - never restore over unknown state unless override granted)
        if target_p.exists() and not allow_conflict_override:
            curr_content = target_p.read_text(encoding="utf-8", errors="ignore")
            curr_hash = compute_content_sha256(curr_content)
            if curr_hash != file_info["post_hash"] and curr_hash != file_info["pre_hash"]:
                raise RollbackConflictError(
                    f"External modification detected on '{rel_path}' during restoration",
                    conflicts=[{
                        "file": rel_path,
                        "current_hash": curr_hash,
                        "expected_pre_hash": file_info["pre_hash"],
                        "expected_post_hash": file_info["post_hash"],
                    }],
                )

        # Step 2: Unique temporary file in the target file's parent directory
        parent_dir = target_p.parent
        parent_dir.mkdir(parents=True, exist_ok=True)
        temp_restore_p = parent_dir / f"{target_p.name}.restore.tmp.{uuid.uuid4().hex}"

        try:
            # Step 3: Stream/write backup content into temp file
            # Step 4: Flush user space buffers
            # Step 5: Force kernel disk sync (os.fsync)
            with open(backup_p, "rb") as src_f, open(temp_restore_p, "wb") as dst_f:
                shutil.copyfileobj(src_f, dst_f)
                dst_f.flush()
                os.fsync(dst_f.fileno())

            # Step 6: Preserve file metadata
            try:
                shutil.copystat(backup_p, temp_restore_p)
            except Exception:
                pass

            # Step 7: Verify temp file SHA-256 matches pre_hash exactly
            temp_content = temp_restore_p.read_text(encoding="utf-8", errors="ignore")
            temp_hash = compute_content_sha256(temp_content)
            if temp_hash != file_info["pre_hash"]:
                raise ValueError(
                    f"Temp restoration file hash mismatch for '{rel_path}': expected {file_info['pre_hash'][:8]}, got {temp_hash[:8]}"
                )

            # Step 8: Validate mutation guard (lock + fencing token) right before os.replace
            cls._verify_mutation_guard(
                session=session,
                project_id=project_id,
                repo_root=repo_root,
                transaction_id=transaction_id,
                expected_worker_id=worker_instance_id,
                expected_fencing_token=fencing_token,
            )

            # Step 9: Atomically replace target file using os.replace
            os.replace(temp_restore_p, target_p)

            # Step 10: Parent directory fsync where supported
            try:
                parent_fd = os.open(str(parent_dir), os.O_RDONLY)
                try:
                    os.fsync(parent_fd)
                finally:
                    os.close(parent_fd)
            except Exception:
                pass

            # Step 11: Re-read target from disk and verify SHA-256 == pre_hash
            recheck_content = target_p.read_text(encoding="utf-8", errors="ignore")
            recheck_hash = compute_content_sha256(recheck_content)
            if recheck_hash != file_info["pre_hash"]:
                raise RuntimeError(
                    f"Post-restoration verification failed for '{rel_path}': expected {file_info['pre_hash'][:8]}, found {recheck_hash[:8]}"
                )

            # Step 12: Record durable journal event FILE_RESTORED
            file_info["status"] = "RESTORED"
            cls._append_journal(
                repo_root,
                transaction_id,
                "FILE_RESTORED",
                {"file": rel_path, "pre_hash": file_info["pre_hash"]},
            )

        finally:
            if temp_restore_p.exists():
                try:
                    temp_restore_p.unlink()
                except Exception:
                    pass

    @classmethod
    def _txn_dir(cls, repo_root: Path, transaction_id: str) -> Path:
        p = repo_root.resolve() / ".apex_backup" / "transactions" / transaction_id
        p.mkdir(parents=True, exist_ok=True)
        return p

    @classmethod
    def _manifest_file(cls, repo_root: Path, transaction_id: str) -> Path:
        return cls._txn_dir(repo_root, transaction_id) / "manifest.json"

    @classmethod
    def _journal_file(cls, repo_root: Path, transaction_id: str) -> Path:
        return cls._txn_dir(repo_root, transaction_id) / "journal.json"

    @classmethod
    def _append_journal(cls, repo_root: Path, transaction_id: str, event_type: str, payload: dict[str, Any]) -> None:
        jf = cls._journal_file(repo_root, transaction_id)
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event": event_type,
            "data": payload,
        }
        journal_entries = []
        if jf.exists():
            try:
                journal_entries = json.loads(jf.read_text(encoding="utf-8"))
            except Exception:
                journal_entries = []
        journal_entries.append(entry)
        tmp = jf.with_suffix(".tmp")
        tmp.write_text(json.dumps(journal_entries, indent=2), encoding="utf-8")
        tmp.replace(jf)

    @classmethod
    def get_journal(cls, repo_root: Path, transaction_id: str) -> list[dict[str, Any]]:
        jf = cls._journal_file(repo_root, transaction_id)
        if jf.exists():
            try:
                return json.loads(jf.read_text(encoding="utf-8"))
            except Exception:
                return []
        return []

    @classmethod
    def save_manifest(cls, repo_root: Path, manifest: dict[str, Any]) -> None:
        mf = cls._manifest_file(repo_root, manifest["transaction_id"])
        tmp = mf.with_suffix(".tmp")
        tmp.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        tmp.replace(mf)

    @classmethod
    def load_manifest(cls, repo_root: Path, transaction_id: str) -> dict[str, Any] | None:
        mf = cls._manifest_file(repo_root, transaction_id)
        if mf.exists():
            try:
                return json.loads(mf.read_text(encoding="utf-8"))
            except Exception as e:
                logger.error("Error reading manifest %s: %s", transaction_id, e)
                return None
        return None

    @classmethod
    def prepare_transaction(
        cls,
        project_id: int,
        repo_root: Path | str,
        file_patches: list[dict[str, Any]],  # list of {"rel_path": str, "patched_content": str, finding_id: ...}
        user_id: int | None = None,
        db: Session | None = None,
    ) -> dict[str, Any]:
        """Validates all candidate files, pre-calculates hashes, creates pre-modification backups, and stages candidate files.
        
        Returns the transaction manifest dictionary.
        """
        from app.models.entities import (
            RemediationApprovalRecord,
            RemediationCandidateRecord,
            RemediationTransaction,
            RemediationWorkflowRecord,
        )
        from app.services.remediation.approval_governance import ApprovalGovernanceService, ApprovalState
        from app.services.remediation.orchestrator import (
            ApprovalValidationError,
            LeaseFencingError,
            RemediationOrchestrator,
            canonicalize_patch,
        )

        repo_root_path = Path(repo_root).resolve()
        transaction_id = str(uuid.uuid4())
        txn_dir = cls._txn_dir(repo_root_path, transaction_id)
        staged_dir = txn_dir / "staged"
        backup_dir = txn_dir / "backups"
        staged_dir.mkdir(parents=True, exist_ok=True)
        backup_dir.mkdir(parents=True, exist_ok=True)

        cls._append_journal(repo_root_path, transaction_id, "TXN_PREPARE_START", {"files_count": len(file_patches)})

        planned_files: list[dict[str, Any]] = []
        finding_ids: list[str] = []

        for item in file_patches:
            rel_path = item["rel_path"]
            patched_content = item["patched_content"]
            finding_id = item.get("finding_id", "unspecified")
            finding_ids.append(str(finding_id))

            target_abs = (repo_root_path / rel_path).resolve()
            # Directory traversal prevention
            if not str(target_abs).startswith(str(repo_root_path)):
                raise ValueError(f"Path traversal detected for file '{rel_path}'")

            if not target_abs.is_file():
                raise FileNotFoundError(f"Target file '{rel_path}' does not exist in repository.")

            # Read current content and calculate hash
            current_content = target_abs.read_text(encoding="utf-8", errors="ignore")
            pre_hash = compute_content_sha256(current_content)
            post_hash = compute_content_sha256(patched_content)

            # Check semantic validity of patched content if python file
            if rel_path.endswith(".py"):
                sem_res = SemanticVerifier.verify_semantics(
                    original_code=current_content,
                    patched_code=patched_content,
                )
                if not sem_res.valid:
                    raise ValueError(f"Semantic verification failed for '{rel_path}': {sem_res.summary}")

            # Backup original file to backup dir
            safe_rel = rel_path.replace("/", "_").replace("\\", "_")
            backup_file = backup_dir / f"{safe_rel}.bak"
            backup_file.write_text(current_content, encoding="utf-8")

            # Stage patched content to staging dir with fsync
            staged_file = staged_dir / f"{safe_rel}.staged"
            with open(staged_file, "w", encoding="utf-8") as f:
                f.write(patched_content)
                f.flush()
                os.fsync(f.fileno())

            planned_files.append({
                "rel_path": rel_path,
                "target_abs_path": str(target_abs),
                "pre_hash": pre_hash,
                "post_hash": post_hash,
                "staged_path": str(staged_file),
                "backup_path": str(backup_file),
                "status": "STAGED",
                "finding_id": str(finding_id),
            })

        manifest = {
            "transaction_id": transaction_id,
            "project_id": project_id,
            "user_id": user_id,
            "state": TransactionState.STAGED.value,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "files_count": len(planned_files),
            "files": planned_files,
            "finding_ids": finding_ids,
            "error_message": None,
            "post_verification": None,
        }

        cls.save_manifest(repo_root_path, manifest)
        cls._append_journal(repo_root_path, transaction_id, "TXN_STAGED", {"files_count": len(planned_files)})

        # Save to DB if available
        if db is not None:
            try:
                from app.models.entities import RemediationTransaction
                db_txn = RemediationTransaction(
                    transaction_id=transaction_id,
                    project_id=project_id,
                    user_id=user_id,
                    state=TransactionState.STAGED.value,
                    files_count=len(planned_files),
                    manifest=manifest,
                    journal=cls.get_journal(repo_root_path, transaction_id),
                )
                db.add(db_txn)
                db.commit()
            except Exception as e:
                db.rollback()
                logger.error("Failed to persist RemediationTransaction in DB: %s", e)

        return manifest


    @classmethod
    def _compute_repo_tree_hash(cls, repo_root: Path) -> str:
        """Computes a deterministic SHA-256 tree hash over source files in repository."""
        hasher = hashlib.sha256()
        file_paths = []
        exclude_dirs = {
            ".git",
            ".venv",
            "venv",
            "node_modules",
            "__pycache__",
            ".pytest_cache",
            ".apex_backup",
            "dist",
            "build",
        }
        for dirpath, dirnames, filenames in os.walk(repo_root):
            dirnames[:] = [d for d in dirnames if d not in exclude_dirs]
            for f in sorted(filenames):
                p = Path(dirpath) / f
                if p.is_file():
                    file_paths.append(p)
        file_paths.sort()
        for p in file_paths:
            rel = p.relative_to(repo_root).as_posix()
            hasher.update(rel.encode("utf-8"))
            try:
                hasher.update(p.read_bytes())
            except Exception:
                pass
        return hasher.hexdigest()

    @classmethod
    def _apply_patch_hunk(cls, original_content: str, rel_path: str, diff_text: str) -> str | None:
        """Applies unified diff hunks for a specific file to original content."""
        if not diff_text:
            return None
        lines = diff_text.splitlines()
        file_diff_lines: list[str] = []
        in_file = False
        target_marker = f"/{rel_path}"
        for line in lines:
            if line.startswith("--- ") or line.startswith("+++ "):
                if target_marker in line or rel_path in line or line.endswith(rel_path):
                    in_file = True
                elif in_file and (line.startswith("--- ") or line.startswith("diff ")):
                    break
            if in_file:
                file_diff_lines.append(line)

        if not file_diff_lines:
            return None

        orig_lines = original_content.splitlines()
        hunks: list[tuple[int, list[str], list[str]]] = []
        curr_old: list[str] = []
        curr_new: list[str] = []
        in_hunk = False
        curr_start = 1

        for line in file_diff_lines:
            if line.startswith("@@"):
                if in_hunk:
                    hunks.append((curr_start, curr_old, curr_new))
                    curr_old = []
                    curr_new = []
                in_hunk = True
                m = re.search(r"@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
                if m:
                    curr_start = int(m.group(1))
                continue
            if not in_hunk:
                continue
            if line.startswith("+"):
                curr_new.append(line[1:])
            elif line.startswith("-"):
                curr_old.append(line[1:])
            elif line.startswith(" "):
                curr_old.append(line[1:])
                curr_new.append(line[1:])

        if in_hunk:
            hunks.append((curr_start, curr_old, curr_new))

        if not hunks:
            return None

        hunks.sort(key=lambda h: h[0], reverse=True)
        res = list(orig_lines)
        for start, old_block, new_block in hunks:
            s_idx = max(0, start - 1)
            match_idx = -1
            if res[s_idx : s_idx + len(old_block)] == old_block:
                match_idx = s_idx
            else:
                for offset in range(-5, 6):
                    cand_idx = s_idx + offset
                    if 0 <= cand_idx <= len(res) - len(old_block):
                        if res[cand_idx : cand_idx + len(old_block)] == old_block:
                            match_idx = cand_idx
                            break
            if match_idx != -1:
                res[match_idx : match_idx + len(old_block)] = new_block

        ending = "\n" if original_content.endswith("\n") else ""
        return "\n".join(res) + ending

    @classmethod
    def initialize_transaction_from_approval(
        cls,
        session: Session,
        workflow_id: str,
        approval_id: str,
        repo_root: Path | str,
        actor: str,
        worker_instance_id: str | None = None,
        fencing_token: int | None = None,
    ) -> dict[str, Any]:
        """Atomically prepares, validates, and stages an approval-bound remediation transaction.

        In Phase 5.4.2, files are backed up and staged into `.apex_backup/transactions/{tx_id}/staged/`,
        and the approval is atomically consumed into the durable database transaction. Real repository
        swapping is strictly deferred to future authorized execution phases.
        """
        from app.models.entities import (
            RemediationApprovalRecord,
            RemediationCandidateRecord,
            RemediationTransaction,
            RemediationWorkflowRecord,
        )
        from app.services.remediation.approval_governance import ApprovalGovernanceService, ApprovalState
        from app.services.remediation.orchestrator import (
            ApprovalValidationError,
            LeaseFencingError,
            RemediationOrchestrator,
            canonicalize_patch,
        )

        repo_root_path = Path(repo_root).resolve()
        if not repo_root_path.is_dir():
            raise FileNotFoundError(f"Repository directory does not exist: {repo_root_path}")

        workflow = session.execute(
            select(RemediationWorkflowRecord).where(RemediationWorkflowRecord.workflow_id == workflow_id)
        ).scalar_one_or_none()
        if not workflow:
            raise ValueError(f"Remediation workflow '{workflow_id}' not found.")

        # Step B: Worker fencing validation
        RemediationOrchestrator._verify_worker_guard(workflow, worker_instance_id, fencing_token)

        # Generate unique transaction identity
        transaction_id = str(uuid.uuid4())

        # Step A: Acquire repository lease lock
        RepositoryLockManager.acquire_lock(
            project_id=workflow.project_id,
            repo_path=repo_root_path,
            transaction_id=transaction_id,
            acquired_by=actor,
            db=session,
            lease_seconds=60,
        )

        lock_acquired = True
        try:
            # Step C: Pre-write approval revalidation
            approval = session.execute(
                select(RemediationApprovalRecord).where(
                    RemediationApprovalRecord.approval_id == approval_id,
                    RemediationApprovalRecord.workflow_id == workflow_id,
                )
            ).scalar_one_or_none()
            if not approval:
                raise ApprovalValidationError(f"Approval '{approval_id}' not found.")

            if approval.state != ApprovalState.APPROVED.value:
                raise ApprovalValidationError(
                    f"Approval '{approval_id}' is in state '{approval.state}'. Only APPROVED approvals can initialize transactions."
                )

            if approval.is_expired:
                ApprovalGovernanceService._transition_approval_state(
                    session, approval, ApprovalState.EXPIRED, "Approval TTL expired prior to transaction initialization."
                )
                session.commit()
                raise ApprovalValidationError(f"Approval '{approval_id}' has expired.")

            if not approval.is_valid:
                raise ApprovalValidationError(f"Approval '{approval_id}' is marked invalid.")

            candidate = session.execute(
                select(RemediationCandidateRecord).where(
                    RemediationCandidateRecord.candidate_id == approval.candidate_id,
                    RemediationCandidateRecord.workflow_id == workflow_id,
                )
            ).scalar_one_or_none()
            if not candidate:
                raise ApprovalValidationError(f"Bound candidate '{approval.candidate_id}' not found.")

            if candidate.candidate_version != approval.candidate_version:
                raise ApprovalValidationError(
                    f"Candidate version drift: approval binds v{approval.candidate_version}, candidate is v{candidate.candidate_version}."
                )

            clean_diff = candidate.clean_diff or candidate.diff_unified
            canonical_diff = canonicalize_patch(clean_diff)
            live_diff_hash = hashlib.sha256(canonical_diff.encode("utf-8")).hexdigest()
            if approval.clean_diff_hash and live_diff_hash != approval.clean_diff_hash:
                raise ApprovalValidationError(
                    f"Candidate clean diff hash drifted: approved {approval.clean_diff_hash[:8]}, current {live_diff_hash[:8]}."
                )

            if not candidate.verifications:
                raise ApprovalValidationError("Candidate has no verification records.")
            
            # Exact approved verification binding (or fallback to latest if verification_id not explicitly set on legacy approval)
            if approval.verification_id:
                matching_v = [v for v in candidate.verifications if v.verification_id == approval.verification_id]
                if not matching_v:
                    raise ApprovalValidationError(
                        f"Candidate missing the exact approved verification record '{approval.verification_id}'."
                    )
                target_v = matching_v[0]
            else:
                target_v = sorted(candidate.verifications, key=lambda v: v.created_at, reverse=True)[0]

            if target_v.status not in ("VERIFIED", "VERIFIED_WITH_WARNINGS"):
                raise ApprovalValidationError(
                    f"Approved candidate verification status is '{target_v.status}'. Must be VERIFIED or VERIFIED_WITH_WARNINGS."
                )
            if approval.verification_policy_version and target_v.policy_version != approval.verification_policy_version:
                raise ApprovalValidationError(
                    f"Verification policy version drift: approval binds '{approval.verification_policy_version}', verification record has '{target_v.policy_version}'."
                )

            # Base tree hash verification
            current_tree_hash = cls._compute_repo_tree_hash(repo_root_path)
            if approval.base_source_tree_hash and approval.base_source_tree_hash not in ("UNKNOWN_TREE_HASH", "none", "None"):
                if current_tree_hash != approval.base_source_tree_hash:
                    raise ApprovalValidationError(
                        f"Repository source tree hash has drifted: approved {approval.base_source_tree_hash[:8]}, current {current_tree_hash[:8]}."
                    )

            affected_files = list(approval.affected_files or [])
            if not affected_files and candidate.files_manifest:
                affected_files = list(candidate.files_manifest.keys())

            if not affected_files:
                raise ApprovalValidationError("No affected files specified in approval or candidate manifest.")

            if len(affected_files) != len(set(affected_files)):
                raise ValueError("Duplicate paths detected in affected files list.")

            # Step E & F: Filesystem initialization and journal
            txn_dir = cls._txn_dir(repo_root_path, transaction_id)
            staged_dir = txn_dir / "staged"
            backup_dir = txn_dir / "backups"
            staged_dir.mkdir(parents=True, exist_ok=True)
            backup_dir.mkdir(parents=True, exist_ok=True)

            cls._append_journal(repo_root_path, transaction_id, "TXN_INIT_REQUESTED", {
                "workflow_id": workflow_id,
                "approval_id": approval_id,
                "actor": actor,
                "files_count": len(affected_files),
            })
            cls._append_journal(repo_root_path, transaction_id, "APPROVAL_BOUND", {
                "approval_id": approval_id,
                "approval_context_hash": approval.approval_context_hash,
                "clean_diff_hash": approval.clean_diff_hash,
                "candidate_version": candidate.candidate_version,
            })

            # Step D: Atomically consume approval
            ApprovalGovernanceService.consume_approval(
                session=session,
                workflow_id=workflow_id,
                approval_id=approval_id,
                transaction_id=transaction_id,
                actor=actor,
            )
            cls._append_journal(repo_root_path, transaction_id, "APPROVAL_CONSUMED", {
                "approval_id": approval_id,
                "transaction_id": transaction_id,
            })

            # Step F: Stage all candidate files
            planned_files: list[dict[str, Any]] = []
            for rel_path in affected_files:
                target_abs = (repo_root_path / rel_path).resolve()
                if not str(target_abs).startswith(str(repo_root_path)):
                    raise ValueError(f"Path traversal detected for file '{rel_path}'")
                if target_abs.is_symlink():
                    raise ValueError(f"Symlinks are rejected for target '{rel_path}'")
                if not target_abs.is_file():
                    raise FileNotFoundError(f"Target file '{rel_path}' does not exist on disk.")

                current_content = target_abs.read_text(encoding="utf-8", errors="ignore")
                pre_hash = compute_content_sha256(current_content)

                f_meta = (candidate.files_manifest or {}).get(rel_path, {})
                patched_content = f_meta.get("patched_content")
                if patched_content is None:
                    patched_content = cls._apply_patch_hunk(current_content, rel_path, clean_diff)
                    if patched_content is None:
                        raise ValueError(f"Could not synthesize patched content for '{rel_path}'.")

                post_hash = compute_content_sha256(patched_content)

                if rel_path.endswith(".py"):
                    sem_res = SemanticVerifier.verify_semantics(
                        original_code=current_content,
                        patched_code=patched_content,
                    )
                    if not sem_res.valid:
                        raise ValueError(f"Semantic verification failed for '{rel_path}': {sem_res.summary}")

                safe_rel = rel_path.replace("/", "_").replace("\\", "_")
                backup_file = backup_dir / f"{safe_rel}.bak"
                backup_file.write_text(current_content, encoding="utf-8")

                staged_file = staged_dir / f"{safe_rel}.staged"
                with open(staged_file, "w", encoding="utf-8") as f:
                    f.write(patched_content)
                    f.flush()
                    os.fsync(f.fileno())

                planned_files.append({
                    "rel_path": rel_path,
                    "target_abs_path": str(target_abs),
                    "pre_hash": pre_hash,
                    "post_hash": post_hash,
                    "staged_path": str(staged_file),
                    "backup_path": str(backup_file),
                    "status": "STAGED",
                    "finding_id": str(f_meta.get("finding_id", "unspecified")),
                })
                cls._append_journal(repo_root_path, transaction_id, "FILE_STAGED", {
                    "rel_path": rel_path,
                    "pre_hash": pre_hash,
                    "post_hash": post_hash,
                })

            manifest = {
                "transaction_id": transaction_id,
                "workflow_id": workflow_id,
                "approval_id": approval_id,
                "candidate_id": candidate.candidate_id,
                "candidate_version": candidate.candidate_version,
                "clean_diff_hash": approval.clean_diff_hash,
                "approval_context_hash": approval.approval_context_hash,
                "base_source_tree_hash": current_tree_hash,
                "fencing_token": fencing_token or workflow.fencing_token,
                "worker_instance_id": worker_instance_id or workflow.worker_instance_id,
                "project_id": workflow.project_id,
                "user_id": None,
                "state": TransactionState.STAGED.value,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "files_count": len(planned_files),
                "files": planned_files,
                "error_message": None,
                "post_verification": None,
            }
            cls.save_manifest(repo_root_path, manifest)
            cls._append_journal(repo_root_path, transaction_id, "TXN_STAGING_COMPLETED", {
                "files_count": len(planned_files),
            })

            # Step G: Database commit and orchestrator audit
            db_txn = RemediationTransaction(
                transaction_id=transaction_id,
                project_id=workflow.project_id,
                workflow_id=workflow_id,
                approval_id=approval_id,
                approval_context_hash=approval.approval_context_hash,
                candidate_id=candidate.candidate_id,
                candidate_version=candidate.candidate_version,
                clean_diff_hash=approval.clean_diff_hash,
                base_source_tree_hash=current_tree_hash,
                base_commit_sha=candidate.base_commit_sha,
                fencing_token=fencing_token or workflow.fencing_token,
                worker_instance_id=worker_instance_id or workflow.worker_instance_id,
                state=TransactionState.STAGED.value,
                files_count=len(planned_files),
                manifest=manifest,
                journal=cls.get_journal(repo_root_path, transaction_id),
            )
            session.add(db_txn)
            workflow.active_transaction_id = transaction_id

            RemediationOrchestrator._record_audit_event(
                session=session,
                workflow_id=workflow_id,
                project_id=workflow.project_id,
                tenant_id=workflow.tenant_id,
                from_state=workflow.state,
                to_state=workflow.state,
                action="TRANSACTION_INITIALIZED",
                actor=actor,
                event_payload={
                    "transaction_id": transaction_id,
                    "approval_id": approval_id,
                    "candidate_id": candidate.candidate_id,
                    "files_count": len(planned_files),
                },
            )
            session.commit()
            return manifest

        except Exception:
            session.rollback()
            txn_p = cls._txn_dir(repo_root_path, transaction_id)
            if txn_p.is_dir():
                shutil.rmtree(txn_p, ignore_errors=True)
            raise
        finally:
            if lock_acquired:
                RepositoryLockManager.release_lock(
                    project_id=workflow.project_id,
                    repo_path=repo_root_path,
                    transaction_id=transaction_id,
                    db=session,
                    force=True,
                )

    @classmethod
    def apply_transaction(
        cls,
        project_id: int,
        repo_root: Path | str,
        transaction_id: str,
        acquired_by: str = "apex_remediation",
        db: Session | None = None,
        run_post_verification: bool = True,
    ) -> dict[str, Any]:
        """Atomically applies all staged files in the transaction under a repository lease lock.
        
        If an error occurs while replacing any file, all already swapped files are
        immediately rolled back using pre-modification backups.
        """
        from app.models.entities import (
            RemediationApprovalRecord,
            RemediationCandidateRecord,
            RemediationTransaction,
            RemediationWorkflowRecord,
        )
        from app.services.remediation.approval_governance import ApprovalGovernanceService, ApprovalState
        from app.services.remediation.orchestrator import (
            ApprovalValidationError,
            LeaseFencingError,
            RemediationOrchestrator,
            canonicalize_patch,
        )

        repo_root_path = Path(repo_root).resolve()
        manifest = cls.load_manifest(repo_root_path, transaction_id)
        if not manifest:
            raise ValueError(f"Transaction manifest '{transaction_id}' not found.")

        if manifest["state"] not in (TransactionState.STAGED.value, TransactionState.PREPARED.value):
            raise ValueError(f"Transaction '{transaction_id}' is in state {manifest['state']}, cannot apply.")

        # Acquire repository lock
        with RepositoryLockContext(
            project_id=project_id,
            repo_path=repo_root_path,
            transaction_id=transaction_id,
            acquired_by=acquired_by,
            db=db,
        ):
            manifest["state"] = TransactionState.APPLYING.value
            manifest["updated_at"] = datetime.now(timezone.utc).isoformat()
            cls.save_manifest(repo_root_path, manifest)
            cls._append_journal(repo_root_path, transaction_id, "TXN_APPLYING_START", {})

            swapped_files: list[dict[str, Any]] = []

            try:
                for file_info in manifest["files"]:
                    target_path = Path(file_info["target_abs_path"])
                    staged_path = Path(file_info["staged_path"])

                    # Re-verify stale patch check before replacement
                    current_content = target_path.read_text(encoding="utf-8", errors="ignore")
                    current_hash = compute_content_sha256(current_content)
                    if current_hash != file_info["pre_hash"]:
                        raise RuntimeError(
                            f"Stale file detected: '{file_info['rel_path']}' modified on disk "
                            f"(expected {file_info['pre_hash'][:8]}, found {current_hash[:8]})."
                        )

                    cls._append_journal(
                        repo_root_path,
                        transaction_id,
                        "FILE_SWAP_BEGIN",
                        {"file": file_info["rel_path"], "post_hash": file_info["post_hash"]},
                    )

                    # Atomic file swap
                    os.replace(staged_path, target_path)

                    file_info["status"] = "SWAPPED"
                    swapped_files.append(file_info)

                    cls._append_journal(
                        repo_root_path,
                        transaction_id,
                        "FILE_SWAP_SUCCESS",
                        {"file": file_info["rel_path"], "post_hash": file_info["post_hash"]},
                    )

                # All files swapped successfully: COMMIT
                manifest["state"] = TransactionState.COMMITTED.value
                manifest["updated_at"] = datetime.now(timezone.utc).isoformat()

                if run_post_verification:
                    # Multi-file verification
                    pv_result = cls._run_multi_file_verification(repo_root_path, manifest["files"])
                    manifest["post_verification"] = pv_result

                cls.save_manifest(repo_root_path, manifest)
                cls._append_journal(repo_root_path, transaction_id, "TXN_COMMITTED", {
                    "swapped_files_count": len(swapped_files),
                    "post_verification": manifest.get("post_verification"),
                })

                cls._sync_db_transaction(db, transaction_id, manifest, repo_root_path)
                return manifest

            except Exception as e:
                logger.error("Transaction %s failed during application: %s. Initiating auto-rollback.", transaction_id, e)
                manifest["state"] = TransactionState.PARTIALLY_APPLIED.value
                manifest["error_message"] = str(e)
                manifest["updated_at"] = datetime.now(timezone.utc).isoformat()
                cls.save_manifest(repo_root_path, manifest)
                cls._append_journal(repo_root_path, transaction_id, "SWAP_FAILED_INTERMEDIATE", {
                    "error": str(e),
                    "swapped_files_count": len(swapped_files),
                })
                cls._sync_db_transaction(db, transaction_id, manifest, repo_root_path)

                manifest["state"] = TransactionState.ROLLING_BACK.value
                cls.save_manifest(repo_root_path, manifest)
                cls._append_journal(repo_root_path, transaction_id, "TXN_AUTO_ROLLBACK_START", {"error": str(e)})

                # Auto-rollback swapped files using 12-step crash-safe protocol
                rollback_errors = []
                for swapped in reversed(swapped_files):
                    try:
                        cls._crash_safe_restore_file(
                            repo_root=repo_root_path,
                            transaction_id=transaction_id,
                            file_info=swapped,
                            session=db,
                            project_id=project_id,
                        )
                    except Exception as rb_err:
                        rollback_errors.append(f"{swapped['rel_path']}: {rb_err}")

                manifest["state"] = TransactionState.FAILED.value
                if rollback_errors:
                    manifest["state"] = TransactionState.MANUAL_RECONCILIATION_REQUIRED.value
                    manifest["error_message"] = (
                        f"Application failed: {e}. Subsequent auto-rollback encountered errors: {'; '.join(rollback_errors)}"
                    )

                manifest["updated_at"] = datetime.now(timezone.utc).isoformat()
                cls.save_manifest(repo_root_path, manifest)
                cls._append_journal(repo_root_path, transaction_id, "TXN_FAILED", {"state": manifest["state"]})
                cls._sync_db_transaction(db, transaction_id, manifest, repo_root_path)

                raise RuntimeError(f"Transaction application failed and was rolled back: {e}")

    @classmethod
    def rollback_transaction(
        cls,
        project_id: int,
        repo_root: Path | str,
        transaction_id: str,
        force: bool = False,
        acquired_by: str = "apex_rollback",
        db: Session | None = None,
    ) -> dict[str, Any]:
        """Rolls back a committed or partially applied transaction with SHA-256 conflict hardening.
        
        If any file was modified on disk since transaction application (hash != post_hash and hash != pre_hash),
        raises RollbackConflictError without altering files unless force=True.
        """
        from app.models.entities import (
            RemediationApprovalRecord,
            RemediationCandidateRecord,
            RemediationTransaction,
            RemediationWorkflowRecord,
        )
        from app.services.remediation.approval_governance import ApprovalGovernanceService, ApprovalState
        from app.services.remediation.orchestrator import (
            ApprovalValidationError,
            LeaseFencingError,
            RemediationOrchestrator,
            canonicalize_patch,
        )

        repo_root_path = Path(repo_root).resolve()
        manifest = cls.load_manifest(repo_root_path, transaction_id)
        if not manifest:
            raise ValueError(f"Transaction manifest '{transaction_id}' not found.")

        if manifest["state"] not in (
            TransactionState.COMMITTED.value,
            TransactionState.APPLYING.value,
            TransactionState.PARTIALLY_APPLIED.value,
            TransactionState.FAILED.value,
            TransactionState.MANUAL_RECONCILIATION_REQUIRED.value,
        ):
            if manifest["state"] == TransactionState.ROLLED_BACK.value:
                return manifest  # Idempotent
            raise ValueError(f"Transaction '{transaction_id}' is in state {manifest['state']}, cannot rollback.")

        with RepositoryLockContext(
            project_id=project_id,
            repo_path=repo_root_path,
            transaction_id=transaction_id,
            acquired_by=acquired_by,
            db=db,
        ):
            # 1. Conflict detection phase
            conflicts: list[dict[str, Any]] = []
            files_to_restore: list[dict[str, Any]] = []
            for file_info in manifest["files"]:
                target_path = Path(file_info["target_abs_path"])
                if not target_path.exists():
                    conflicts.append({
                        "file": file_info["rel_path"],
                        "issue": "FILE_DELETED",
                        "expected_hash": file_info["post_hash"],
                        "current_hash": None,
                    })
                    continue

                curr_content = target_path.read_text(encoding="utf-8", errors="ignore")
                curr_hash = compute_content_sha256(curr_content)
                if curr_hash == file_info["post_hash"]:
                    files_to_restore.append(file_info)
                elif curr_hash == file_info["pre_hash"]:
                    file_info["status"] = "RESTORED"
                else:
                    conflicts.append({
                        "file": file_info["rel_path"],
                        "issue": "EXTERNAL_MODIFICATION",
                        "expected_pre_hash": file_info["pre_hash"],
                        "expected_post_hash": file_info["post_hash"],
                        "current_hash": curr_hash,
                    })

            if conflicts and not force:
                cls._append_journal(repo_root_path, transaction_id, "ROLLBACK_CONFLICT_DETECTED", {"conflicts": conflicts})
                raise RollbackConflictError(
                    message=f"Rollback rejected: {len(conflicts)} file(s) modified on disk since patch application.",
                    conflicts=conflicts,
                )

            # 2. Restoration phase
            manifest["state"] = TransactionState.ROLLING_BACK.value
            cls.save_manifest(repo_root_path, manifest)
            cls._append_journal(repo_root_path, transaction_id, "TXN_ROLLBACK_START", {"force": force})

            restored_files = []
            targets = manifest["files"] if force else files_to_restore
            for file_info in targets:
                cls._crash_safe_restore_file(
                    repo_root=repo_root_path,
                    transaction_id=transaction_id,
                    file_info=file_info,
                    session=db,
                    project_id=project_id,
                    allow_conflict_override=force,
                )
                restored_files.append(file_info["rel_path"])

            manifest["state"] = TransactionState.ROLLED_BACK.value
            manifest["updated_at"] = datetime.now(timezone.utc).isoformat()
            cls.save_manifest(repo_root_path, manifest)
            cls._append_journal(repo_root_path, transaction_id, "TXN_ROLLED_BACK", {"restored_files": restored_files})

            cls._sync_db_transaction(db, transaction_id, manifest, repo_root_path)
            return manifest

    @classmethod
    def validate_pre_swap_preconditions(
        cls,
        session: Session | None,
        transaction_id: str,
        repo_root: Path | str,
        actor: str,
        worker_instance_id: str | None = None,
        fencing_token: int | None = None,
    ) -> tuple[bool, list[str]]:
        """Executes the comprehensive 20-point pre-swap validation protocol.

        All checks must pass before any file on the target repository disk can be replaced.
        Returns (is_valid, list_of_error_reasons).
        """
        errors: list[str] = []
        repo_root_path = Path(repo_root).resolve()

        # Check 1: Repository root exists and is directory
        if not repo_root_path.is_dir():
            errors.append(f"Check 1 Failed: Repository root does not exist: {repo_root_path}")
            return False, errors

        # Check 2: Transaction manifest exists on disk
        manifest = cls.load_manifest(repo_root_path, transaction_id)
        if not manifest:
            errors.append(f"Check 2 Failed: Transaction manifest not found for '{transaction_id}'")
            return False, errors

        # Check 3: Manifest state is STAGED
        m_state = manifest.get("state")
        if m_state != TransactionState.STAGED.value:
            errors.append(f"Check 3 Failed: Manifest state is '{m_state}', expected STAGED")

        # Check 4: Manifest files list is non-empty
        files = manifest.get("files", [])
        if not files:
            errors.append("Check 4 Failed: Manifest contains no files to swap")

        # If DB session provided, perform DB and governance checks
        db_txn = None
        workflow = None
        approval = None
        candidate = None

        if session is not None:
            from app.models.entities import (
                RemediationApprovalRecord,
                RemediationCandidateRecord,
                RemediationTransaction,
                RemediationWorkflowRecord,
            )
            from app.services.remediation.approval_governance import ApprovalState
            from app.services.remediation.orchestrator import canonicalize_patch

            # Check 5: DB RemediationTransaction exists
            db_txn = session.execute(
                select(RemediationTransaction).where(RemediationTransaction.transaction_id == transaction_id)
            ).scalar_one_or_none()
            if not db_txn:
                errors.append(f"Check 5 Failed: RemediationTransaction '{transaction_id}' not found in database")
            else:
                # Check 6: DB transaction state is STAGED
                if db_txn.state != TransactionState.STAGED.value:
                    errors.append(f"Check 6 Failed: DB transaction state is '{db_txn.state}', expected STAGED")

                # Check 7: Approval record exists and matches transaction
                approval_id = db_txn.approval_id or manifest.get("approval_id")
                if not approval_id:
                    errors.append("Check 7 Failed: No approval_id bound to transaction")
                else:
                    approval = session.execute(
                        select(RemediationApprovalRecord).where(RemediationApprovalRecord.approval_id == approval_id)
                    ).scalar_one_or_none()
                    if not approval:
                        errors.append(f"Check 7 Failed: Bound approval '{approval_id}' not found in database")
                    else:
                        # Check 8: Approval state is CONSUMED by this transaction
                        if approval.state != ApprovalState.CONSUMED.value:
                            errors.append(f"Check 8 Failed: Approval state is '{approval.state}', expected CONSUMED")
                        if approval.consumed_by_transaction_id != transaction_id:
                            errors.append(
                                f"Check 8 Failed: Approval consumed by '{approval.consumed_by_transaction_id}', not '{transaction_id}'"
                            )

                        # Check 9: Approval context hash matches
                        if approval.approval_context_hash != db_txn.approval_context_hash:
                            errors.append(
                                f"Check 9 Failed: Approval context hash mismatch: approval has '{approval.approval_context_hash}', txn has '{db_txn.approval_context_hash}'"
                            )

                        # Check 10: Clean diff hash matches
                        if approval.clean_diff_hash != db_txn.clean_diff_hash:
                            errors.append(
                                f"Check 10 Failed: Clean diff hash mismatch: approval has '{approval.clean_diff_hash}', txn has '{db_txn.clean_diff_hash}'"
                            )

                        # Check 11: Bound candidate exists and version matches
                        candidate = session.execute(
                            select(RemediationCandidateRecord).where(
                                RemediationCandidateRecord.candidate_id == approval.candidate_id
                            )
                        ).scalar_one_or_none()
                        if not candidate:
                            errors.append(f"Check 11 Failed: Bound candidate '{approval.candidate_id}' not found")
                        else:
                            if candidate.candidate_version != approval.candidate_version:
                                errors.append(
                                    f"Check 11 Failed: Candidate version drifted: approval binds v{approval.candidate_version}, candidate is v{candidate.candidate_version}"
                                )

                            # Check 12: Candidate verification status is VERIFIED or VERIFIED_WITH_WARNINGS
                            if not candidate.verifications:
                                errors.append("Check 12 Failed: Candidate has no verification records")
                            else:
                                app_ver_id = getattr(approval, "verification_id", None)
                                matching_v = [v for v in candidate.verifications if v.verification_id == app_ver_id] if app_ver_id else []
                                if app_ver_id and not matching_v:
                                    errors.append(
                                        f"Check 12 Failed: Bound approval verification_id '{app_ver_id}' not found among candidate verifications"
                                    )
                                else:
                                    target_v = matching_v[0] if matching_v else sorted(candidate.verifications, key=lambda v: v.created_at, reverse=True)[0]
                                    if target_v.status not in ("VERIFIED", "VERIFIED_WITH_WARNINGS"):
                                        errors.append(
                                            f"Check 12 Failed: Candidate verification status is '{target_v.status}', must be VERIFIED or VERIFIED_WITH_WARNINGS"
                                        )
                                    if approval.verification_policy_version and target_v.policy_version != approval.verification_policy_version:
                                        errors.append(
                                            f"Check 12 Failed: Verification policy version drift: approval binds '{approval.verification_policy_version}', verification record has '{target_v.policy_version}'"
                                        )

                # Check 13: Repository lock is active and held
                p_id = db_txn.project_id if db_txn else manifest.get("project_id", 1)
                lock_info = RepositoryLockManager.inspect_lock(
                    project_id=p_id,
                    repo_path=repo_root_path,
                    db=session,
                )
                if not lock_info.get("is_locked"):
                    errors.append("Check 13 Failed: Repository is not locked under an active lease lock")
                elif lock_info.get("is_stale"):
                    errors.append("Check 13 Failed: Repository lock lease has expired or process is dead")
                elif lock_info.get("transaction_id") and lock_info.get("transaction_id") != transaction_id:
                    errors.append(
                        f"Check 13 Failed: Repository lock held by different transaction: '{lock_info.get('transaction_id')}'"
                    )

                # Check 14: Workflow exists and strict fencing token check
                wf_id = db_txn.workflow_id or manifest.get("workflow_id")
                if wf_id:
                    workflow = session.execute(
                        select(RemediationWorkflowRecord).where(RemediationWorkflowRecord.workflow_id == wf_id)
                    ).scalar_one_or_none()
                    if not workflow:
                        errors.append(f"Check 14 Failed: Bound workflow '{wf_id}' not found")
                    else:
                        expected_token = fencing_token if fencing_token is not None else db_txn.fencing_token
                        if workflow.fencing_token != expected_token:
                            errors.append(
                                f"Check 14 Failed: Fencing token mismatch: workflow has {workflow.fencing_token}, provided {expected_token}"
                            )

                        expected_worker = worker_instance_id if worker_instance_id is not None else db_txn.worker_instance_id
                        if workflow.worker_instance_id and expected_worker and workflow.worker_instance_id != expected_worker:
                            errors.append(
                                f"Check 15 Failed: Worker instance ID mismatch: workflow has '{workflow.worker_instance_id}', provided '{expected_worker}'"
                            )

        # Check 16: Base tree hash matches if recorded and not UNKNOWN
        base_tree_hash = manifest.get("base_source_tree_hash")
        if base_tree_hash and base_tree_hash not in ("UNKNOWN_TREE_HASH", "none", "None"):
            current_tree_hash = cls._compute_repo_tree_hash(repo_root_path)
            if current_tree_hash != base_tree_hash:
                errors.append(
                    f"Check 16 Failed: Repository source tree hash drifted: expected {base_tree_hash[:8]}, current {current_tree_hash[:8]}"
                )

        # Per-file integrity checks (Checks 17 - 20)
        import unicodedata
        seen_rel_paths = set()
        seen_norm_paths = set()
        seen_case_paths = set()
        seen_nfc_paths = set()

        for idx, f_info in enumerate(files):
            rel_path = f_info.get("rel_path")
            if not rel_path:
                errors.append(f"Check 17 Failed: File at index {idx} has no rel_path")
                continue

            # Path traversal and absolute path rejection
            if os.path.isabs(rel_path) or ".." in Path(rel_path).parts:
                errors.append(f"Check 17 Failed: Absolute path or traversal detected in rel_path: '{rel_path}'")
                continue

            # Duplicate normalized path check
            norm_rel = os.path.normpath(rel_path)
            if norm_rel in seen_norm_paths:
                errors.append(f"Check 17 Failed: Duplicate normalized file path detected: '{norm_rel}'")
            seen_norm_paths.add(norm_rel)

            # Case-insensitive collision check
            case_rel = norm_rel.lower()
            if case_rel in seen_case_paths:
                errors.append(f"Check 17 Failed: Case-insensitive path collision detected: '{rel_path}'")
            seen_case_paths.add(case_rel)

            # Unicode normalization collision check (NFC vs NFD)
            nfc_rel = unicodedata.normalize("NFC", norm_rel)
            if nfc_rel in seen_nfc_paths:
                errors.append(f"Check 17 Failed: Unicode normalization collision detected: '{rel_path}'")
            seen_nfc_paths.add(nfc_rel)

            target_abs = (repo_root_path / rel_path).resolve()

            # Check 17: Path traversal safety against repo root
            if not str(target_abs).startswith(str(repo_root_path)):
                errors.append(f"Check 17 Failed: Path traversal detected for file '{rel_path}'")
                continue

            # Parent directory replacement check
            if target_abs == repo_root_path or repo_root_path in target_abs.parents and target_abs == repo_root_path:
                errors.append(f"Check 17 Failed: Target path cannot be the repository root: '{rel_path}'")
                continue

            # Check 18: Symlink safety (target and parent directories)
            if target_abs.is_symlink():
                errors.append(f"Check 18 Failed: Symlink target detected for file '{rel_path}'")
                continue

            # TOCTOU symlink traversal check through parent directory chain
            parent_check = target_abs.parent
            symlink_in_parents = False
            while parent_check != repo_root_path and parent_check != parent_check.parent:
                if parent_check.is_symlink():
                    errors.append(f"Check 18 Failed: Symlink in parent path detected for '{rel_path}' at '{parent_check}'")
                    symlink_in_parents = True
                    break
                parent_check = parent_check.parent
            if symlink_in_parents:
                continue

            # Hard-link check (reject existing target files with multiple hardlinks)
            if target_abs.exists() and not target_abs.is_symlink():
                try:
                    if target_abs.stat().st_nlink > 1:
                        errors.append(f"Check 18 Failed: Multiple hard-links detected on target file '{rel_path}' (st_nlink > 1)")
                        continue
                except Exception:
                    pass

            # Check 19: Disk file pre-hash verification
            if not target_abs.is_file():
                errors.append(f"Check 19 Failed: Target file '{rel_path}' does not exist on disk")
            else:
                disk_content = target_abs.read_text(encoding="utf-8", errors="ignore")
                disk_hash = compute_content_sha256(disk_content)
                expected_pre = f_info.get("pre_hash")
                if disk_hash != expected_pre:
                    errors.append(
                        f"Check 19 Failed: Disk pre-hash mismatch for '{rel_path}': expected {expected_pre[:8] if expected_pre else 'None'}, found {disk_hash[:8]}"
                    )

            # Check 20: Staged file post-hash and backup verification
            staged_p = Path(f_info.get("staged_path", ""))
            if not staged_p.is_file():
                errors.append(f"Check 20 Failed: Staged file missing for '{rel_path}' at '{staged_p}'")
            else:
                staged_content = staged_p.read_text(encoding="utf-8", errors="ignore")
                staged_hash = compute_content_sha256(staged_content)
                expected_post = f_info.get("post_hash")
                if staged_hash != expected_post:
                    errors.append(
                        f"Check 20 Failed: Staged post-hash mismatch for '{rel_path}': expected {expected_post[:8] if expected_post else 'None'}, found {staged_hash[:8]}"
                    )

            backup_p = Path(f_info.get("backup_path", ""))
            if not backup_p.is_file():
                errors.append(f"Check 20 Failed: Backup file missing for '{rel_path}' at '{backup_p}'")
            else:
                backup_content = backup_p.read_text(encoding="utf-8", errors="ignore")
                backup_hash = compute_content_sha256(backup_content)
                expected_pre = f_info.get("pre_hash")
                if backup_hash != expected_pre:
                    errors.append(
                        f"Check 20 Failed: Backup hash corrupted for '{rel_path}': expected {expected_pre[:8] if expected_pre else 'None'}, found {backup_hash[:8]}"
                    )

        return len(errors) == 0, errors

    @classmethod
    def execute_controlled_swap(
        cls,
        session: Session,
        project_id: int,
        repo_root: Path | str,
        transaction_id: str,
        actor: str,
        worker_instance_id: str | None = None,
        fencing_token: int | None = None,
        run_post_verification: bool = True,
    ) -> dict[str, Any]:
        """Atomically swaps staged files into the target repository under strict governance.

        Requires:
        1. 20-point pre-swap precondition validation passes completely.
        2. Repository lock acquired and active.
        3. Authoritative fencing token and worker instance ID verification.
        4. Per-file pre-hash & staged post-hash re-verification right before atomic replace.
        5. Atomic per-file replace with fsync.
        6. Immediate state tracking (APPLYING -> SWAPPING -> SWAPPED / PARTIALLY_APPLIED).
        7. Automatic conflict-safe rollback if any intermediate file replacement fails.
        """
        repo_root_path = Path(repo_root).resolve()
        manifest = cls.load_manifest(repo_root_path, transaction_id)
        if not manifest:
            raise ValueError(f"Transaction manifest '{transaction_id}' not found.")

        # Acquire repository lock
        with RepositoryLockContext(
            project_id=project_id,
            repo_path=repo_root_path,
            transaction_id=transaction_id,
            acquired_by=actor,
            db=session,
        ):
            # Pre-swap 20-point validation
            is_valid, val_errors = cls.validate_pre_swap_preconditions(
                session=session,
                transaction_id=transaction_id,
                repo_root=repo_root_path,
                actor=actor,
                worker_instance_id=worker_instance_id,
                fencing_token=fencing_token,
            )
            if not is_valid:
                cls._append_journal(
                    repo_root_path,
                    transaction_id,
                    "PRE_SWAP_VALIDATION_FAILED",
                    {"errors": val_errors},
                )
                raise ValueError(f"Pre-swap validation failed: {'; '.join(val_errors)}")

            # Transition STAGED -> APPLYING
            validate_transaction_transition(manifest["state"], TransactionState.APPLYING.value)
            manifest["state"] = TransactionState.APPLYING.value
            manifest["updated_at"] = datetime.now(timezone.utc).isoformat()
            cls.save_manifest(repo_root_path, manifest)
            cls._append_journal(
                repo_root_path,
                transaction_id,
                "SWAP_PHASE_STARTED",
                {
                    "actor": actor,
                    "worker_instance_id": worker_instance_id,
                    "fencing_token": fencing_token,
                    "files_count": len(manifest["files"]),
                },
            )
            cls._sync_db_transaction(session, transaction_id, manifest, repo_root_path)

            swapped_files: list[dict[str, Any]] = []
            try:
                for idx, file_info in enumerate(manifest["files"]):
                    rel_path = file_info["rel_path"]
                    target_path = Path(file_info["target_abs_path"])
                    staged_path = Path(file_info["staged_path"])

                    # Exact fencing & lock guard validation before every file replacement
                    cls._verify_mutation_guard(
                        session=session,
                        project_id=project_id,
                        repo_root=repo_root_path,
                        transaction_id=transaction_id,
                        expected_worker_id=worker_instance_id,
                        expected_fencing_token=fencing_token,
                    )

                    file_info["status"] = "SWAPPING"
                    cls.save_manifest(repo_root_path, manifest)

                    # Re-verify disk content matches pre_hash
                    current_content = target_path.read_text(encoding="utf-8", errors="ignore")
                    current_hash = compute_content_sha256(current_content)
                    if current_hash != file_info["pre_hash"]:
                        raise RuntimeError(
                            f"Pre-hash mismatch for '{rel_path}': expected {file_info['pre_hash'][:8]}, found {current_hash[:8]}"
                        )

                    # Re-verify staged content matches post_hash
                    staged_content = staged_path.read_text(encoding="utf-8", errors="ignore")
                    staged_hash = compute_content_sha256(staged_content)
                    if staged_hash != file_info["post_hash"]:
                        raise RuntimeError(
                            f"Staged post-hash mismatch for '{rel_path}': expected {file_info['post_hash'][:8]}, found {staged_hash[:8]}"
                        )

                    cls._append_journal(
                        repo_root_path,
                        transaction_id,
                        "FILE_SWAP_BEGIN",
                        {"file": rel_path, "index": idx, "post_hash": file_info["post_hash"]},
                    )

                    # Atomic file swap
                    os.replace(staged_path, target_path)

                    # fsync where supported
                    try:
                        with open(target_path, "r", encoding="utf-8") as f:
                            os.fsync(f.fileno())
                    except Exception:
                        pass

                    file_info["status"] = "SWAPPED"
                    swapped_files.append(file_info)
                    cls.save_manifest(repo_root_path, manifest)
                    cls._append_journal(
                        repo_root_path,
                        transaction_id,
                        "FILE_SWAP_SUCCESS",
                        {"file": rel_path, "index": idx, "post_hash": file_info["post_hash"]},
                    )

                # All files swapped successfully: transition to POST_VERIFYING first
                cls._verify_mutation_guard(
                    session=session,
                    project_id=project_id,
                    repo_root=repo_root_path,
                    transaction_id=transaction_id,
                    expected_worker_id=worker_instance_id,
                    expected_fencing_token=fencing_token,
                )
                validate_transaction_transition(manifest["state"], TransactionState.POST_VERIFYING.value)
                manifest["state"] = TransactionState.POST_VERIFYING.value
                manifest["updated_at"] = datetime.now(timezone.utc).isoformat()
                cls.save_manifest(repo_root_path, manifest)
                cls._append_journal(
                    repo_root_path,
                    transaction_id,
                    "TXN_POST_VERIFYING_START",
                    {"swapped_files_count": len(swapped_files)},
                )
                cls._sync_db_transaction(session, transaction_id, manifest, repo_root_path)

                if run_post_verification:
                    pv_result = cls._run_multi_file_verification(repo_root_path, manifest["files"])
                    manifest["post_verification"] = pv_result
                    if not pv_result.get("verified", False):
                        cls._append_journal(
                            repo_root_path,
                            transaction_id,
                            "POST_VERIFICATION_FAILED",
                            {"regressions": pv_result.get("regressions", [])},
                        )
                        raise RuntimeError(
                            f"Post-swap verification failed: {'; '.join(pv_result.get('regressions', []))}"
                        )

                # Post-verification succeeded: record audit event and commit
                cls._verify_mutation_guard(
                    session=session,
                    project_id=project_id,
                    repo_root=repo_root_path,
                    transaction_id=transaction_id,
                    expected_worker_id=worker_instance_id,
                    expected_fencing_token=fencing_token,
                )
                validate_transaction_transition(manifest["state"], TransactionState.COMMITTED.value)
                manifest["state"] = TransactionState.COMMITTED.value
                manifest["updated_at"] = datetime.now(timezone.utc).isoformat()
                cls.save_manifest(repo_root_path, manifest)
                cls._append_journal(
                    repo_root_path,
                    transaction_id,
                    "TXN_COMMITTED",
                    {
                        "swapped_files_count": len(swapped_files),
                        "post_verification": manifest.get("post_verification"),
                    },
                )
                cls._sync_db_transaction(session, transaction_id, manifest, repo_root_path)

                # Record audit events if workflow attached
                try:
                    from app.services.remediation.orchestrator import RemediationOrchestrator
                    from app.models.entities import RemediationWorkflowRecord
                    wf_id = manifest.get("workflow_id")
                    if wf_id:
                        wf = session.query(RemediationWorkflowRecord).filter_by(workflow_id=wf_id).first()
                        if wf:
                            RemediationOrchestrator._record_audit_event(
                                session=session,
                                workflow_id=wf_id,
                                project_id=project_id,
                                tenant_id=wf.tenant_id,
                                from_state=wf.state,
                                to_state=wf.state,
                                action="TRANSACTION_POST_VERIFIED",
                                actor=actor,
                                event_payload={
                                    "transaction_id": transaction_id,
                                    "post_verification": manifest.get("post_verification"),
                                },
                            )
                            RemediationOrchestrator._record_audit_event(
                                session=session,
                                workflow_id=wf_id,
                                project_id=project_id,
                                tenant_id=wf.tenant_id,
                                from_state=wf.state,
                                to_state=wf.state,
                                action="TRANSACTION_SWAP_COMMITTED",
                                actor=actor,
                                event_payload={
                                    "transaction_id": transaction_id,
                                    "files_count": len(swapped_files),
                                },
                            )
                            session.commit()
                except Exception as audit_err:
                    logger.warning("Audit event logging failed: %s", audit_err)

                return manifest

            except Exception as swap_err:
                logger.error("Controlled swap failed for transaction %s: %s", transaction_id, swap_err)
                manifest["state"] = TransactionState.PARTIALLY_APPLIED.value
                manifest["error_message"] = str(swap_err)
                manifest["updated_at"] = datetime.now(timezone.utc).isoformat()
                cls.save_manifest(repo_root_path, manifest)
                cls._append_journal(
                    repo_root_path,
                    transaction_id,
                    "SWAP_FAILED_INTERMEDIATE",
                    {
                        "error": str(swap_err),
                        "swapped_files_count": len(swapped_files),
                    },
                )
                cls._sync_db_transaction(session, transaction_id, manifest, repo_root_path)

                # Auto-rollback swapped files using 12-step crash-safe protocol
                rb_errors = []
                for swapped in reversed(swapped_files):
                    try:
                        cls._crash_safe_restore_file(
                            repo_root=repo_root_path,
                            transaction_id=transaction_id,
                            file_info=swapped,
                            session=session,
                            project_id=project_id,
                            worker_instance_id=worker_instance_id,
                            fencing_token=fencing_token,
                        )
                    except Exception as rb_exc:
                        rb_errors.append(f"{swapped['rel_path']}: {rb_exc}")

                if rb_errors:
                    manifest["state"] = TransactionState.MANUAL_RECONCILIATION_REQUIRED.value
                    manifest["error_message"] = (
                        f"Swap failure: {swap_err}. Subsequent auto-rollback encountered errors: {'; '.join(rb_errors)}"
                    )
                else:
                    manifest["state"] = TransactionState.FAILED.value

                manifest["updated_at"] = datetime.now(timezone.utc).isoformat()
                cls.save_manifest(repo_root_path, manifest)
                cls._append_journal(repo_root_path, transaction_id, "TXN_FAILED", {"state": manifest["state"]})
                cls._sync_db_transaction(session, transaction_id, manifest, repo_root_path)

                raise RuntimeError(
                    f"Controlled swap failed and auto-rollback executed (state: {manifest['state']}): {swap_err}"
                )

    @classmethod
    def execute_controlled_rollback(
        cls,
        session: Session | None,
        project_id: int,
        repo_root: Path | str,
        transaction_id: str,
        actor: str = "apex_rollback",
        worker_instance_id: str | None = None,
        fencing_token: int | None = None,
    ) -> dict[str, Any]:
        """Rolls back a committed, applying, or partially applied transaction with strict conflict detection.

        Protects developer source files: if any file on disk does not match pre_hash or post_hash,
        it represents an external modification. The engine immediately halts and transitions to
        MANUAL_RECONCILIATION_REQUIRED, never overwriting third-party changes.
        """
        repo_root_path = Path(repo_root).resolve()
        manifest = cls.load_manifest(repo_root_path, transaction_id)
        if not manifest:
            raise ValueError(f"Transaction manifest '{transaction_id}' not found.")

        current_state = manifest.get("state")
        if current_state == TransactionState.ROLLED_BACK.value:
            return manifest  # Idempotent

        allowed_rollback_states = (
            TransactionState.COMMITTED.value,
            TransactionState.APPLYING.value,
            TransactionState.PARTIALLY_APPLIED.value,
            TransactionState.POST_VERIFYING.value,
            TransactionState.FAILED.value,
            TransactionState.MANUAL_RECONCILIATION_REQUIRED.value,
        )
        if current_state not in allowed_rollback_states:
            raise ValueError(
                f"Transaction '{transaction_id}' is in state '{current_state}', cannot rollback."
            )

        with RepositoryLockContext(
            project_id=project_id,
            repo_path=repo_root_path,
            transaction_id=transaction_id,
            acquired_by=actor,
            db=session,
        ):
            # Exact fencing check before rollback sequence
            cls._verify_mutation_guard(
                session=session,
                project_id=project_id,
                repo_root=repo_root_path,
                transaction_id=transaction_id,
                expected_worker_id=worker_instance_id,
                expected_fencing_token=fencing_token,
            )

            # 1. Developer modification & conflict detection phase
            conflicts: list[dict[str, Any]] = []
            files_to_restore: list[dict[str, Any]] = []

            for file_info in manifest.get("files", []):
                rel_path = file_info["rel_path"]
                target_path = Path(file_info["target_abs_path"])
                backup_path = Path(file_info["backup_path"])

                if not backup_path.is_file():
                    conflicts.append({
                        "file": rel_path,
                        "issue": "MISSING_BACKUP",
                        "backup_path": str(backup_path),
                    })
                    continue

                # Verify backup integrity
                backup_content = backup_path.read_text(encoding="utf-8", errors="ignore")
                backup_hash = compute_content_sha256(backup_content)
                if backup_hash != file_info["pre_hash"]:
                    conflicts.append({
                        "file": rel_path,
                        "issue": "BACKUP_CORRUPTED",
                        "expected_hash": file_info["pre_hash"],
                        "backup_hash": backup_hash,
                    })
                    continue

                if not target_path.exists():
                    conflicts.append({
                        "file": rel_path,
                        "issue": "FILE_DELETED",
                        "expected_post_hash": file_info["post_hash"],
                    })
                    continue

                curr_content = target_path.read_text(encoding="utf-8", errors="ignore")
                curr_hash = compute_content_sha256(curr_content)

                if curr_hash == file_info["post_hash"]:
                    files_to_restore.append(file_info)
                elif curr_hash == file_info["pre_hash"]:
                    file_info["status"] = "RESTORED"
                else:
                    conflicts.append({
                        "file": rel_path,
                        "issue": "EXTERNAL_MODIFICATION",
                        "current_hash": curr_hash,
                        "expected_pre_hash": file_info["pre_hash"],
                        "expected_post_hash": file_info["post_hash"],
                    })

            if conflicts:
                manifest["state"] = TransactionState.MANUAL_RECONCILIATION_REQUIRED.value
                manifest["error_message"] = (
                    f"Rollback halted: {len(conflicts)} conflict(s) detected (developer modifications or missing backups)."
                )
                manifest["updated_at"] = datetime.now(timezone.utc).isoformat()
                cls.save_manifest(repo_root_path, manifest)
                cls._append_journal(
                    repo_root_path,
                    transaction_id,
                    "ROLLBACK_CONFLICT_EXTERNAL_EDIT",
                    {"conflicts": conflicts},
                )
                cls._sync_db_transaction(session, transaction_id, manifest, repo_root_path)

                # Record audit event if workflow attached
                if session is not None:
                    try:
                        from app.services.remediation.orchestrator import RemediationOrchestrator
                        from app.models.entities import RemediationWorkflowRecord
                        wf_id = manifest.get("workflow_id")
                        if wf_id:
                            wf = session.query(RemediationWorkflowRecord).filter_by(workflow_id=wf_id).first()
                            if wf:
                                RemediationOrchestrator._record_audit_event(
                                    session=session,
                                    workflow_id=wf_id,
                                    project_id=project_id,
                                    tenant_id=wf.tenant_id,
                                    from_state=wf.state,
                                    to_state=wf.state,
                                    action="TRANSACTION_ROLLBACK_CONFLICT",
                                    actor=actor,
                                    event_payload={"transaction_id": transaction_id, "conflicts": conflicts},
                                )
                                session.commit()
                    except Exception as a_err:
                        logger.warning("Audit log error on rollback conflict: %s", a_err)

                raise RollbackConflictError(
                    message=f"Rollback halted: {len(conflicts)} file(s) modified externally or have missing backups.",
                    conflicts=conflicts,
                )

            # 2. Restoration phase
            cls._verify_mutation_guard(
                session=session,
                project_id=project_id,
                repo_root=repo_root_path,
                transaction_id=transaction_id,
                expected_worker_id=worker_instance_id,
                expected_fencing_token=fencing_token,
            )
            validate_transaction_transition(manifest["state"], TransactionState.ROLLING_BACK.value)
            manifest["state"] = TransactionState.ROLLING_BACK.value
            manifest["updated_at"] = datetime.now(timezone.utc).isoformat()
            cls.save_manifest(repo_root_path, manifest)
            cls._append_journal(repo_root_path, transaction_id, "TXN_ROLLBACK_START", {})

            restored_files = []
            for f_info in files_to_restore:
                cls._crash_safe_restore_file(
                    repo_root=repo_root_path,
                    transaction_id=transaction_id,
                    file_info=f_info,
                    session=session,
                    project_id=project_id,
                    worker_instance_id=worker_instance_id,
                    fencing_token=fencing_token,
                )
                restored_files.append(f_info["rel_path"])

            cls._verify_mutation_guard(
                session=session,
                project_id=project_id,
                repo_root=repo_root_path,
                transaction_id=transaction_id,
                expected_worker_id=worker_instance_id,
                expected_fencing_token=fencing_token,
            )
            validate_transaction_transition(manifest["state"], TransactionState.ROLLED_BACK.value)
            manifest["state"] = TransactionState.ROLLED_BACK.value
            manifest["updated_at"] = datetime.now(timezone.utc).isoformat()
            cls.save_manifest(repo_root_path, manifest)
            cls._append_journal(
                repo_root_path,
                transaction_id,
                "TXN_ROLLED_BACK",
                {"restored_files": restored_files},
            )
            cls._sync_db_transaction(session, transaction_id, manifest, repo_root_path)

            if session is not None:
                try:
                    from app.services.remediation.orchestrator import RemediationOrchestrator
                    from app.models.entities import RemediationWorkflowRecord
                    wf_id = manifest.get("workflow_id")
                    if wf_id:
                        wf = session.query(RemediationWorkflowRecord).filter_by(workflow_id=wf_id).first()
                        if wf:
                            RemediationOrchestrator._record_audit_event(
                                session=session,
                                workflow_id=wf_id,
                                project_id=project_id,
                                tenant_id=wf.tenant_id,
                                from_state=wf.state,
                                to_state=wf.state,
                                action="TRANSACTION_ROLLED_BACK",
                                actor=actor,
                                event_payload={"transaction_id": transaction_id, "restored_files": restored_files},
                            )
                            session.commit()
                except Exception as a_err:
                    logger.warning("Audit log error on rollback: %s", a_err)

            return manifest

    @classmethod
    def _run_multi_file_verification(
        cls,
        repo_root: Path,
        files: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Runs post-apply verification across all modified files."""
        checked_files = []
        syntax_errors = []

        for f_info in files:
            rel = f_info["rel_path"]
            abs_p = Path(f_info["target_abs_path"])
            checked_files.append(rel)

            if rel.endswith(".py") and abs_p.is_file():
                try:
                    import ast
                    ast.parse(abs_p.read_text(encoding="utf-8", errors="ignore"))
                except SyntaxError as se:
                    syntax_errors.append(f"{rel}: SyntaxError at line {se.lineno}: {se.msg}")

        if syntax_errors:
            return {
                "status": "REGRESSION_DETECTED",
                "verified": False,
                "regressions": syntax_errors,
                "files_checked": checked_files,
                "verified_at": datetime.now(timezone.utc).isoformat(),
            }

        return {
            "status": "NO_NEW_FINDINGS_DETECTED_BY_EXECUTED_ANALYZERS",
            "verified": True,
            "regressions": [],
            "files_checked": checked_files,
            "verified_at": datetime.now(timezone.utc).isoformat(),
        }

    @classmethod
    def _sync_db_transaction(
        cls,
        db: Session | None,
        transaction_id: str,
        manifest: dict[str, Any],
        repo_root: Path,
    ) -> None:
        if db is None:
            return
        try:
            from app.models.entities import RemediationTransaction
            db_txn = db.query(RemediationTransaction).filter(
                RemediationTransaction.transaction_id == transaction_id
            ).first()
            if db_txn:
                db_txn.state = manifest["state"]
                db_txn.files_count = manifest["files_count"]
                db_txn.manifest = manifest
                db_txn.journal = cls.get_journal(repo_root, transaction_id)
                db_txn.post_verification = manifest.get("post_verification")
                db_txn.error_message = manifest.get("error_message")
                db.commit()
        except Exception as e:
            db.rollback()
            logger.error("Failed to sync RemediationTransaction to DB: %s", e)
