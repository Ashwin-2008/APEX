from sqlalchemy import create_engine
from sqlalchemy import event
from sqlalchemy import inspect, text
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.db.base import Base
from app.models import entities  # noqa: F401 - register model metadata

connect_args = {"check_same_thread": False} if settings.database_url.startswith("sqlite") else {}
engine = create_engine(settings.database_url, connect_args=connect_args)
if settings.database_url.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def enable_sqlite_foreign_keys(connection, _record):
        cursor = connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


def init_db() -> None:
    settings.validate_production_security()
    Base.metadata.create_all(bind=engine)
    if settings.database_url.startswith("sqlite"):
        migrate_sqlite_schema(engine)


def migrate_sqlite_schema(database_engine) -> None:
    """Apply additive/rename migrations from the original Phase 0 SQLite schema."""
    renames = {
        "questions": (("id", "question_id"),),
        "attempts": (("id", "attempt_id"),),
        "mistake_events": (("id", "mistake_event_id"),),
    }
    with database_engine.begin() as connection:
        inspector = inspect(connection)
        for table, pairs in renames.items():
            if table not in inspector.get_table_names():
                continue
            present = {column["name"] for column in inspector.get_columns(table)}
            for old, new in pairs:
                if old in present and new not in present:
                    connection.execute(text(f'ALTER TABLE "{table}" RENAME COLUMN "{old}" TO "{new}"'))
                    present.remove(old); present.add(new)
        additive = {
            "users": {
                "must_change_password": "BOOLEAN NOT NULL DEFAULT 0",
            },
            "project_findings": {
                "title": "VARCHAR(300)",
                "detected_at": "DATETIME",
                "updated_at": "DATETIME",
                "resolved_at": "DATETIME",
                "resolution_evidence": "TEXT",
                "related_commit": "VARCHAR(80)",
                "suppressed": "BOOLEAN NOT NULL DEFAULT 0",
                "suppression_reason": "TEXT",
                "suppression_type": "VARCHAR(50)",
                "suppressed_at": "DATETIME",
                "suppressed_by": "INTEGER",
            },
            "reviewed_projects": {
                "source_type": "VARCHAR(20) NOT NULL DEFAULT 'local'",
                "repository_url": "VARCHAR(1000)",
                "branch": "VARCHAR(200)",
                "current_commit_sha": "VARCHAR(80)",
                "monitoring_status": "VARCHAR(30) NOT NULL DEFAULT 'paused'",
                "last_analyzed_at": "DATETIME",
                "owner_id": "INTEGER REFERENCES users(id)",
                "description": "TEXT",
                "is_archived": "BOOLEAN NOT NULL DEFAULT 0",
                "analysis_coverage": "JSON",
                "settings": "JSON",
            },
            "questions": {"error_mapping": "JSON NOT NULL DEFAULT '{}'"},
            "attempts": {"idempotency_key": "VARCHAR(100)"},
            "learner_states": {
                "attempt_count": "INTEGER NOT NULL DEFAULT 0",
                "relevant_mistake_count": "INTEGER NOT NULL DEFAULT 0",
            },
            "predictions": {
                "data_reliability": "FLOAT NOT NULL DEFAULT 0",
                "status": "VARCHAR(40) NOT NULL DEFAULT 'NORMAL_OPERATION'",
                "model_name": "VARCHAR(100) NOT NULL DEFAULT 'MISTIQ-AMPA'",
                "model_version": "VARCHAR(40) NOT NULL DEFAULT '1.0'",
                "context_question_id": "INTEGER REFERENCES questions(question_id)",
                "source_attempt_id": "INTEGER REFERENCES attempts(attempt_id)",
                "explanation": "JSON",
            },
            "recommendations": {
                "question_id": "INTEGER REFERENCES questions(question_id)",
                "score": "FLOAT",
                "score_components": "JSON",
                "completed_at": "DATETIME",
            },
            "remediation_transactions": {
                "approval_id": "VARCHAR(80)",
                "approval_context_hash": "VARCHAR(64)",
                "workflow_id": "VARCHAR(80)",
                "candidate_id": "VARCHAR(80)",
                "candidate_version": "INTEGER NOT NULL DEFAULT 1",
                "clean_diff_hash": "VARCHAR(64)",
                "base_source_tree_hash": "VARCHAR(64)",
                "base_commit_sha": "VARCHAR(80)",
                "fencing_token": "INTEGER NOT NULL DEFAULT 0",
                "worker_instance_id": "VARCHAR(120)",
            },
            "remediation_workflows": {
                "worker_instance_id": "VARCHAR(120)",
            },
            "remediation_plans": {
                "strategy_name": "VARCHAR(100) NOT NULL DEFAULT 'TARGETED_FIX'",
                "strategy_description": "TEXT",
                "plan_score": "FLOAT NOT NULL DEFAULT 0.0",
                "score_breakdown": "JSON NOT NULL DEFAULT '{}'",
                "ranking_explanation": "TEXT",
                "approval_tier_required": "VARCHAR(50) NOT NULL DEFAULT 'REQUIRE_HUMAN'",
                "estimated_complexity": "VARCHAR(30) NOT NULL DEFAULT 'MEDIUM'",
                "is_preferred": "BOOLEAN NOT NULL DEFAULT 0",
                "abstain_reason": "TEXT",
            },
            "remediation_candidates": {
                "candidate_version": "INTEGER NOT NULL DEFAULT 1",
                "base_commit_sha": "VARCHAR(80)",
            },
            "remediation_approvals": {
                "candidate_version": "INTEGER NOT NULL DEFAULT 1",
                "base_commit_sha": "VARCHAR(80)",
                "target_finding_ids": "JSON NOT NULL DEFAULT '[]'",
                "approval_context_hash": "VARCHAR(64) NOT NULL DEFAULT ''",
                "revoked_at": "DATETIME",
                "revoked_by": "VARCHAR(120)",
                "revocation_reason": "TEXT",
                "schema_version": "VARCHAR(20) NOT NULL DEFAULT '2.0'",
                "state": "VARCHAR(40) NOT NULL DEFAULT 'APPROVED'",
                "clean_diff_hash": "VARCHAR(64)",
                "base_source_tree_hash": "VARCHAR(64)",
                "affected_files": "JSON NOT NULL DEFAULT '[]'",
                "verification_id": "VARCHAR(80)",
                "verification_outcome": "VARCHAR(50)",
                "verification_policy_version": "VARCHAR(50) DEFAULT '1.0.0'",
                "approval_policy_version": "VARCHAR(50) NOT NULL DEFAULT '1.0.0'",
                "required_approval_count": "INTEGER NOT NULL DEFAULT 1",
                "approvals_received": "JSON NOT NULL DEFAULT '[]'",
                "requested_by": "VARCHAR(120)",
                "requested_at": "DATETIME",
                "expires_at": "DATETIME",
                "consumed_at": "DATETIME",
                "consumed_by_transaction_id": "VARCHAR(80)",
                "version_id": "INTEGER NOT NULL DEFAULT 1",
                "canonical_context_json": "TEXT",
            },
            "remediation_audit_events": {
                "original_workflow_id": "VARCHAR(80)",
                "sequence_number": "INTEGER NOT NULL DEFAULT 1",
                "prev_event_hash": "VARCHAR(64) NOT NULL DEFAULT 'GENESIS'",
                "event_hash": "VARCHAR(64) NOT NULL DEFAULT ''",
            },
            "remediation_outbox_events": {
                "locked_by": "VARCHAR(120)",
                "locked_until": "DATETIME",
            },
            "remediation_verifications": {
                "candidate_version": "INTEGER NOT NULL DEFAULT 1",
                "base_commit_sha": "VARCHAR(80)",
                "candidate_diff_hash": "VARCHAR(64)",
                "sandbox_image_digest": "VARCHAR(120)",
                "policy_version": "VARCHAR(50) NOT NULL DEFAULT '1.0.0'",
                "verification_mode": "VARCHAR(50) NOT NULL DEFAULT 'VERIFICATION_INCOMPLETE'",
                "base_source_tree_hash": "VARCHAR(64)",
                "verifier_versions": "JSON NOT NULL DEFAULT '{}'",
                "baseline_comparison": "JSON NOT NULL DEFAULT '{}'",
                "resource_metrics": "JSON NOT NULL DEFAULT '{}'",
                "failure_reasons": "JSON NOT NULL DEFAULT '[]'",
                "completed_at": "DATETIME",
            },
        }
        for table, columns in additive.items():
            if table not in inspect(connection).get_table_names():
                continue
            present = {column["name"] for column in inspect(connection).get_columns(table)}
            for column, ddl in columns.items():
                if column not in present:
                    connection.execute(text(f'ALTER TABLE "{table}" ADD COLUMN "{column}" {ddl}'))
        existing_tables = set(inspect(connection).get_table_names())
        if "attempts" in existing_tables:
            connection.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_attempt_idempotency_key ON attempts(idempotency_key)"))
        if "mistake_events" in existing_tables:
            connection.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_mistake_attempt ON mistake_events(attempt_id)"))
        if "predictions" in existing_tables:
            connection.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_prediction_source_attempt ON predictions(source_attempt_id)"))
        if "reviewed_projects" in existing_tables:
            connection.execute(text("CREATE INDEX IF NOT EXISTS idx_reviewed_projects_owner_id ON reviewed_projects(owner_id)"))
        if "project_findings" in existing_tables:
            connection.execute(text("CREATE INDEX IF NOT EXISTS idx_project_findings_suppressed ON project_findings(suppressed)"))
        if "notifications" in existing_tables:
            connection.execute(text("CREATE INDEX IF NOT EXISTS idx_notifications_user_seen ON notifications(user_id, seen)"))
        if "predictive_predictions" in existing_tables:
            connection.execute(text("CREATE INDEX IF NOT EXISTS idx_pred_project_task ON predictive_predictions(project_id, prediction_task)"))
        if "predictive_feedback" in existing_tables:
            connection.execute(text("CREATE INDEX IF NOT EXISTS idx_pred_feedback_proj ON predictive_feedback(project_id)"))

    # Data preservation: Ensure default admin exists and claim any unowned legacy projects
    with database_engine.begin() as conn:
        tables_now = set(inspect(conn).get_table_names())
    if "reviewed_projects" in tables_now and "users" in tables_now:
        from app.services.auth_service import get_or_create_default_admin
        session_factory = sessionmaker(bind=database_engine, autoflush=False, autocommit=False)
        with session_factory() as session:
            admin = get_or_create_default_admin(session)
            unowned = session.execute(text("SELECT id FROM reviewed_projects WHERE owner_id IS NULL")).fetchall()
            if unowned:
                session.execute(
                    text("UPDATE reviewed_projects SET owner_id = :owner_id WHERE owner_id IS NULL"),
                    {"owner_id": admin.id},
                )
                session.commit()
