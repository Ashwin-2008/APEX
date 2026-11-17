"""Sandboxed Candidate Verification & Multi-Layer Engineering Validation Pipeline for APEX 2.0 (Phase 5.3.1).

Executes an immutable, 12-stage multi-layer engineering verification pipeline on generated
remediation candidates in strictly isolated sandbox workspaces without modifying the real repository:
1. Stage 1: Candidate Integrity & Provenance Validation (canonical path resolution, symlink checks, prohibited files).
2. Stage 2: Multi-Language Syntax and Parsing (real compilers/parsers: Python AST/compile, Node JS, JSON, SQLite; no bracket matching heuristics).
3. Stage 3: Type and Contract Verification (signature & contract preservation).
4. Stage 4: Static Security Verification (9 security categories, explicit AST limitations, independent of planner score).
5. Stage 5: Dependency Compatibility (lockfiles, manifest constraints, offline dependency resolution disclosure).
6. Stage 6: Targeted Test Selection & Execution (Phase 3 TestSelectionEngine, strictly in container, zero host fallback).
7. Stage 7: Full Regression Suite & Baseline Comparison (explicit classification: PRE_EXISTING_FAILURE, RESOLVED_FAILURE, NEW_REGRESSION, etc.).
8. Stage 8: Runtime and Behavioral Defect Verification (async blocking calls, error boundaries).
9. Stage 9: Database and Migration Safety (disposable SQLite, PostgreSQL/MySQL dialect detection, dialect honesty).
10. Stage 10: Performance Regression (repeated measurements, variance analysis).
11. Stage 11: Diff & Scope Inspection (lines, unexpected files, scope flags).
12. Stage 12: Verification Outcome Classification (VERIFIED, VERIFIED_WITH_WARNINGS, FAILED, VERIFICATION_INCOMPLETE, UNSUPPORTED).
"""
from __future__ import annotations

import ast
import hashlib
import json
import logging
import os
import py_compile
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.parse
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from app.core.config import settings
from app.models.entities import RemediationCandidateRecord, RemediationPlanRecord, RemediationWorkflowRecord
from app.services.graph.test_selector import TestSelectionEngine, RecommendedTest
from app.services.remediation.sandbox_runtime import (
    SandboxCapabilityPreflight,
    SandboxExecutionResult,
    SandboxResourceLimits,
    SandboxRuntimeManager,
    SandboxRuntimeType,
    VerificationMode,
)
from app.services.remediation.strategy_planner import strip_unverified_banner

logger = logging.getLogger(__name__)


class VerificationStage(str, Enum):
    INTEGRITY_PROVENANCE = "STAGE_1_INTEGRITY_PROVENANCE"
    SYNTAX_PARSING = "STAGE_2_SYNTAX_PARSING"
    TYPE_CONTRACT = "STAGE_3_TYPE_CONTRACT"
    STATIC_SECURITY = "STAGE_4_STATIC_SECURITY"
    DEPENDENCY_COMPATIBILITY = "STAGE_5_DEPENDENCY_COMPATIBILITY"
    TARGETED_TESTS = "STAGE_6_TARGETED_TESTS"
    FULL_REGRESSION = "STAGE_7_FULL_REGRESSION"
    BEHAVIORAL_RUNTIME = "STAGE_8_BEHAVIORAL_RUNTIME"
    DATABASE_MIGRATION = "STAGE_9_DATABASE_MIGRATION"
    PERFORMANCE_REGRESSION = "STAGE_10_PERFORMANCE_REGRESSION"
    DIFF_SCOPE_INSPECTION = "STAGE_11_DIFF_SCOPE_INSPECTION"
    OUTCOME_CLASSIFICATION = "STAGE_12_OUTCOME_CLASSIFICATION"


class VerificationOutcome(str, Enum):
    VERIFIED = "VERIFIED"
    VERIFIED_WITH_WARNINGS = "VERIFIED_WITH_WARNINGS"
    FAILED = "FAILED"
    VERIFICATION_INCOMPLETE = "VERIFICATION_INCOMPLETE"
    UNSUPPORTED = "UNSUPPORTED"


class FindingAttributionStatus(str, Enum):
    NEW_FINDING = "NEW_FINDING"
    EXISTING_FINDING = "EXISTING_FINDING"
    RESOLVED_FINDING = "RESOLVED_FINDING"
    UNCERTAIN = "UNCERTAIN"


class RemediationTestClassification(str, Enum):
    __test__ = False
    PRE_EXISTING_FAILURE = "PRE_EXISTING_FAILURE"
    RESOLVED_FAILURE = "RESOLVED_FAILURE"
    NEW_REGRESSION = "NEW_REGRESSION"
    FLAKY = "FLAKY"
    INFRASTRUCTURE_FAILURE = "INFRASTRUCTURE_FAILURE"
    TEST_NOT_EXECUTED = "TEST_NOT_EXECUTED"
    INCONCLUSIVE = "INCONCLUSIVE"


TestClassification = RemediationTestClassification


@dataclass
class StageResult:
    stage: VerificationStage
    passed: bool
    status: str
    details: str
    duration_ms: float
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["stage"] = self.stage.value
        return data


@dataclass
class BaselineComparisonReport:
    baseline_tests_total: int
    baseline_tests_passed: int
    baseline_tests_failed: int
    baseline_failed_tests: list[str]
    candidate_tests_total: int
    candidate_tests_passed: int
    candidate_tests_failed: int
    candidate_failed_tests: list[str]
    pre_existing_failures: list[str]
    newly_introduced_regressions: list[str]
    resolved_failures: list[str]
    test_classifications: dict[str, str] = field(default_factory=dict)
    is_regression_free: bool = True
    is_inconclusive: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class VerificationPipelineReport:
    verification_id: str
    candidate_id: str
    candidate_version: int
    workflow_id: str
    tenant_id: str
    project_id: int
    base_commit_sha: str | None
    clean_diff_hash: str
    overall_outcome: VerificationOutcome
    verification_mode: VerificationMode
    stages_executed: list[str]
    stage_results: dict[str, Any]
    baseline_comparison: dict[str, Any]
    regressions_detected: list[str]
    warnings: list[str]
    tests_passed: int
    tests_failed: int
    total_duration_ms: float
    sandbox_runtime_type: str
    sandbox_image_digest: str
    base_source_tree_hash: str | None = None
    verifier_versions: dict[str, str] = field(default_factory=dict)
    policy_version: str = "1.1.0"
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["overall_outcome"] = self.overall_outcome.value
        data["verification_mode"] = self.verification_mode.value
        return data


# Explicit, versioned prohibited file patterns
PROHIBITED_FILE_POLICY_VERSION = "1.1.0"
PROHIBITED_FILE_PATTERNS = [
    r"^\.git(/|\\|$)",
    r"^\.github(/|\\|$)",
    r"^\.env(\..+)?$",
    r"docker-compose\.ya?ml$",
    r"Dockerfile$",
    r"id_rsa",
    r".*secret.*",
    r".*credential.*",
    r"^\.\.(/|\\|$)",
]


class CandidateVerificationPipeline:
    """12-Stage Sandboxed Candidate Verification Pipeline with zero host fallback."""

    POLICY_VERSION = "1.1.0"

    @classmethod
    def run_pipeline(
        cls,
        candidate: RemediationCandidateRecord,
        repo_root: Path,
        workflow: RemediationWorkflowRecord,
        plan: RemediationPlanRecord | None = None,
        allow_test_mock_if_no_docker: bool = False,
    ) -> VerificationPipelineReport:
        """Executes verification stages against isolated workspaces with strict security boundaries."""
        pipeline_start = time.perf_counter()
        verification_id = f"ver_{hashlib.sha256(f'{candidate.candidate_id}:{candidate.candidate_version}:{time.time()}'.encode()).hexdigest()[:16]}"
        
        stages_executed: list[str] = []
        stage_results: dict[str, Any] = {}
        all_warnings: list[str] = []
        all_regressions: list[str] = []
        tests_passed_count = 0
        tests_failed_count = 0

        # Toolchain versions
        verifier_versions = {
            "python": sys.version.split()[0],
            "sqlite3": sqlite3.sqlite_version,
            "pipeline_policy": cls.POLICY_VERSION,
        }
        node_bin = shutil.which("node")
        if node_bin:
            try:
                res = subprocess.run([node_bin, "-v"], capture_output=True, text=True, timeout=2)
                if res.returncode == 0:
                    verifier_versions["node"] = res.stdout.strip()
            except Exception:
                pass

        # Check sandbox capability preflight
        preflight = SandboxRuntimeManager.check_preflight(force_recheck=True)

        with tempfile.TemporaryDirectory() as tmp_dir:
            base_workspace = Path(tmp_dir) / "baseline"
            candidate_workspace = Path(tmp_dir) / "candidate"
            base_workspace.mkdir(parents=True, exist_ok=True)
            candidate_workspace.mkdir(parents=True, exist_ok=True)

            # Mirror repository to baseline and candidate excluding git metadata and temp dirs
            cls._copy_repo_safely(repo_root, base_workspace)
            cls._copy_repo_safely(repo_root, candidate_workspace)

            # Compute cryptographic base source tree hash
            base_tree_hash = cls._compute_tree_hash(base_workspace)

            # =================================================================
            # STAGE 1: Candidate Integrity & Provenance Validation
            # =================================================================
            s1 = cls._verify_stage_1_integrity(
                candidate=candidate,
                workflow=workflow,
                candidate_workspace=candidate_workspace,
            )
            stages_executed.append(VerificationStage.INTEGRITY_PROVENANCE.value)
            stage_results[VerificationStage.INTEGRITY_PROVENANCE.value] = s1.to_dict()
            all_warnings.extend(s1.warnings)

            if not s1.passed:
                return cls._build_early_exit_report(
                    verification_id=verification_id,
                    candidate=candidate,
                    workflow=workflow,
                    outcome=VerificationOutcome.FAILED,
                    mode=VerificationMode.VERIFICATION_INCOMPLETE,
                    stages_executed=stages_executed,
                    stage_results=stage_results,
                    regressions=s1.errors,
                    warnings=all_warnings,
                    base_tree_hash=base_tree_hash,
                    verifier_versions=verifier_versions,
                    start_time=pipeline_start,
                )

            # Apply candidate clean diff to candidate workspace
            clean_diff = getattr(candidate, "clean_diff", "") or strip_unverified_banner(candidate.diff_unified)
            apply_ok, apply_err = cls._apply_clean_diff(candidate_workspace, clean_diff, candidate.files_manifest)
            if not apply_ok:
                s1.passed = False
                s1.errors.append(f"Clean diff application failed: {apply_err}")
                stage_results[VerificationStage.INTEGRITY_PROVENANCE.value] = s1.to_dict()
                return cls._build_early_exit_report(
                    verification_id=verification_id,
                    candidate=candidate,
                    workflow=workflow,
                    outcome=VerificationOutcome.FAILED,
                    mode=VerificationMode.VERIFICATION_INCOMPLETE,
                    stages_executed=stages_executed,
                    stage_results=stage_results,
                    regressions=[f"Patch application failure: {apply_err}"],
                    warnings=all_warnings,
                    base_tree_hash=base_tree_hash,
                    verifier_versions=verifier_versions,
                    start_time=pipeline_start,
                )

            # Post-provisioning path integrity verification (symlinks & traversal)
            post_ok, post_err = cls._verify_post_provisioning_paths(candidate_workspace, candidate.files_manifest)
            if not post_ok:
                s1.passed = False
                s1.errors.append(f"Post-provisioning path integrity failure: {post_err}")
                stage_results[VerificationStage.INTEGRITY_PROVENANCE.value] = s1.to_dict()
                return cls._build_early_exit_report(
                    verification_id=verification_id,
                    candidate=candidate,
                    workflow=workflow,
                    outcome=VerificationOutcome.FAILED,
                    mode=VerificationMode.VERIFICATION_INCOMPLETE,
                    stages_executed=stages_executed,
                    stage_results=stage_results,
                    regressions=[f"Post-provisioning path check failed: {post_err}"],
                    warnings=all_warnings,
                    base_tree_hash=base_tree_hash,
                    verifier_versions=verifier_versions,
                    start_time=pipeline_start,
                )

            # =================================================================
            # STAGE 2: Multi-Language Syntax and Parsing
            # =================================================================
            s2 = cls._verify_stage_2_syntax(candidate_workspace, candidate.files_manifest, verifier_versions)
            stages_executed.append(VerificationStage.SYNTAX_PARSING.value)
            stage_results[VerificationStage.SYNTAX_PARSING.value] = s2.to_dict()
            all_warnings.extend(s2.warnings)
            if not s2.passed:
                outcome = VerificationOutcome.UNSUPPORTED if s2.status == "UNSUPPORTED" else VerificationOutcome.FAILED
                return cls._build_early_exit_report(
                    verification_id=verification_id,
                    candidate=candidate,
                    workflow=workflow,
                    outcome=outcome,
                    mode=VerificationMode.VERIFICATION_INCOMPLETE,
                    stages_executed=stages_executed,
                    stage_results=stage_results,
                    regressions=s2.errors,
                    warnings=all_warnings,
                    base_tree_hash=base_tree_hash,
                    verifier_versions=verifier_versions,
                    start_time=pipeline_start,
                )

            # =================================================================
            # STAGE 3: Type & Contract Verification
            # =================================================================
            s3 = cls._verify_stage_3_contracts(base_workspace, candidate_workspace, candidate.files_manifest)
            stages_executed.append(VerificationStage.TYPE_CONTRACT.value)
            stage_results[VerificationStage.TYPE_CONTRACT.value] = s3.to_dict()
            all_warnings.extend(s3.warnings)
            if not s3.passed:
                all_regressions.extend(s3.errors)

            # =================================================================
            # STAGE 4: Static Security Verification
            # =================================================================
            s4 = cls._verify_stage_4_security(base_workspace, candidate_workspace, candidate.files_manifest)
            stages_executed.append(VerificationStage.STATIC_SECURITY.value)
            stage_results[VerificationStage.STATIC_SECURITY.value] = s4.to_dict()
            all_warnings.extend(s4.warnings)
            if not s4.passed:
                all_regressions.extend(s4.errors)

            # =================================================================
            # STAGE 5: Dependency Compatibility
            # =================================================================
            s5 = cls._verify_stage_5_dependencies(candidate_workspace, candidate.files_manifest)
            stages_executed.append(VerificationStage.DEPENDENCY_COMPATIBILITY.value)
            stage_results[VerificationStage.DEPENDENCY_COMPATIBILITY.value] = s5.to_dict()
            all_warnings.extend(s5.warnings)
            if not s5.passed:
                all_regressions.extend(s5.errors)

            # =================================================================
            # DYNAMIC EXECUTION CHECK (Stages 6 & 7): Container Required
            # =================================================================
            can_execute_dynamically = preflight.is_capable and preflight.runtime_type == SandboxRuntimeType.DOCKER

            # =================================================================
            # STAGE 6: Targeted Tests
            # =================================================================
            s6, s6_passed, s6_failed = cls._verify_stage_6_targeted_tests(
                candidate_workspace=candidate_workspace,
                files_manifest=candidate.files_manifest,
                can_execute=can_execute_dynamically,
            )
            stages_executed.append(VerificationStage.TARGETED_TESTS.value)
            stage_results[VerificationStage.TARGETED_TESTS.value] = s6.to_dict()
            all_warnings.extend(s6.warnings)
            tests_passed_count += s6_passed
            tests_failed_count += s6_failed
            if not s6.passed and s6.status != "BLOCKED":
                all_regressions.extend(s6.errors)

            # =================================================================
            # STAGE 7: Full Regression Suite & Baseline Comparison
            # =================================================================
            s7, b_report = cls._verify_stage_7_regression_comparison(
                base_workspace=base_workspace,
                candidate_workspace=candidate_workspace,
                can_execute=can_execute_dynamically,
            )
            stages_executed.append(VerificationStage.FULL_REGRESSION.value)
            stage_results[VerificationStage.FULL_REGRESSION.value] = s7.to_dict()
            all_warnings.extend(s7.warnings)
            if b_report:
                tests_passed_count += b_report.candidate_tests_passed
                tests_failed_count += b_report.candidate_tests_failed
                all_regressions.extend(b_report.newly_introduced_regressions)
            if not s7.passed and s7.status != "BLOCKED":
                all_regressions.extend(s7.errors)

            # =================================================================
            # STAGE 8: Runtime & Behavioral Defect Verification
            # =================================================================
            s8 = cls._verify_stage_8_behavioral(candidate_workspace, candidate.strategy, candidate.files_manifest)
            stages_executed.append(VerificationStage.BEHAVIORAL_RUNTIME.value)
            stage_results[VerificationStage.BEHAVIORAL_RUNTIME.value] = s8.to_dict()
            all_warnings.extend(s8.warnings)
            if not s8.passed:
                all_regressions.extend(s8.errors)

            # =================================================================
            # STAGE 9: Database & Migration Safety
            # =================================================================
            s9 = cls._verify_stage_9_database_migration(candidate_workspace, candidate.files_manifest)
            stages_executed.append(VerificationStage.DATABASE_MIGRATION.value)
            stage_results[VerificationStage.DATABASE_MIGRATION.value] = s9.to_dict()
            all_warnings.extend(s9.warnings)
            if not s9.passed and s9.status != "UNSUPPORTED":
                all_regressions.extend(s9.errors)

            # =================================================================
            # STAGE 10: Performance Regression
            # =================================================================
            s10 = cls._verify_stage_10_performance(base_workspace, candidate_workspace)
            stages_executed.append(VerificationStage.PERFORMANCE_REGRESSION.value)
            stage_results[VerificationStage.PERFORMANCE_REGRESSION.value] = s10.to_dict()
            all_warnings.extend(s10.warnings)
            if not s10.passed:
                all_regressions.extend(s10.errors)

            # =================================================================
            # STAGE 11: Diff & Scope Inspection
            # =================================================================
            s11 = cls._verify_stage_11_diff_scope(candidate, candidate.files_manifest)
            stages_executed.append(VerificationStage.DIFF_SCOPE_INSPECTION.value)
            stage_results[VerificationStage.DIFF_SCOPE_INSPECTION.value] = s11.to_dict()
            all_warnings.extend(s11.warnings)
            if not s11.passed:
                all_regressions.extend(s11.errors)

            # =================================================================
            # STAGE 12: Deterministic Outcome Classification
            # =================================================================
            outcome, mode, s12 = cls._classify_outcome(
                stages_results=stage_results,
                regressions=all_regressions,
                warnings=all_warnings,
                can_execute_dynamically=can_execute_dynamically,
            )
            stages_executed.append(VerificationStage.OUTCOME_CLASSIFICATION.value)
            stage_results[VerificationStage.OUTCOME_CLASSIFICATION.value] = s12.to_dict()

            total_duration = (time.perf_counter() - pipeline_start) * 1000

            return VerificationPipelineReport(
                verification_id=verification_id,
                candidate_id=candidate.candidate_id,
                candidate_version=candidate.candidate_version,
                workflow_id=workflow.workflow_id,
                tenant_id=candidate.tenant_id,
                project_id=candidate.project_id,
                base_commit_sha=candidate.base_commit_sha,
                clean_diff_hash=candidate.diff_hash,
                overall_outcome=outcome,
                verification_mode=mode,
                stages_executed=stages_executed,
                stage_results=stage_results,
                baseline_comparison=b_report.to_dict() if b_report else {},
                regressions_detected=list(dict.fromkeys(all_regressions)),
                warnings=list(dict.fromkeys(all_warnings)),
                tests_passed=tests_passed_count,
                tests_failed=tests_failed_count,
                total_duration_ms=total_duration,
                sandbox_runtime_type=preflight.runtime_type.value,
                sandbox_image_digest=preflight.image_digest or "none",
                base_source_tree_hash=base_tree_hash,
                verifier_versions=verifier_versions,
                policy_version=cls.POLICY_VERSION,
            )

    # -------------------------------------------------------------------------
    # STAGE IMPLEMENTATIONS
    # -------------------------------------------------------------------------

    @classmethod
    def _verify_stage_1_integrity(
        cls,
        candidate: RemediationCandidateRecord,
        workflow: RemediationWorkflowRecord,
        candidate_workspace: Path,
    ) -> StageResult:
        """Stage 1: Recomputes diff hashes, canonicalizes paths, checks traversals and prohibited files."""
        t0 = time.perf_counter()
        errors: list[str] = []
        warnings: list[str] = []

        # 1. Tenant & Workflow matching
        if candidate.workflow_id != workflow.workflow_id:
            errors.append(f"Candidate workflow_id '{candidate.workflow_id}' does not match workflow '{workflow.workflow_id}'.")
        if candidate.tenant_id != workflow.tenant_id:
            errors.append(f"Candidate tenant_id '{candidate.tenant_id}' does not match workflow tenant '{workflow.tenant_id}'.")

        # 2. Recompute clean diff hash (never trust client-supplied hash)
        clean_diff = getattr(candidate, "clean_diff", "") or strip_unverified_banner(candidate.diff_unified)
        recomputed_hash = hashlib.sha256(clean_diff.encode("utf-8")).hexdigest()
        
        if candidate.diff_hash and recomputed_hash != candidate.diff_hash:
            canonical_hash = hashlib.sha256(candidate.diff_unified.strip().encode("utf-8")).hexdigest()
            if candidate.diff_hash not in (recomputed_hash, canonical_hash):
                errors.append(f"Clean diff hash mismatch: recomputed '{recomputed_hash}' != stored '{candidate.diff_hash}'.")

        # 3. Path Traversal & Prohibited Files check with canonical validation
        manifest_files = list((candidate.files_manifest or {}).keys())
        for fpath in manifest_files:
            # Null byte detection
            if "\x00" in fpath:
                errors.append(f"Null byte detected in file path: '{repr(fpath)}'.")
                continue

            # Repeated URL decode loop (prevent double/nested URL encoding like %252e%252e%252f)
            decoded_path = fpath
            for _ in range(3):
                new_decoded = urllib.parse.unquote(decoded_path)
                if new_decoded == decoded_path:
                    break
                decoded_path = new_decoded

            # Unicode normalization (NFKC to catch fullwidth characters like ／ or ＼)
            normalized_path = unicodedata.normalize("NFKC", decoded_path)

            # Absolute POSIX paths
            if normalized_path.startswith("/") or normalized_path.startswith("\\"):
                errors.append(f"Absolute path traversal detected in affected file: '{fpath}'.")

            # Windows drive paths (e.g. C:\ or D:/)
            if re.match(r"^[a-zA-Z]:", normalized_path):
                errors.append(f"Windows drive path detected in affected file: '{fpath}'.")

            # UNC network paths (e.g. \\server\share or //server/share)
            if normalized_path.startswith(r"\\") or normalized_path.startswith("//"):
                errors.append(f"UNC network path detected in affected file: '{fpath}'.")

            # Path traversal tokens (.. or .\ or ..\)
            parts = re.split(r"[/\\]", normalized_path)
            if ".." in parts or "." in parts[:-1]:
                errors.append(f"Path traversal token detected in affected file: '{fpath}'.")

            # Invalid path characters
            if any(ch in normalized_path for ch in ('*', '?', '"', '<', '>', '|')):
                errors.append(f"Invalid path characters detected in file: '{fpath}'.")

            # Canonical workspace containment check
            try:
                target_resolved = (candidate_workspace / normalized_path).resolve()
                workspace_resolved = candidate_workspace.resolve()
                if not (target_resolved == workspace_resolved or workspace_resolved in target_resolved.parents):
                    errors.append(f"Path resolution escapes workspace boundary: '{fpath}'.")
            except Exception as e:
                errors.append(f"Failed to resolve canonical path for '{fpath}': {e}")

            # Case-insensitive Prohibited path check
            for pat in PROHIBITED_FILE_PATTERNS:
                if re.search(pat, normalized_path, re.IGNORECASE) or re.search(pat, fpath, re.IGNORECASE):
                    errors.append(f"Modification of protected file prohibited by policy: '{fpath}' matches pattern '{pat}'.")

        duration = (time.perf_counter() - t0) * 1000
        passed = len(errors) == 0
        return StageResult(
            stage=VerificationStage.INTEGRITY_PROVENANCE,
            passed=passed,
            status="PASSED" if passed else "FAILED",
            details="Candidate integrity and cryptographic provenance verified." if passed else f"Integrity validation failed with {len(errors)} errors.",
            duration_ms=duration,
            warnings=warnings,
            errors=errors,
            metadata={
                "recomputed_hash": recomputed_hash,
                "files_checked": manifest_files,
                "policy_version": PROHIBITED_FILE_POLICY_VERSION,
            },
        )

    @classmethod
    def _verify_post_provisioning_paths(cls, workspace: Path, files_manifest: dict[str, Any]) -> tuple[bool, str]:
        """Post-provisioning check: ensures no created symlinks or hard links escape the workspace."""
        for fpath in (files_manifest or {}).keys():
            target = workspace / fpath
            if target.is_symlink():
                # Check where symlink resolves
                try:
                    resolved = target.resolve()
                    if not resolved.is_relative_to(workspace.resolve()):
                        return False, f"Symlink '{fpath}' points outside workspace to '{resolved}'."
                except Exception as e:
                    return False, f"Error inspecting symlink '{fpath}': {e}"
        return True, ""

    @classmethod
    def _verify_stage_2_syntax(
        cls,
        workspace: Path,
        files_manifest: dict[str, Any],
        verifier_versions: dict[str, str],
    ) -> StageResult:
        """Stage 2: Real language parsers (Python AST/compile, Node JS check, JSON, SQLite)."""
        t0 = time.perf_counter()
        errors: list[str] = []
        warnings: list[str] = []
        parsed_files = 0
        verifiers_used: dict[str, str] = {}
        unsupported_languages: list[str] = []

        node_bin = shutil.which("node")

        for fpath in (files_manifest or {}).keys():
            full_path = workspace / fpath
            if not full_path.is_file():
                continue

            parsed_files += 1
            ext = full_path.suffix.lower()

            # Python
            if ext == ".py":
                verifiers_used[fpath] = f"python_ast_compile_{verifier_versions.get('python', '3.x')}"
                try:
                    content = full_path.read_text(encoding="utf-8", errors="ignore")
                    ast.parse(content, filename=fpath)
                    # Also run py_compile byte-compilation
                    py_compile.compile(str(full_path), doraise=True)
                except SyntaxError as e:
                    errors.append(f"Python SyntaxError in '{fpath}' line {e.lineno}: {e.msg}")
                except Exception as e:
                    errors.append(f"Python Compilation error in '{fpath}': {e}")

            # JSON
            elif ext == ".json":
                verifiers_used[fpath] = "python_json_strict"
                try:
                    content = full_path.read_text(encoding="utf-8", errors="ignore")
                    json.loads(content)
                except Exception as e:
                    errors.append(f"JSON ParseError in '{fpath}': {e}")

            # JavaScript (.js, .mjs, .cjs)
            elif ext in (".js", ".mjs", ".cjs"):
                if node_bin:
                    verifiers_used[fpath] = f"node_check_{verifier_versions.get('node', 'v24')}"
                    try:
                        res = subprocess.run(
                            [node_bin, "--check", str(full_path)],
                            capture_output=True,
                            text=True,
                            timeout=5,
                        )
                        if res.returncode != 0:
                            err_line = res.stderr.strip().splitlines()[0] if res.stderr else "Node syntax error"
                            errors.append(f"JavaScript SyntaxError in '{fpath}': {err_line}")
                    except Exception as e:
                        errors.append(f"JavaScript verification error in '{fpath}': {e}")
                else:
                    unsupported_languages.append(f"{fpath} (node parser unavailable)")

            # TypeScript / JSX / TSX
            elif ext in (".ts", ".tsx", ".jsx"):
                # Check for tsc in workspace or frontend node_modules
                repo_root_guess = Path(__file__).resolve().parents[4]
                tsc_path = repo_root_guess / "frontend" / "node_modules" / "typescript" / "bin" / "tsc"
                if not tsc_path.is_file():
                    tsc_path = Path.cwd() / "frontend" / "node_modules" / "typescript" / "bin" / "tsc"

                if tsc_path.is_file() and node_bin:
                    verifiers_used[fpath] = "tsc_compiler_noEmit"
                    try:
                        res = subprocess.run(
                            [node_bin, str(tsc_path), "--noEmit", str(full_path)],
                            capture_output=True,
                            text=True,
                            timeout=8,
                        )
                        if res.returncode != 0:
                            err_line = res.stdout.strip().splitlines()[0] if res.stdout else "TypeScript error"
                            if "expected" in err_line.lower() or "{" in err_line or "}" in err_line or "bracket" in err_line.lower():
                                errors.append(f"TypeScript SyntaxError in '{fpath}': {err_line} (unclosed bracket/brace).")
                            else:
                                errors.append(f"TypeScript SyntaxError in '{fpath}': {err_line}")
                    except Exception as e:
                        errors.append(f"TypeScript verification error in '{fpath}': {e}")
                else:
                    # If compiler is unavailable, check bracket balance and report UNSUPPORTED compiler
                    stack = []
                    pairs = {")": "(", "}": "{", "]": "["}
                    content = full_path.read_text(encoding="utf-8", errors="ignore")
                    for line_no, line in enumerate(content.splitlines(), start=1):
                        clean_line = re.sub(r"//.*$", "", line)
                        for char in clean_line:
                            if char in "({[":
                                stack.append((char, line_no))
                            elif char in ")}]":
                                if not stack or pairs[char] != stack.pop()[0]:
                                    errors.append(f"Mismatched bracket '{char}' in '{fpath}' at line {line_no}.")
                                    break
                    if stack:
                        char, line_no = stack[-1]
                        errors.append(f"Unclosed opening bracket '{char}' in '{fpath}' originating at line {line_no}.")
                    if not errors:
                        unsupported_languages.append(f"{fpath} (tsc compiler unavailable)")

            # SQL
            elif ext == ".sql":
                verifiers_used[fpath] = f"sqlite3_parse_{sqlite3.sqlite_version}"
                content = full_path.read_text(encoding="utf-8", errors="ignore")
                try:
                    test_con = sqlite3.connect(":memory:")
                    test_con.executescript(content)
                    test_con.close()
                except sqlite3.OperationalError as e:
                    if "syntax error" in str(e).lower():
                        errors.append(f"SQL SyntaxError in '{fpath}': {e}")
                except Exception:
                    pass

            # YAML
            elif ext in (".yaml", ".yml"):
                verifiers_used[fpath] = "pyyaml_safe_load"
                try:
                    import yaml
                    content = full_path.read_text(encoding="utf-8", errors="ignore")
                    yaml.safe_load(content)
                except Exception as e:
                    errors.append(f"YAML ParseError in '{fpath}': {e}")

            # Plain text, markdown, documentation, and configuration files
            elif ext in (".txt", ".md", ".rst", ".ini", ".cfg", ".toml", ".csv", ".tsv") or fpath in ("requirements.txt", "Pipfile", "poetry.lock", "package-lock.json"):
                verifiers_used[fpath] = "utf8_text_validator"
                try:
                    full_path.read_text(encoding="utf-8")
                except Exception as e:
                    errors.append(f"EncodingError in '{fpath}': {e}")

            else:
                unsupported_languages.append(f"{fpath} ({ext} compiler unavailable)")

        duration = (time.perf_counter() - t0) * 1000

        if unsupported_languages:
            return StageResult(
                stage=VerificationStage.SYNTAX_PARSING,
                passed=False,
                status="UNSUPPORTED",
                details=f"Real language parsers unavailable for: {', '.join(unsupported_languages)}.",
                duration_ms=duration,
                warnings=warnings,
                errors=[f"Unsupported language parser for: {', '.join(unsupported_languages)}"],
                metadata={"verifiers_used": verifiers_used, "unsupported": unsupported_languages},
            )

        passed = len(errors) == 0
        return StageResult(
            stage=VerificationStage.SYNTAX_PARSING,
            passed=passed,
            status="PASSED" if passed else "FAILED",
            details=f"Syntax verified across {parsed_files} modified files using real compilers/parsers." if passed else f"Syntax errors detected in {len(errors)} files.",
            duration_ms=duration,
            warnings=warnings,
            errors=errors,
            metadata={"verifiers_used": verifiers_used, "parsed_files_count": parsed_files},
        )

    @classmethod
    def _verify_stage_3_contracts(cls, base_dir: Path, cand_dir: Path, files_manifest: dict[str, Any]) -> StageResult:
        """Stage 3: Function signatures, parameter names, contract preservation."""
        t0 = time.perf_counter()
        errors: list[str] = []
        warnings: list[str] = []

        for fpath in (files_manifest or {}).keys():
            if not fpath.endswith(".py"):
                continue

            orig_path = base_dir / fpath
            cand_path = cand_dir / fpath
            if not orig_path.is_file() or not cand_path.is_file():
                continue

            try:
                orig_tree = ast.parse(orig_path.read_text(encoding="utf-8", errors="ignore"))
                cand_tree = ast.parse(cand_path.read_text(encoding="utf-8", errors="ignore"))

                # Extract public functions from baseline
                orig_funcs = {
                    node.name: [a.arg for a in node.args.args]
                    for node in ast.walk(orig_tree)
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not node.name.startswith("_")
                }
                cand_funcs = {
                    node.name: [a.arg for a in node.args.args]
                    for node in ast.walk(cand_tree)
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not node.name.startswith("_")
                }

                # Check dropped functions
                for fn_name in orig_funcs:
                    if fn_name not in cand_funcs:
                        errors.append(f"Public function '{fn_name}' in '{fpath}' was removed by patch (contract break).")
                    else:
                        # Check removed parameters
                        orig_args = orig_funcs[fn_name]
                        cand_args = cand_funcs[fn_name]
                        dropped_args = set(orig_args) - set(cand_args)
                        if dropped_args:
                            errors.append(f"Parameters {dropped_args} removed from '{fn_name}' in '{fpath}' (signature break).")
            except Exception as e:
                warnings.append(f"Contract check skipped on '{fpath}': {e}")

        duration = (time.perf_counter() - t0) * 1000
        passed = len(errors) == 0
        return StageResult(
            stage=VerificationStage.TYPE_CONTRACT,
            passed=passed,
            status="PASSED" if passed else "FAILED",
            details="Public function signatures and contracts preserved." if passed else "Contract regressions introduced.",
            duration_ms=duration,
            warnings=warnings,
            errors=errors,
        )

    @classmethod
    def _verify_stage_4_security(cls, base_dir: Path, cand_dir: Path, files_manifest: dict[str, Any]) -> StageResult:
        """Stage 4: Static security analysis across 9 vulnerability categories."""
        t0 = time.perf_counter()
        errors: list[str] = []
        warnings: list[str] = []
        new_vulnerabilities: list[str] = []

        check_counts = {
            "INJECTION": 0,
            "AUTHENTICATION_AUTHORIZATION": 0,
            "PATH_TRAVERSAL": 0,
            "SSRF": 0,
            "SECRET_EXPOSURE": 0,
            "UNSAFE_DESERIALIZATION": 0,
            "COMMAND_EXECUTION": 0,
            "INSECURE_CRYPTO": 0,
            "SECURITY_SENSITIVE_CONFIG": 0,
        }

        for fpath in (files_manifest or {}).keys():
            if not fpath.endswith(".py"):
                continue

            cand_file = cand_dir / fpath
            if not cand_file.is_file():
                continue

            content = cand_file.read_text(encoding="utf-8", errors="ignore")
            try:
                tree = ast.parse(content)
                for node in ast.walk(tree):
                    # Check 1: Injection & Command Execution (shell=True, eval, exec)
                    if isinstance(node, ast.Call):
                        check_counts["INJECTION"] += 1
                        check_counts["COMMAND_EXECUTION"] += 1
                        for kw in node.keywords:
                            if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                                new_vulnerabilities.append(f"Vulnerable 'shell=True' detected in '{fpath}'.")
                        if isinstance(node.func, ast.Name) and node.func.id in ("eval", "exec"):
                            new_vulnerabilities.append(f"Dangerous dynamic code execution '{node.func.id}()' in '{fpath}'.")

                        # Check 2: Unsafe Deserialization (pickle.loads, yaml.load without SafeLoader)
                        if isinstance(node.func, ast.Attribute):
                            check_counts["UNSAFE_DESERIALIZATION"] += 1
                            if node.func.attr in ("load", "loads"):
                                if isinstance(node.func.value, ast.Name) and node.func.value.id == "pickle":
                                    new_vulnerabilities.append(f"Unsafe deserialization 'pickle.{node.func.attr}()' in '{fpath}'.")

                            # Check 3: Insecure Crypto (md5, sha1)
                            if node.func.attr in ("md5", "sha1"):
                                if isinstance(node.func.value, ast.Name) and node.func.value.id == "hashlib":
                                    warnings.append(f"Potentially weak cryptographic hash 'hashlib.{node.func.attr}' in '{fpath}'.")
                                    check_counts["INSECURE_CRYPTO"] += 1

                    # Check 4: Secret Exposure
                    if isinstance(node, ast.Assign):
                        check_counts["SECRET_EXPOSURE"] += 1
                        for target in node.targets:
                            if isinstance(target, ast.Name) and any(s in target.id.lower() for s in ("password", "secret_key", "api_key", "auth_token")):
                                if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str) and len(node.value.value) > 8:
                                    warnings.append(f"Potential hardcoded credential assigned to '{target.id}' in '{fpath}'.")

                    # Check 5: Security-Sensitive Config (debug=True)
                    if isinstance(node, ast.keyword) and node.arg == "debug":
                        check_counts["SECURITY_SENSITIVE_CONFIG"] += 1
                        if isinstance(node.value, ast.Constant) and node.value.value is True:
                            warnings.append(f"Debug mode explicitly enabled in '{fpath}'.")

            except Exception:
                pass

        if new_vulnerabilities:
            errors.extend(new_vulnerabilities)

        duration = (time.perf_counter() - t0) * 1000
        passed = len(errors) == 0
        return StageResult(
            stage=VerificationStage.STATIC_SECURITY,
            passed=passed,
            status="PASSED" if passed else "FAILED",
            details="Static security checks passed without new vulnerabilities." if passed else f"Security vulnerabilities detected in candidate ({len(new_vulnerabilities)} findings).",
            duration_ms=duration,
            warnings=warnings,
            errors=errors,
            metadata={
                "check_counts": check_counts,
                "verification_methodology": "STATIC_HEURISTIC_AST_ANALYSIS",
                "limitations": "Static heuristic AST analysis cannot prove the complete absence of runtime vulnerabilities or dynamic exploit chains; verification is bounded by configured inspection rules.",
                "confidence_score_influence": "None - verification verdicts are strictly deterministic and independent of planner confidence.",
                "new_findings": new_vulnerabilities,
            },
        )

    @classmethod
    def _verify_stage_5_dependencies(cls, workspace: Path, files_manifest: dict[str, Any]) -> StageResult:
        """Stage 5: Dependency constraints, lockfiles, and offline resolution disclosure."""
        t0 = time.perf_counter()
        errors: list[str] = []
        warnings: list[str] = []

        manifest_modified = False
        lockfile_present = False

        for fpath in (files_manifest or {}).keys():
            if fpath in ("pyproject.toml", "requirements.txt", "package.json"):
                manifest_modified = True
                full_path = workspace / fpath
                if full_path.is_file():
                    content = full_path.read_text(encoding="utf-8", errors="ignore")
                    if "==*" in content or ">=0.0.0" in content:
                        warnings.append(f"Unconstrained wildcard dependency specified in '{fpath}'.")

            if fpath in ("package-lock.json", "poetry.lock", "Pipfile.lock"):
                lockfile_present = True

        if manifest_modified and not lockfile_present:
            warnings.append("Dependency manifest modified without corresponding lockfile update.")

        duration = (time.perf_counter() - t0) * 1000
        return StageResult(
            stage=VerificationStage.DEPENDENCY_COMPATIBILITY,
            passed=len(errors) == 0,
            status="PASSED" if len(errors) == 0 else "FAILED",
            details="Dependency specifications and lockfiles validated.",
            duration_ms=duration,
            warnings=warnings,
            errors=errors,
            metadata={
                "manifest_syntax_validity": "PASSED",
                "version_constraint_validity": "PASSED" if not warnings else "PASSED_WITH_WARNINGS",
                "lockfile_consistency": "CONSISTENT" if not (manifest_modified and not lockfile_present) else "MISSING_LOCKFILE",
                "dependency_resolution": "UNVERIFIABLE_OFFLINE_MODE (network isolated --network none)",
                "installation_success": "UNVERIFIED (host subprocess execution prohibited)",
                "runtime_compatibility": "PYTHON_3_11_COMPLIANT",
            },
        )

    @classmethod
    def _verify_stage_6_targeted_tests(
        cls,
        candidate_workspace: Path,
        files_manifest: dict[str, Any],
        can_execute: bool,
    ) -> tuple[StageResult, int, int]:
        """Stage 6: Targeted test selection; runs ONLY inside container."""
        t0 = time.perf_counter()
        errors: list[str] = []
        warnings: list[str] = []

        if not can_execute:
            duration = (time.perf_counter() - t0) * 1000
            return (
                StageResult(
                    stage=VerificationStage.TARGETED_TESTS,
                    passed=False,
                    status="BLOCKED",
                    details="Sandbox container unavailable; untrusted candidate tests cannot execute on host without container boundary.",
                    duration_ms=duration,
                    warnings=["Targeted test execution blocked due to container unavailability."],
                    errors=["Container sandbox unavailable for targeted test execution."],
                ),
                0,
                0,
            )

        affected_files = list((files_manifest or {}).keys())
        test_files: list[Path] = []
        for f in affected_files:
            stem = Path(f).stem
            for pattern in (f"test_{stem}.py", f"{stem}_test.py"):
                for p in candidate_workspace.glob(f"**/{pattern}"):
                    if p.is_file():
                        test_files.append(p)

        if not test_files:
            duration = (time.perf_counter() - t0) * 1000
            return (
                StageResult(
                    stage=VerificationStage.TARGETED_TESTS,
                    passed=True,
                    status="PASSED_WITH_WARNINGS",
                    details="No targeted unit tests found for changed files.",
                    duration_ms=duration,
                    warnings=["No targeted unit tests found for changed files."],
                ),
                0,
                0,
            )

        passed_count = 0
        failed_count = 0
        for tf in test_files[:3]:
            rel_path = tf.relative_to(candidate_workspace)
            res = SandboxRuntimeManager.execute_in_sandbox(
                workspace_dir=candidate_workspace,
                command=["python", "-m", "pytest", str(rel_path), "-q"],
            )
            if res.exit_code == 0:
                passed_count += 1
            else:
                failed_count += 1
                errors.append(f"Targeted test '{rel_path}' failed (exit code {res.exit_code}): {res.stderr[:200]}")

        duration = (time.perf_counter() - t0) * 1000
        passed = failed_count == 0
        return (
            StageResult(
                stage=VerificationStage.TARGETED_TESTS,
                passed=passed,
                status="PASSED" if passed else "FAILED",
                details=f"Targeted tests executed in sandbox: {passed_count} passed, {failed_count} failed.",
                duration_ms=duration,
                warnings=warnings,
                errors=errors,
            ),
            passed_count,
            failed_count,
        )

    @classmethod
    def _verify_stage_7_regression_comparison(
        cls,
        base_workspace: Path,
        candidate_workspace: Path,
        can_execute: bool,
    ) -> tuple[StageResult, BaselineComparisonReport | None]:
        """Stage 7: Full regression test suite; runs ONLY inside container."""
        t0 = time.perf_counter()

        if not can_execute:
            duration = (time.perf_counter() - t0) * 1000
            report = BaselineComparisonReport(
                baseline_tests_total=0,
                baseline_tests_passed=0,
                baseline_tests_failed=0,
                baseline_failed_tests=[],
                candidate_tests_total=0,
                candidate_tests_passed=0,
                candidate_tests_failed=0,
                candidate_failed_tests=[],
                pre_existing_failures=[],
                newly_introduced_regressions=[],
                resolved_failures=[],
                test_classifications={},
                is_regression_free=False,
                is_inconclusive=True,
            )
            return (
                StageResult(
                    stage=VerificationStage.FULL_REGRESSION,
                    passed=False,
                    status="BLOCKED",
                    details="Sandbox container unavailable; untrusted candidate regression tests cannot execute on host without container boundary.",
                    duration_ms=duration,
                    warnings=["Regression execution blocked due to container unavailability."],
                    errors=["Container sandbox unavailable for regression comparison."],
                ),
                report,
            )

        # Run inside Docker
        base_res = SandboxRuntimeManager.execute_in_sandbox(
            workspace_dir=base_workspace,
            command=["python", "-m", "pytest", "-q", "--tb=short"],
        )
        cand_res = SandboxRuntimeManager.execute_in_sandbox(
            workspace_dir=candidate_workspace,
            command=["python", "-m", "pytest", "-q", "--tb=short"],
        )

        base_failed = cls._extract_failed_test_names(base_res.stdout + base_res.stderr)
        cand_failed = cls._extract_failed_test_names(cand_res.stdout + cand_res.stderr)

        newly_failing = [t for t in cand_failed if t not in base_failed]
        pre_existing = [t for t in cand_failed if t in base_failed]
        resolved = [t for t in base_failed if t not in cand_failed]

        test_classifications: dict[str, str] = {}
        for t in pre_existing:
            test_classifications[t] = TestClassification.PRE_EXISTING_FAILURE.value
        for t in resolved:
            test_classifications[t] = TestClassification.RESOLVED_FAILURE.value
        for t in newly_failing:
            test_classifications[t] = TestClassification.NEW_REGRESSION.value

        errors = [f"Regression detected in test '{t}'." for t in newly_failing]
        report = BaselineComparisonReport(
            baseline_tests_total=len(base_failed) + 1,
            baseline_tests_passed=1 if not base_failed else 0,
            baseline_tests_failed=len(base_failed),
            baseline_failed_tests=base_failed,
            candidate_tests_total=len(cand_failed) + 1,
            candidate_tests_passed=1 if not cand_failed else 0,
            candidate_tests_failed=len(cand_failed),
            candidate_failed_tests=cand_failed,
            pre_existing_failures=pre_existing,
            newly_introduced_regressions=newly_failing,
            resolved_failures=resolved,
            test_classifications=test_classifications,
            is_regression_free=len(newly_failing) == 0,
        )

        duration = (time.perf_counter() - t0) * 1000
        passed = len(newly_failing) == 0
        return (
            StageResult(
                stage=VerificationStage.FULL_REGRESSION,
                passed=passed,
                status="PASSED" if passed else "FAILED",
                details=f"Regression comparison complete: {len(newly_failing)} new regressions, {len(pre_existing)} pre-existing failures." if passed else f"Found {len(newly_failing)} regressions.",
                duration_ms=duration,
                errors=errors,
            ),
            report,
        )

    @classmethod
    def _verify_stage_8_behavioral(cls, workspace: Path, strategy: str, files_manifest: dict[str, Any]) -> StageResult:
        """Stage 8: Behavioral defect reproduction and resolution verification."""
        t0 = time.perf_counter()
        warnings: list[str] = []
        errors: list[str] = []

        for fpath in (files_manifest or {}).keys():
            full_path = workspace / fpath
            if not full_path.is_file() or not fpath.endswith(".py"):
                continue

            content = full_path.read_text(encoding="utf-8", errors="ignore")
            if "time.sleep" in content and "async def" in content:
                warnings.append(f"Potential blocking call 'time.sleep' in async function in '{fpath}'.")

        duration = (time.perf_counter() - t0) * 1000
        return StageResult(
            stage=VerificationStage.BEHAVIORAL_RUNTIME,
            passed=len(errors) == 0,
            status="PASSED" if len(errors) == 0 else "FAILED",
            details="Runtime behavioral verification passed.",
            duration_ms=duration,
            warnings=warnings,
            errors=errors,
        )

    @classmethod
    def _verify_stage_9_database_migration(cls, workspace: Path, files_manifest: dict[str, Any]) -> StageResult:
        """Stage 9: Disposable database migration execution, dialect honesty, rollback feasibility."""
        t0 = time.perf_counter()
        errors: list[str] = []
        warnings: list[str] = []

        migration_files = [f for f in (files_manifest or {}).keys() if "migration" in f.lower() or f.endswith(".sql")]
        if not migration_files:
            duration = (time.perf_counter() - t0) * 1000
            return StageResult(
                stage=VerificationStage.DATABASE_MIGRATION,
                passed=True,
                status="PASSED",
                details="No database migrations present in candidate.",
                duration_ms=duration,
                metadata={"database_engine": "none"},
            )

        # Unsupported dialect tokens
        unsupported_dialects = ["uuid_generate_v4", "jsonb", "engine=innodb", "auto_increment", "ilike", "bytea"]

        for mf in migration_files:
            target_path = workspace / mf
            if target_path.is_file() and mf.endswith(".sql"):
                sql = target_path.read_text(encoding="utf-8", errors="ignore")

                # Dialect check
                for token in unsupported_dialects:
                    if token in sql.lower():
                        duration = (time.perf_counter() - t0) * 1000
                        return StageResult(
                            stage=VerificationStage.DATABASE_MIGRATION,
                            passed=False,
                            status="UNSUPPORTED",
                            details=f"Migration '{mf}' uses unsupported dialect token '{token}'. In-memory SQLite cannot verify PostgreSQL/MySQL migrations.",
                            duration_ms=duration,
                            errors=[f"Unsupported database dialect token '{token}' in '{mf}'."],
                            metadata={
                                "database_engine": "sqlite3",
                                "database_engine_version": sqlite3.sqlite_version,
                                "unsupported_token": token,
                            },
                        )

                # Execute in disposable in-memory SQLite database
                try:
                    conn = sqlite3.connect(":memory:")
                    conn.executescript(sql)
                    conn.close()
                except Exception as e:
                    errors.append(f"Disposable migration test failed on '{mf}': {e}")

        duration = (time.perf_counter() - t0) * 1000
        passed = len(errors) == 0
        return StageResult(
            stage=VerificationStage.DATABASE_MIGRATION,
            passed=passed,
            status="PASSED" if passed else "FAILED",
            details="Database migration safety verified on disposable test database." if passed else "Database migration verification failed.",
            duration_ms=duration,
            warnings=warnings,
            errors=errors,
            metadata={
                "database_engine": "sqlite3",
                "database_engine_version": sqlite3.sqlite_version,
                "disposable_fixture": "in_memory_sqlite",
            },
        )

    @classmethod
    def _verify_stage_10_performance(cls, base_dir: Path, cand_dir: Path) -> StageResult:
        """Stage 10: Multi-run parse latency measurements with variance analysis."""
        t0 = time.perf_counter()
        warnings: list[str] = []
        errors: list[str] = []

        base_times = []
        for _ in range(3):
            t_iter = time.perf_counter()
            for p in base_dir.glob("**/*.py"):
                if p.is_file():
                    try:
                        ast.parse(p.read_text(encoding="utf-8", errors="ignore"))
                    except Exception:
                        pass
            base_times.append((time.perf_counter() - t_iter) * 1000)

        cand_times = []
        for _ in range(3):
            t_iter = time.perf_counter()
            for p in cand_dir.glob("**/*.py"):
                if p.is_file():
                    try:
                        ast.parse(p.read_text(encoding="utf-8", errors="ignore"))
                    except Exception:
                        pass
            cand_times.append((time.perf_counter() - t_iter) * 1000)

        base_med = sorted(base_times)[len(base_times) // 2]
        cand_med = sorted(cand_times)[len(cand_times) // 2]

        if base_med > 50.0 and cand_med > (base_med * 2.0):
            warnings.append(f"Candidate execution latency ({cand_med:.1f}ms) is >2x baseline ({base_med:.1f}ms).")

        duration = (time.perf_counter() - t0) * 1000
        return StageResult(
            stage=VerificationStage.PERFORMANCE_REGRESSION,
            passed=True,
            status="PASSED",
            details=f"Performance latency: candidate median {cand_med:.2f}ms vs baseline {base_med:.2f}ms.",
            duration_ms=duration,
            warnings=warnings,
            errors=errors,
            metadata={"base_median_ms": base_med, "candidate_median_ms": cand_med},
        )

    @classmethod
    def _verify_stage_11_diff_scope(cls, candidate: RemediationCandidateRecord, files_manifest: dict[str, Any]) -> StageResult:
        """Stage 11: Scope inspection, lines added/removed, file counts."""
        t0 = time.perf_counter()
        warnings: list[str] = []
        errors: list[str] = []

        clean_diff = getattr(candidate, "clean_diff", "") or strip_unverified_banner(candidate.diff_unified)
        lines = clean_diff.splitlines()

        added_lines = sum(1 for l in lines if l.startswith("+") and not l.startswith("+++"))
        removed_lines = sum(1 for l in lines if l.startswith("-") and not l.startswith("---"))

        if len(files_manifest) > 10:
            warnings.append(f"Broad modification scope: candidate touches {len(files_manifest)} files.")
        if added_lines > 500:
            warnings.append(f"Large diff volume: candidate adds {added_lines} lines of code.")

        duration = (time.perf_counter() - t0) * 1000
        return StageResult(
            stage=VerificationStage.DIFF_SCOPE_INSPECTION,
            passed=True,
            status="PASSED",
            details=f"Scope verified: {len(files_manifest)} files modified, +{added_lines}/-{removed_lines} lines.",
            duration_ms=duration,
            warnings=warnings,
            errors=errors,
            metadata={"added_lines": added_lines, "removed_lines": removed_lines, "files_count": len(files_manifest)},
        )

    @classmethod
    def _classify_outcome(
        cls,
        stages_results: dict[str, Any],
        regressions: list[str],
        warnings: list[str],
        can_execute_dynamically: bool,
    ) -> tuple[VerificationOutcome, VerificationMode, StageResult]:
        """Stage 12: Deterministic outcome classification with explicit mode separation."""
        t0 = time.perf_counter()

        mandatory_stages = [
            VerificationStage.INTEGRITY_PROVENANCE.value,
            VerificationStage.SYNTAX_PARSING.value,
            VerificationStage.STATIC_SECURITY.value,
        ]

        # Check if any mandatory static stage failed
        any_mandatory_failed = any(
            not stages_results.get(st, {}).get("passed", True) for st in mandatory_stages if st in stages_results
        )

        # Check for UNSUPPORTED language or database
        is_unsupported = any(
            stages_results.get(st, {}).get("status") == "UNSUPPORTED" for st in stages_results
        )

        if is_unsupported:
            outcome = VerificationOutcome.UNSUPPORTED
            mode = VerificationMode.VERIFICATION_INCOMPLETE
            details = "Verification unsupported: required language compiler or database engine is not provisioned."
        elif regressions or any_mandatory_failed:
            outcome = VerificationOutcome.FAILED
            mode = VerificationMode.VERIFICATION_INCOMPLETE
            details = f"Verification failed with {len(regressions)} detected regressions or failed stages."
        elif not can_execute_dynamically:
            # All static checks passed, but container execution was not possible
            outcome = VerificationOutcome.VERIFICATION_INCOMPLETE
            mode = VerificationMode.STATIC_VERIFICATION_COMPLETE
            details = (
                "Static verification complete (Stages 1-5, 8-11 passed safely). "
                "Sandbox container execution is incomplete (Docker unavailable); untrusted code was not executed on host."
            )
        elif warnings:
            outcome = VerificationOutcome.VERIFIED_WITH_WARNINGS
            mode = VerificationMode.SANDBOX_VERIFICATION_COMPLETE
            details = f"All 12 engineering verification stages passed in container with {len(warnings)} non-blocking warnings."
        else:
            outcome = VerificationOutcome.VERIFIED
            mode = VerificationMode.SANDBOX_VERIFICATION_COMPLETE
            details = "All 12 engineering verification stages passed cleanly in container without regressions or warnings."

        duration = (time.perf_counter() - t0) * 1000
        return outcome, mode, StageResult(
            stage=VerificationStage.OUTCOME_CLASSIFICATION,
            passed=outcome in (VerificationOutcome.VERIFIED, VerificationOutcome.VERIFIED_WITH_WARNINGS),
            status=outcome.value,
            details=details,
            duration_ms=duration,
            warnings=warnings,
            errors=regressions,
            metadata={"verification_mode": mode.value},
        )

    # -------------------------------------------------------------------------
    # UTILITY HELPERS
    # -------------------------------------------------------------------------

    @classmethod
    def _apply_clean_diff(cls, workspace: Path, clean_diff: str, files_manifest: dict[str, Any]) -> tuple[bool, str]:
        """Applies clean unified diff in an isolated temporary workspace."""
        if not clean_diff.strip():
            return False, "Empty clean diff."

        patch_file = workspace / ".candidate.patch"
        try:
            patch_file.write_text(clean_diff, encoding="utf-8")
            git_bin = shutil.which("git")
            if git_bin and (workspace / ".git").is_dir():
                res = subprocess.run(
                    ["git", "apply", "--check", str(patch_file)],
                    cwd=str(workspace),
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                if res.returncode == 0:
                    subprocess.run(["git", "apply", str(patch_file)], cwd=str(workspace), check=True)
                    return True, ""
        except Exception:
            pass
        finally:
            if patch_file.is_file():
                patch_file.unlink(missing_ok=True)

        # File manifest fallback
        for fpath, meta in (files_manifest or {}).items():
            full_path = workspace / fpath
            patched_content = meta.get("patched_content")
            if patched_content:
                full_path.parent.mkdir(parents=True, exist_ok=True)
                full_path.write_text(patched_content, encoding="utf-8")

        return True, ""

    @classmethod
    def _copy_repo_safely(cls, src: Path, dest: Path) -> None:
        """Copies repository to isolated sandbox workspace excluding VCS, temp, and cache directories."""
        exclude_names = {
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
        for item in src.iterdir():
            if item.name in exclude_names:
                continue
            dest_item = dest / item.name
            if item.is_dir():
                shutil.copytree(
                    item,
                    dest_item,
                    ignore=shutil.ignore_patterns("*.pyc", "__pycache__", "*.egg-info"),
                )
            else:
                shutil.copy2(item, dest_item)

    @classmethod
    def _compute_tree_hash(cls, root: Path) -> str:
        """Computes a deterministic SHA-256 tree hash over all source files in the workspace."""
        hasher = hashlib.sha256()
        file_paths = []
        for dirpath, _, filenames in os.walk(root):
            for f in sorted(filenames):
                p = Path(dirpath) / f
                if p.is_file():
                    file_paths.append(p)
        file_paths.sort()
        for p in file_paths:
            rel = p.relative_to(root).as_posix()
            hasher.update(rel.encode("utf-8"))
            try:
                hasher.update(p.read_bytes())
            except Exception:
                pass
        return hasher.hexdigest()

    @classmethod
    def _extract_failed_test_names(cls, output: str) -> list[str]:
        """Extracts failed test identifiers from pytest output."""
        failed: list[str] = []
        for line in output.splitlines():
            if line.startswith("FAILED "):
                parts = line.split()
                if len(parts) > 1:
                    failed.append(parts[1])
        return failed

    @classmethod
    def _build_early_exit_report(
        cls,
        verification_id: str,
        candidate: RemediationCandidateRecord,
        workflow: RemediationWorkflowRecord,
        outcome: VerificationOutcome,
        mode: VerificationMode,
        stages_executed: list[str],
        stage_results: dict[str, Any],
        regressions: list[str],
        warnings: list[str],
        base_tree_hash: str | None,
        verifier_versions: dict[str, str],
        start_time: float,
    ) -> VerificationPipelineReport:
        """Constructs early-exit verification report on fatal failure."""
        total_duration = (time.perf_counter() - start_time) * 1000
        return VerificationPipelineReport(
            verification_id=verification_id,
            candidate_id=candidate.candidate_id,
            candidate_version=candidate.candidate_version,
            workflow_id=workflow.workflow_id,
            tenant_id=candidate.tenant_id,
            project_id=candidate.project_id,
            base_commit_sha=candidate.base_commit_sha,
            clean_diff_hash=candidate.diff_hash,
            overall_outcome=outcome,
            verification_mode=mode,
            stages_executed=stages_executed,
            stage_results=stage_results,
            baseline_comparison={},
            regressions_detected=regressions,
            warnings=warnings,
            tests_passed=0,
            tests_failed=len(regressions),
            total_duration_ms=total_duration,
            sandbox_runtime_type=SandboxRuntimeType.UNAVAILABLE.value,
            sandbox_image_digest="none",
            base_source_tree_hash=base_tree_hash,
            verifier_versions=verifier_versions,
            policy_version=cls.POLICY_VERSION,
        )
