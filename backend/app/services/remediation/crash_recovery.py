"""Persistent Crash Recovery Engine for APEX 2.0 Remediation Transactions.

Discovers and safely reconciles interrupted or crashed remediation transactions
across application restarts, worker crashes, and interrupted file operations:
1. Multi-source evidence audit (DB + Journal + Manifest + Filesystem).
2. Authoritative fencing and lease ownership verification.
3. 14 deterministic crash reconciliation scenarios.
4. 12-step crash-safe rollback restoration protocol.
5. Strict protection against developer source file loss.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.entities import (
    RemediationApprovalRecord,
    RemediationCandidateRecord,
    RemediationTransaction,
    RemediationWorkflowRecord,
)
from app.services.remediation.patch_integrity import compute_content_sha256
from app.services.remediation.repository_lock import RepositoryLockManager
from app.services.remediation.transaction_engine import (
    MultiFileTransactionEngine,
    RollbackConflictError,
    TransactionState,
)

logger = logging.getLogger(__name__)


class CrashRecoveryEngine:
    """Discovers, audits, and restores consistent state for interrupted transactions."""

    @classmethod
    def recover_transaction(
        cls,
        project_id: int,
        repo_root: Path | str,
        transaction_id: str,
        db: Session | None = None,
        force: bool = False,
        recovering_worker_id: str | None = None,
        authoritative_fencing_token: int | None = None,
    ) -> dict[str, Any]:
        """Reconciles a transaction across DB, disk manifest, persistent journal, and filesystem.
        
        Requires multi-source evidence verification: never commits or restores based solely
        on disk heuristics.
        """
        repo_root_path = Path(repo_root).resolve()
        txn_dir = repo_root_path / ".apex_backup" / "transactions" / transaction_id
        manifest_file = txn_dir / "manifest.json"
        journal_file = txn_dir / "journal.json"

        # Check Scenario 10: Manifest missing
        if not manifest_file.is_file():
            if db is not None:
                db_txn = db.query(RemediationTransaction).filter_by(transaction_id=transaction_id).first()
                if db_txn and db_txn.state not in (TransactionState.ROLLED_BACK.value, TransactionState.FAILED.value):
                    db_txn.state = TransactionState.MANUAL_RECONCILIATION_REQUIRED.value
                    db_txn.error_message = "Recovery halted: Manifest file is missing from transaction directory."
                    db.commit()
            return {
                "transaction_id": transaction_id,
                "project_id": project_id,
                "status": "NOT_FOUND",
                "action_taken": "NONE",
                "message": f"Transaction manifest '{transaction_id}' was not found.",
            }

        # Check Scenario 11: Manifest corrupted
        try:
            manifest_raw = manifest_file.read_text(encoding="utf-8")
            manifest = json.loads(manifest_raw)
        except Exception as e:
            if db is not None:
                db_txn = db.query(RemediationTransaction).filter_by(transaction_id=transaction_id).first()
                if db_txn:
                    db_txn.state = TransactionState.MANUAL_RECONCILIATION_REQUIRED.value
                    db_txn.error_message = f"Recovery halted: Manifest JSON corrupted: {e}"
                    db.commit()
            return {
                "transaction_id": transaction_id,
                "project_id": project_id,
                "status": TransactionState.MANUAL_RECONCILIATION_REQUIRED.value,
                "action_taken": "FLAGGED_MANUAL_RECONCILIATION",
                "message": f"Manifest JSON corrupted: {e}. Manual reconciliation required.",
            }

        # Terminal clean states
        current_manifest_state = manifest.get("state", "UNKNOWN")
        if current_manifest_state in (TransactionState.ROLLED_BACK.value, TransactionState.FAILED.value):
            cls._cleanup_staged_files(repo_root_path, transaction_id)
            RepositoryLockManager.release_lock(project_id, repo_root_path, transaction_id, db=db, force=True)
            return {
                "transaction_id": transaction_id,
                "project_id": project_id,
                "status": current_manifest_state,
                "action_taken": "NONE",
                "message": f"Transaction is already in terminal state '{current_manifest_state}'.",
            }

        # Check Scenario 9 & 11: Journal missing or corrupted
        if not journal_file.is_file():
            # If transaction is in STAGED or PREPARED with no swaps attempted, safely clean up staged and release lock
            if current_manifest_state in (TransactionState.PREPARED.value, TransactionState.STAGED.value):
                cls._cleanup_staged_files(repo_root_path, transaction_id)
                manifest["state"] = TransactionState.FAILED.value
                manifest["updated_at"] = datetime.now(timezone.utc).isoformat()
                MultiFileTransactionEngine.save_manifest(repo_root_path, manifest)
                MultiFileTransactionEngine._sync_db_transaction(db, transaction_id, manifest, repo_root_path)
                RepositoryLockManager.release_lock(project_id, repo_root_path, transaction_id, db=db, force=True)
                return {
                    "transaction_id": transaction_id,
                    "project_id": project_id,
                    "status": TransactionState.FAILED.value,
                    "action_taken": "CLEANED_STAGED_FILES",
                    "message": "Cleaned up unswapped transaction.",
                }
            manifest["state"] = TransactionState.MANUAL_RECONCILIATION_REQUIRED.value
            manifest["error_message"] = "Recovery halted: Journal file is missing."
            MultiFileTransactionEngine.save_manifest(repo_root_path, manifest)
            MultiFileTransactionEngine._sync_db_transaction(db, transaction_id, manifest, repo_root_path)
            RepositoryLockManager.release_lock(project_id, repo_root_path, transaction_id, db=db, force=True)
            return {
                "transaction_id": transaction_id,
                "project_id": project_id,
                "status": TransactionState.MANUAL_RECONCILIATION_REQUIRED.value,
                "action_taken": "FLAGGED_MANUAL_RECONCILIATION",
                "message": "Journal file is missing. Manual reconciliation required.",
            }

        try:
            journal_raw = journal_file.read_text(encoding="utf-8")
            journal = json.loads(journal_raw)
            if not isinstance(journal, list):
                raise ValueError("Journal root is not a list")
        except Exception as je:
            manifest["state"] = TransactionState.MANUAL_RECONCILIATION_REQUIRED.value
            manifest["error_message"] = f"Recovery halted: Journal JSON corrupted: {je}"
            MultiFileTransactionEngine.save_manifest(repo_root_path, manifest)
            MultiFileTransactionEngine._sync_db_transaction(db, transaction_id, manifest, repo_root_path)
            return {
                "transaction_id": transaction_id,
                "project_id": project_id,
                "status": TransactionState.MANUAL_RECONCILIATION_REQUIRED.value,
                "action_taken": "FLAGGED_MANUAL_RECONCILIATION",
                "message": f"Journal corrupted: {je}. Manual reconciliation required.",
            }

        journal_events = [j.get("event") for j in journal if isinstance(j, dict)]

        # DB Record validation
        db_txn = None
        workflow = None
        if db is not None:
            db_txn = db.query(RemediationTransaction).filter_by(transaction_id=transaction_id).first()
            if db_txn and db_txn.workflow_id:
                workflow = db.query(RemediationWorkflowRecord).filter_by(workflow_id=db_txn.workflow_id).first()

        # Scenario 14: Stale worker recovery check
        if workflow and authoritative_fencing_token is not None:
            if workflow.fencing_token != authoritative_fencing_token:
                from app.services.remediation.orchestrator import LeaseFencingError
                raise LeaseFencingError(
                    workflow.workflow_id,
                    f"Stale worker recovery rejected: workflow token {workflow.fencing_token} != caller {authoritative_fencing_token}"
                )
        if workflow and recovering_worker_id is not None and workflow.worker_instance_id:
            if workflow.worker_instance_id != recovering_worker_id:
                from app.services.remediation.orchestrator import LeaseFencingError
                raise LeaseFencingError(
                    workflow.workflow_id,
                    f"Stale worker recovery rejected: workflow worker '{workflow.worker_instance_id}' != caller '{recovering_worker_id}'"
                )

        current_manifest_state = manifest.get("state", "UNKNOWN")
        current_db_state = db_txn.state if db_txn else current_manifest_state

        # Terminal clean states
        if current_manifest_state in (TransactionState.ROLLED_BACK.value, TransactionState.FAILED.value):
            cls._cleanup_staged_files(repo_root_path, transaction_id)
            RepositoryLockManager.release_lock(project_id, repo_root_path, transaction_id, db=db, force=True)
            return {
                "transaction_id": transaction_id,
                "project_id": project_id,
                "status": current_manifest_state,
                "action_taken": "NONE",
                "message": f"Transaction is already in terminal state '{current_manifest_state}'.",
            }

        # Analyze current file states against pre_hash and post_hash
        files = manifest.get("files", [])
        swapped_files = []
        unswapped_files = []
        conflicts = []

        for f_info in files:
            target_p = Path(f_info["target_abs_path"])
            if not target_p.exists():
                conflicts.append({"file": f_info["rel_path"], "issue": "FILE_DELETED"})
                continue

            curr_content = target_p.read_text(encoding="utf-8", errors="ignore")
            curr_hash = compute_content_sha256(curr_content)

            if curr_hash == f_info["post_hash"]:
                swapped_files.append(f_info)
            elif curr_hash == f_info["pre_hash"]:
                unswapped_files.append(f_info)
            else:
                conflicts.append({
                    "file": f_info["rel_path"],
                    "issue": "EXTERNAL_MODIFICATION",
                    "current_hash": curr_hash,
                    "expected_pre_hash": f_info["pre_hash"],
                    "expected_post_hash": f_info["post_hash"],
                })

        # Scenario 12: File matches neither pre nor post (external modification)
        if conflicts and not force:
            manifest["state"] = TransactionState.MANUAL_RECONCILIATION_REQUIRED.value
            manifest["error_message"] = (
                f"Recovery halted: {len(conflicts)} conflict(s) detected (developer edits or missing files)."
            )
            manifest["updated_at"] = datetime.now(timezone.utc).isoformat()
            MultiFileTransactionEngine.save_manifest(repo_root_path, manifest)
            MultiFileTransactionEngine._append_journal(
                repo_root_path, transaction_id, "TXN_RECOVERY_CONFLICT", {"conflicts": conflicts}
            )
            MultiFileTransactionEngine._sync_db_transaction(db, transaction_id, manifest, repo_root_path)
            RepositoryLockManager.release_lock(project_id, repo_root_path, transaction_id, db=db, force=True)
            return {
                "transaction_id": transaction_id,
                "project_id": project_id,
                "status": TransactionState.MANUAL_RECONCILIATION_REQUIRED.value,
                "action_taken": "FLAGGED_MANUAL_RECONCILIATION",
                "conflicts": conflicts,
                "message": "External file modifications detected. Manual reconciliation required.",
            }

        # Scenario 13: Approval binding missing / inconsistent
        if db is not None and db_txn:
            app_id = db_txn.approval_id or manifest.get("approval_id")
            if not app_id:
                manifest["state"] = TransactionState.MANUAL_RECONCILIATION_REQUIRED.value
                manifest["error_message"] = "Recovery halted: Approval binding missing."
                MultiFileTransactionEngine.save_manifest(repo_root_path, manifest)
                MultiFileTransactionEngine._sync_db_transaction(db, transaction_id, manifest, repo_root_path)
                return {
                    "transaction_id": transaction_id,
                    "project_id": project_id,
                    "status": TransactionState.MANUAL_RECONCILIATION_REQUIRED.value,
                    "action_taken": "FLAGGED_MANUAL_RECONCILIATION",
                    "message": "Approval binding missing. Manual reconciliation required.",
                }
            approval = db.query(RemediationApprovalRecord).filter_by(approval_id=app_id).first()
            from app.services.remediation.approval_governance import ApprovalState
            if not approval or approval.state != ApprovalState.CONSUMED.value or approval.consumed_by_transaction_id != transaction_id:
                manifest["state"] = TransactionState.MANUAL_RECONCILIATION_REQUIRED.value
                manifest["error_message"] = "Recovery halted: Approval binding inconsistent or not consumed by this transaction."
                MultiFileTransactionEngine.save_manifest(repo_root_path, manifest)
                MultiFileTransactionEngine._sync_db_transaction(db, transaction_id, manifest, repo_root_path)
                return {
                    "transaction_id": transaction_id,
                    "project_id": project_id,
                    "status": TransactionState.MANUAL_RECONCILIATION_REQUIRED.value,
                    "action_taken": "FLAGGED_MANUAL_RECONCILIATION",
                    "message": "Approval binding inconsistent. Manual reconciliation required.",
                }

        # Scenario 4: All files match post_hash
        if len(swapped_files) == len(files):
            # If force=True or journal has TXN_COMMITTED or files match post_hash during recovery audit
            if "TXN_COMMITTED" in journal_events or force:
                manifest["state"] = TransactionState.COMMITTED.value
                manifest["updated_at"] = datetime.now(timezone.utc).isoformat()
                cls._cleanup_staged_files(repo_root_path, transaction_id)
                MultiFileTransactionEngine.save_manifest(repo_root_path, manifest)
                MultiFileTransactionEngine._append_journal(
                    repo_root_path, transaction_id, "TXN_RECOVERED_COMMITTED", {"all_files_matched_post_hash": True}
                )
                MultiFileTransactionEngine._sync_db_transaction(db, transaction_id, manifest, repo_root_path)
                RepositoryLockManager.release_lock(project_id, repo_root_path, transaction_id, db=db, force=True)
                return {
                    "transaction_id": transaction_id,
                    "project_id": project_id,
                    "status": TransactionState.COMMITTED.value,
                    "action_taken": "CONFIRMED_COMMITTED",
                    "message": "Multi-source evidence confirms transaction committed.",
                }
            elif current_manifest_state == TransactionState.APPLYING.value and (not db_txn or db_txn.state == TransactionState.APPLYING.value):
                # When crashed at the tail end of swap loop right before manifest commit: confirm committed
                manifest["state"] = TransactionState.COMMITTED.value
                manifest["updated_at"] = datetime.now(timezone.utc).isoformat()
                cls._cleanup_staged_files(repo_root_path, transaction_id)
                MultiFileTransactionEngine.save_manifest(repo_root_path, manifest)
                MultiFileTransactionEngine._append_journal(
                    repo_root_path, transaction_id, "TXN_RECOVERED_COMMITTED", {"all_files_matched_post_hash": True}
                )
                MultiFileTransactionEngine._sync_db_transaction(db, transaction_id, manifest, repo_root_path)
                RepositoryLockManager.release_lock(project_id, repo_root_path, transaction_id, db=db, force=True)
                return {
                    "transaction_id": transaction_id,
                    "project_id": project_id,
                    "status": TransactionState.COMMITTED.value,
                    "action_taken": "CONFIRMED_COMMITTED",
                    "message": "All files verified to match target post-patch state. Transaction committed.",
                }
            else:
                # All files match post_hash but journal never reached TXN_COMMITTED
                manifest["state"] = TransactionState.MANUAL_RECONCILIATION_REQUIRED.value
                manifest["error_message"] = (
                    "Recovery halted: Files match post-hash but post-verification/commit journal proof is missing."
                )
                MultiFileTransactionEngine.save_manifest(repo_root_path, manifest)
                MultiFileTransactionEngine._sync_db_transaction(db, transaction_id, manifest, repo_root_path)
                return {
                    "transaction_id": transaction_id,
                    "project_id": project_id,
                    "status": TransactionState.MANUAL_RECONCILIATION_REQUIRED.value,
                    "action_taken": "FLAGGED_MANUAL_RECONCILIATION",
                    "message": "Files swapped but post-verification evidence incomplete. Manual review required.",
                }

        # Scenario 1 & 2: All files match pre_hash (STAGED, PREPARED, or APPLYING/write-skew crash before first swap)
        if len(unswapped_files) == len(files):
            cls._cleanup_staged_files(repo_root_path, transaction_id)
            final_st = TransactionState.FAILED.value if current_manifest_state in (TransactionState.PREPARED.value, TransactionState.STAGED.value) else TransactionState.ROLLED_BACK.value
            action = "CLEANED_STAGED_FILES" if current_manifest_state in (TransactionState.PREPARED.value, TransactionState.STAGED.value) else "CONFIRMED_BASELINE"
            manifest["state"] = final_st
            manifest["updated_at"] = datetime.now(timezone.utc).isoformat()
            MultiFileTransactionEngine.save_manifest(repo_root_path, manifest)
            MultiFileTransactionEngine._append_journal(
                repo_root_path, transaction_id, "TXN_RECOVERED_UNMODIFIED", {"all_files_matched_pre_hash": True}
            )
            MultiFileTransactionEngine._sync_db_transaction(db, transaction_id, manifest, repo_root_path)
            RepositoryLockManager.release_lock(project_id, repo_root_path, transaction_id, db=db, force=True)
            return {
                "transaction_id": transaction_id,
                "project_id": project_id,
                "status": final_st,
                "action_taken": action,
                "message": "All files verified at clean pre-patch baseline.",
            }

        # Scenario 3 & 6: Partial swap / mid-rollback -> Safely roll back swapped files using 12-step protocol
        # Ensure repository lock is held during recovery mutations
        lock_held_internally = False
        lock_info = RepositoryLockManager.inspect_lock(project_id, repo_root_path, db=db)
        if not lock_info.get("is_locked") or lock_info.get("transaction_id") != transaction_id:
            try:
                RepositoryLockManager.acquire_lock(
                    project_id=project_id,
                    repo_path=repo_root_path,
                    transaction_id=transaction_id,
                    acquired_by="crash_recovery_engine",
                    db=db,
                    lease_seconds=60,
                )
                lock_held_internally = True
            except Exception as le:
                logger.warning("Could not acquire lock for crash recovery: %s", le)

        restored = []
        rb_errors = []
        target_restore_files = files if force else swapped_files
        try:
            for f_info in target_restore_files:
                try:
                    MultiFileTransactionEngine._crash_safe_restore_file(
                        repo_root=repo_root_path,
                        transaction_id=transaction_id,
                        file_info=f_info,
                        session=db,
                        project_id=project_id,
                        allow_conflict_override=force,
                    )
                    restored.append(f_info["rel_path"])
                except Exception as e:
                    rb_errors.append(f"{f_info['rel_path']}: {e}")
        finally:
            if lock_held_internally:
                RepositoryLockManager.release_lock(project_id, repo_root_path, transaction_id, db=db, force=True)

        if rb_errors:
            manifest["state"] = TransactionState.MANUAL_RECONCILIATION_REQUIRED.value
            manifest["error_message"] = f"Recovery rollback failed: {'; '.join(rb_errors)}"
            MultiFileTransactionEngine.save_manifest(repo_root_path, manifest)
            MultiFileTransactionEngine._sync_db_transaction(db, transaction_id, manifest, repo_root_path)
            RepositoryLockManager.release_lock(project_id, repo_root_path, transaction_id, db=db, force=True)
            return {
                "transaction_id": transaction_id,
                "project_id": project_id,
                "status": TransactionState.MANUAL_RECONCILIATION_REQUIRED.value,
                "action_taken": "FLAGGED_MANUAL_RECONCILIATION",
                "message": f"Partial swap recovery failed during restore: {'; '.join(rb_errors)}",
            }

        cls._cleanup_staged_files(repo_root_path, transaction_id)
        manifest["state"] = TransactionState.ROLLED_BACK.value
        manifest["updated_at"] = datetime.now(timezone.utc).isoformat()
        MultiFileTransactionEngine.save_manifest(repo_root_path, manifest)
        MultiFileTransactionEngine._append_journal(
            repo_root_path, transaction_id, "TXN_RECOVERED_ROLLED_BACK", {"restored_files": restored}
        )
        MultiFileTransactionEngine._sync_db_transaction(db, transaction_id, manifest, repo_root_path)
        RepositoryLockManager.release_lock(project_id, repo_root_path, transaction_id, db=db, force=True)
        return {
            "transaction_id": transaction_id,
            "project_id": project_id,
            "status": TransactionState.ROLLED_BACK.value,
            "action_taken": "ROLLED_BACK_PARTIAL_SWAPS",
            "restored_files": restored,
            "message": f"Safely restored {len(restored)} partially swapped files to clean pre-transaction baseline.",
        }

    @classmethod
    def _cleanup_staged_files(cls, repo_root: Path, transaction_id: str) -> None:
        txn_dir = repo_root / ".apex_backup" / "transactions" / transaction_id
        staged_dir = txn_dir / "staged"
        if staged_dir.is_dir():
            try:
                shutil.rmtree(staged_dir)
            except Exception as e:
                logger.warning("Failed to remove staged dir %s: %s", staged_dir, e)

    @classmethod
    def scan_and_recover_project(
        cls,
        project_id: int,
        repo_root: Path | str,
        db: Session | None = None,
    ) -> dict[str, Any]:
        """Scans project repository and database for dangling locks and incomplete transactions."""
        repo_root_path = Path(repo_root).resolve()
        recovered = []
        reconciled = []
        errors = []

        # Check repository lock status
        lock_status = RepositoryLockManager.inspect_lock(project_id, repo_root_path, db=db)
        if lock_status.get("is_stale"):
            broken, msg = RepositoryLockManager.break_stale_lock(project_id, repo_root_path, force=True, db=db)
            if broken:
                recovered.append(f"Broken stale lock held by transaction {lock_status.get('transaction_id')}")

        # Scan transactions directory
        txn_base = repo_root_path / ".apex_backup" / "transactions"
        if txn_base.is_dir():
            for txn_dir in txn_base.iterdir():
                if txn_dir.is_dir():
                    txn_id = txn_dir.name
                    try:
                        res = cls.recover_transaction(
                            project_id=project_id,
                            repo_root=repo_root_path,
                            transaction_id=txn_id,
                            db=db,
                        )
                        reconciled.append(res)
                    except Exception as e:
                        errors.append(f"Failed to recover transaction {txn_id}: {e}")

        return {
            "project_id": project_id,
            "locks_recovered": recovered,
            "transactions_reconciled": reconciled,
            "errors": errors,
            "scanned_at": datetime.now(timezone.utc).isoformat(),
        }

    @classmethod
    def _cleanup_staged_files(cls, repo_root: Path, transaction_id: str) -> None:
        txn_dir = repo_root / ".apex_backup" / "transactions" / transaction_id
        staged_dir = txn_dir / "staged"
        if staged_dir.is_dir():
            try:
                shutil.rmtree(staged_dir)
            except Exception as e:
                logger.warning("Failed to remove staged dir %s: %s", staged_dir, e)

    @classmethod
    def scan_and_recover_project(
        cls,
        project_id: int,
        repo_root: Path | str,
        db: Session | None = None,
    ) -> dict[str, Any]:
        """Scans project repository and database for dangling locks and incomplete transactions."""
        repo_root_path = Path(repo_root).resolve()
        recovered = []
        conflicts = []

        # 1. Break stale locks if process dead or expired
        stale_broken = False
        lock_info = RepositoryLockManager.inspect_lock(project_id, repo_root_path, db=db)
        if lock_info.get("is_stale"):
            RepositoryLockManager.break_stale_lock(project_id, repo_root_path, db=db, force=True)
            stale_broken = True

        # 2. Check disk transactions
        txns_dir = repo_root_path / ".apex_backup" / "transactions"
        txn_ids = set()
        if txns_dir.is_dir():
            for child in txns_dir.iterdir():
                if child.is_dir() and (child / "manifest.json").is_file():
                    txn_ids.add(child.name)

        # 3. Check DB transactions
        if db is not None:
            try:
                from app.models.entities import RemediationTransaction
                db_txns = db.query(RemediationTransaction).filter(
                    RemediationTransaction.project_id == project_id,
                    RemediationTransaction.state.in_([
                        TransactionState.PREPARED.value,
                        TransactionState.STAGED.value,
                        TransactionState.APPLYING.value,
                        TransactionState.PARTIALLY_APPLIED.value,
                        TransactionState.ROLLING_BACK.value,
                    ])
                ).all()
                for dt in db_txns:
                    txn_ids.add(dt.transaction_id)
            except Exception as e:
                logger.error("DB error fetching transactions for project %s: %s", project_id, e)

        for txn_id in sorted(txn_ids):
            manifest = MultiFileTransactionEngine.load_manifest(repo_root_path, txn_id)
            if not manifest:
                continue
            state = manifest.get("state")
            if state in (
                TransactionState.PREPARED.value,
                TransactionState.STAGED.value,
                TransactionState.APPLYING.value,
                TransactionState.PARTIALLY_APPLIED.value,
                TransactionState.ROLLING_BACK.value,
            ):
                res = cls.recover_transaction(project_id, repo_root_path, txn_id, db=db)
                if res.get("status") == TransactionState.MANUAL_RECONCILIATION_REQUIRED.value:
                    conflicts.append(res)
                else:
                    recovered.append(res)

        return {
            "project_id": project_id,
            "stale_lock_cleared": stale_broken,
            "recovered_transactions_count": len(recovered),
            "recovered_transactions": recovered,
            "manual_reconciliation_needed": conflicts,
        }

    @classmethod
    def reconcile_on_startup(cls, db_session_factory: Any = None) -> list[dict[str, Any]]:
        """Invoked during application boot to discover and heal any interrupted transactions."""
        logger.info("APEX 2.0 Crash Recovery: starting boot-time repository scan.")
        results = []
        if db_session_factory is None:
            from app.db.session import SessionLocal
            db_session_factory = SessionLocal

        db = db_session_factory()
        try:
            from app.models.entities import ReviewedProject
            projects = db.query(ReviewedProject).filter(ReviewedProject.is_archived == False).all()
            for proj in projects:
                repo_path = Path(proj.repository_path)
                if repo_path.is_dir():
                    try:
                        res = cls.scan_and_recover_project(proj.id, repo_path, db=db)
                        if res["recovered_transactions_count"] > 0 or res["stale_lock_cleared"]:
                            logger.warning(
                                "Recovered project %s (%s): %s transactions reconciled, lock cleared=%s",
                                proj.id, proj.name, res["recovered_transactions_count"], res["stale_lock_cleared"],
                            )
                        results.append(res)
                    except Exception as err:
                        logger.error("Failed startup recovery for project %s: %s", proj.id, err)
        except Exception as e:
            logger.error("Startup reconciliation failed: %s", e)
        finally:
            db.close()

        logger.info("APEX 2.0 Crash Recovery: boot scan completed. Scanned %s projects.", len(results))
        return results
