from datetime import datetime, timezone

from sqlalchemy import Boolean, CheckConstraint, DateTime, Enum, Float, ForeignKey, Integer, JSON, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.core.error_types import ErrorType


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    username: Mapped[str] = mapped_column(String(100), unique=True, index=True, nullable=False)
    hashed_password: Mapped[str] = mapped_column(String(255), nullable=False)
    full_name: Mapped[str | None] = mapped_column(String(200))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    preferences: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)
    projects: Mapped[list["ReviewedProject"]] = relationship(back_populates="owner", cascade="all, delete-orphan")
    notifications: Mapped[list["Notification"]] = relationship(back_populates="user", cascade="all, delete-orphan")


class Student(Base):
    __tablename__ = "students"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    attempts: Mapped[list["Attempt"]] = relationship(back_populates="student", cascade="all, delete-orphan")
    learner_state: Mapped["LearnerState | None"] = relationship(back_populates="student", cascade="all, delete-orphan", uselist=False)
    predictions: Mapped[list["Prediction"]] = relationship(back_populates="student", cascade="all, delete-orphan")
    recommendations: Mapped[list["Recommendation"]] = relationship(back_populates="student", cascade="all, delete-orphan")


class Question(Base):
    __tablename__ = "questions"
    __table_args__ = (
        CheckConstraint("difficulty BETWEEN 1 AND 5", name="ck_questions_difficulty"),
        CheckConstraint("estimated_time > 0", name="ck_questions_estimated_time"),
    )
    question_id: Mapped[int] = mapped_column(primary_key=True)
    topic: Mapped[str] = mapped_column(String(200), nullable=False)
    subtopic: Mapped[str | None] = mapped_column(String(200))
    difficulty: Mapped[int] = mapped_column(Integer, nullable=False)
    question_text: Mapped[str] = mapped_column(Text, nullable=False)
    option_a: Mapped[str] = mapped_column(Text, nullable=False)
    option_b: Mapped[str] = mapped_column(Text, nullable=False)
    option_c: Mapped[str] = mapped_column(Text, nullable=False)
    option_d: Mapped[str] = mapped_column(Text, nullable=False)
    correct_option: Mapped[str] = mapped_column(String(1), nullable=False)
    estimated_time: Mapped[int] = mapped_column(Integer, nullable=False)
    error_mapping: Mapped[dict[str, str]] = mapped_column(JSON, nullable=False, default=dict)
    attempts: Mapped[list["Attempt"]] = relationship(back_populates="question")


class Attempt(Base):
    __tablename__ = "attempts"
    __table_args__ = (
        CheckConstraint("response_time > 0", name="ck_attempts_response_time"),
        CheckConstraint("attempt_number >= 1", name="ck_attempts_attempt_number"),
        CheckConstraint("selected_option IN ('A', 'B', 'C', 'D')", name="ck_attempts_selected_option"),
        UniqueConstraint("student_id", "question_id", "attempt_number", name="uq_attempt_student_question_number"),
    )
    attempt_id: Mapped[int] = mapped_column(primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"), nullable=False)
    question_id: Mapped[int] = mapped_column(ForeignKey("questions.question_id"), nullable=False)
    selected_option: Mapped[str] = mapped_column(String(1), nullable=False)
    correct: Mapped[bool] = mapped_column(Boolean, nullable=False)
    response_time: Mapped[float] = mapped_column(Float, nullable=False)
    timestamp: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    attempt_number: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(100), unique=True)
    student: Mapped[Student] = relationship(back_populates="attempts")
    question: Mapped[Question] = relationship(back_populates="attempts")
    mistake_event: Mapped["MistakeEvent | None"] = relationship(back_populates="attempt", cascade="all, delete-orphan", uselist=False)


class MistakeEvent(Base):
    __tablename__ = "mistake_events"
    __table_args__ = (UniqueConstraint("attempt_id", name="uq_mistake_attempt"),)
    mistake_event_id: Mapped[int] = mapped_column(primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"), nullable=False)
    attempt_id: Mapped[int] = mapped_column(ForeignKey("attempts.attempt_id"), nullable=False)
    error_type: Mapped[ErrorType] = mapped_column(Enum(ErrorType, native_enum=False), nullable=False)
    topic: Mapped[str] = mapped_column(String(200), nullable=False)
    subtopic: Mapped[str | None] = mapped_column(String(200))
    timestamp: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    attempt: Mapped[Attempt] = relationship(back_populates="mistake_event")


class LearnerState(Base):
    __tablename__ = "learner_states"
    id: Mapped[int] = mapped_column(primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"), unique=True, nullable=False)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    relevant_mistake_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)
    mistake_frequency: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    mistake_recency: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    repetition_score: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    difficulty_sensitivity: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    behavior_pressure: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    concept_confusion: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    knowledge_stability: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    mistake_momentum: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    student: Mapped[Student] = relationship(back_populates="learner_state")


class Prediction(Base):
    __tablename__ = "predictions"
    id: Mapped[int] = mapped_column(primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"), nullable=False)
    predicted_error: Mapped[str] = mapped_column(String(40), nullable=False)
    probability: Mapped[float] = mapped_column(Float, nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    data_reliability: Mapped[float] = mapped_column(Float, nullable=False)
    status: Mapped[str] = mapped_column(String(40), nullable=False)
    model_name: Mapped[str] = mapped_column(String(100), nullable=False)
    model_version: Mapped[str] = mapped_column(String(40), nullable=False)
    context_question_id: Mapped[int | None] = mapped_column(ForeignKey("questions.question_id"))
    source_attempt_id: Mapped[int | None] = mapped_column(ForeignKey("attempts.attempt_id"), unique=True)
    explanation: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    student: Mapped[Student] = relationship(back_populates="predictions")
    context_question: Mapped[Question | None] = relationship()
    recommendations: Mapped[list["Recommendation"]] = relationship(back_populates="prediction")


class Recommendation(Base):
    __tablename__ = "recommendations"
    id: Mapped[int] = mapped_column(primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"), nullable=False)
    prediction_id: Mapped[int | None] = mapped_column(ForeignKey("predictions.id"))
    type: Mapped[str] = mapped_column(String(100), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    question_id: Mapped[int | None] = mapped_column(ForeignKey("questions.question_id"))
    score: Mapped[float | None] = mapped_column(Float)
    score_components: Mapped[dict | None] = mapped_column(JSON)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    student: Mapped[Student] = relationship(back_populates="recommendations")
    prediction: Mapped[Prediction | None] = relationship(back_populates="recommendations")
    question: Mapped[Question | None] = relationship()


class ReviewedProject(Base):
    __tablename__ = "reviewed_projects"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    repository_path: Mapped[str] = mapped_column(String(1000), nullable=False)
    source_type: Mapped[str] = mapped_column(String(20), nullable=False, default="local")
    repository_url: Mapped[str | None] = mapped_column(String(1000))
    branch: Mapped[str | None] = mapped_column(String(200))
    current_commit_sha: Mapped[str | None] = mapped_column(String(80))
    monitoring_status: Mapped[str] = mapped_column(String(30), nullable=False, default="paused")
    last_analyzed_at: Mapped[datetime | None] = mapped_column(DateTime)
    owner_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    description: Mapped[str | None] = mapped_column(Text)
    is_archived: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    analysis_coverage: Mapped[dict | None] = mapped_column(JSON)
    settings: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)
    owner: Mapped[User | None] = relationship(back_populates="projects")
    reviews: Mapped[list["ProjectReview"]] = relationship(back_populates="project", cascade="all, delete-orphan")
    notifications: Mapped[list["Notification"]] = relationship(back_populates="project", cascade="all, delete-orphan")
    activity_events: Mapped[list["ActivityEvent"]] = relationship(back_populates="project", cascade="all, delete-orphan")
    remediation_transactions: Mapped[list["RemediationTransaction"]] = relationship(back_populates="project", cascade="all, delete-orphan")
    remediation_workflows: Mapped[list["RemediationWorkflowRecord"]] = relationship(back_populates="project", cascade="all, delete-orphan")
    graph_versions: Mapped[list["EngineeringGraphVersion"]] = relationship(back_populates="project", cascade="all, delete-orphan")

    @property
    def repo_path(self) -> str:
        return self.repository_path


class ProjectReview(Base):
    __tablename__ = "project_reviews"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("reviewed_projects.id"), nullable=False)
    review_number: Mapped[int] = mapped_column(Integer, nullable=False)
    timestamp: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    snapshot: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    metrics: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="completed")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    project: Mapped[ReviewedProject] = relationship(back_populates="reviews")
    findings: Mapped[list["ProjectFinding"]] = relationship(back_populates="review", cascade="all, delete-orphan")
    predictions: Mapped[list["ProjectPrediction"]] = relationship(back_populates="review", cascade="all, delete-orphan")


class ProjectFinding(Base):
    __tablename__ = "project_findings"
    id: Mapped[int] = mapped_column(primary_key=True)
    review_id: Mapped[int] = mapped_column(ForeignKey("project_reviews.id"), nullable=False)
    title: Mapped[str | None] = mapped_column(String(300))
    category: Mapped[str] = mapped_column(String(80), nullable=False)
    severity: Mapped[str] = mapped_column(String(20), nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    component: Mapped[str | None] = mapped_column(String(300))
    file: Mapped[str | None] = mapped_column(String(1000))
    line: Mapped[int | None] = mapped_column(Integer)
    evidence: Mapped[str] = mapped_column(Text, nullable=False)
    analyzer_source: Mapped[str] = mapped_column(String(120), nullable=False)
    remediation: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="open")
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    detected_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime)
    resolution_evidence: Mapped[str | None] = mapped_column(Text)
    related_commit: Mapped[str | None] = mapped_column(String(80))
    suppressed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    suppression_reason: Mapped[str | None] = mapped_column(Text)
    suppression_type: Mapped[str | None] = mapped_column(String(50))
    suppressed_at: Mapped[datetime | None] = mapped_column(DateTime)
    suppressed_by: Mapped[int | None] = mapped_column(Integer)
    review: Mapped[ProjectReview] = relationship(back_populates="findings")

    @property
    def file_path(self) -> str | None:
        return self.file

    @property
    def line_number(self) -> int | None:
        return self.line

    @property
    def rule_id(self) -> str:
        return self.component or self.analyzer_source or self.fingerprint or "UNKNOWN_RULE"


class ProjectPrediction(Base):
    __tablename__ = "project_predictions"
    id: Mapped[int] = mapped_column(primary_key=True)
    review_id: Mapped[int] = mapped_column(ForeignKey("project_reviews.id"), nullable=False)
    category: Mapped[str] = mapped_column(String(80), nullable=False)
    probability: Mapped[float] = mapped_column(Float, nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    rank: Mapped[int] = mapped_column(Integer, nullable=False)
    supporting_evidence: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    review: Mapped[ProjectReview] = relationship(back_populates="predictions")


class ProjectRequirement(Base):
    __tablename__ = "project_requirements"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("reviewed_projects.id"), nullable=False)
    requirement_key: Mapped[str] = mapped_column(String(120), nullable=False)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(120), nullable=False)
    priority: Mapped[str | None] = mapped_column(String(30))
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="active")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)
    coverage: Mapped[list["RequirementCoverage"]] = relationship(back_populates="requirement", cascade="all, delete-orphan")


class RequirementCoverage(Base):
    __tablename__ = "requirement_coverage"
    id: Mapped[int] = mapped_column(primary_key=True)
    requirement_id: Mapped[int] = mapped_column(ForeignKey("project_requirements.id"), nullable=False)
    review_id: Mapped[int] = mapped_column(ForeignKey("project_reviews.id"), nullable=False)
    implementation_evidence: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    test_evidence: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    related_findings: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    status: Mapped[str] = mapped_column(String(30), nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=0)
    evidence: Mapped[str] = mapped_column(Text, nullable=False)
    requirement: Mapped[ProjectRequirement] = relationship(back_populates="coverage")


class Notification(Base):
    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("reviewed_projects.id", ondelete="CASCADE"), index=True)
    type: Mapped[str] = mapped_column(String(80), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    data: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    seen: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    user: Mapped[User] = relationship(back_populates="notifications")
    project: Mapped[ReviewedProject | None] = relationship(back_populates="notifications")


class ActivityEvent(Base):
    __tablename__ = "activity_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("reviewed_projects.id", ondelete="CASCADE"), index=True, nullable=False)
    event_type: Mapped[str] = mapped_column(String(80), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    event_metadata: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    project: Mapped[ReviewedProject] = relationship(back_populates="activity_events")


class RemediationTransaction(Base):
    __tablename__ = "remediation_transactions"
    id: Mapped[int] = mapped_column(primary_key=True)
    transaction_id: Mapped[str] = mapped_column(String(80), unique=True, index=True, nullable=False)
    project_id: Mapped[int] = mapped_column(ForeignKey("reviewed_projects.id", ondelete="CASCADE"), index=True, nullable=False)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    state: Mapped[str] = mapped_column(String(50), nullable=False, default="PREPARED")
    files_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    manifest: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    journal: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    post_verification: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Phase 5.4.2 Approval-Bound Cryptographic & Concurrency Governance
    approval_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    approval_context_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    workflow_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    candidate_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    candidate_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    clean_diff_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    base_source_tree_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    base_commit_sha: Mapped[str | None] = mapped_column(String(80), nullable=True)
    fencing_token: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    worker_instance_id: Mapped[str | None] = mapped_column(String(120), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)
    project: Mapped[ReviewedProject] = relationship(back_populates="remediation_transactions")


class RemediationLockRecord(Base):
    __tablename__ = "remediation_locks"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("reviewed_projects.id", ondelete="CASCADE"), unique=True, index=True, nullable=False)
    transaction_id: Mapped[str] = mapped_column(String(80), nullable=False)
    acquired_by: Mapped[str] = mapped_column(String(120), nullable=False)
    lease_expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)
    project: Mapped[ReviewedProject] = relationship()


class EngineeringGraphVersion(Base):
    __tablename__ = "engineering_graph_versions"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("reviewed_projects.id", ondelete="CASCADE"), index=True, nullable=False)
    version_number: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    commit_sha: Mapped[str | None] = mapped_column(String(80), nullable=True)
    is_current: Mapped[bool] = mapped_column(Boolean, default=True, index=True, nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="ACTIVE")
    node_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    edge_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    metadata_json: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    project: Mapped[ReviewedProject] = relationship(back_populates="graph_versions")
    nodes: Mapped[list["EngineeringGraphNode"]] = relationship(back_populates="version", cascade="all, delete-orphan")
    edges: Mapped[list["EngineeringGraphEdge"]] = relationship(back_populates="version", cascade="all, delete-orphan")


class EngineeringGraphNode(Base):
    __tablename__ = "engineering_graph_nodes"
    __table_args__ = (UniqueConstraint("version_id", "canonical_id", name="uq_graph_nodes_version_canonical"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("reviewed_projects.id", ondelete="CASCADE"), index=True, nullable=False)
    version_id: Mapped[int] = mapped_column(ForeignKey("engineering_graph_versions.id", ondelete="CASCADE"), index=True, nullable=False)
    canonical_id: Mapped[str] = mapped_column(String(300), index=True, nullable=False)
    entity_type: Mapped[str] = mapped_column(String(60), index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    qualified_name: Mapped[str] = mapped_column(String(300), nullable=False)
    file_path: Mapped[str] = mapped_column(String(500), nullable=False, index=True)
    start_line: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    end_line: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    node_metadata: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    version: Mapped[EngineeringGraphVersion] = relationship(back_populates="nodes")


class EngineeringGraphEdge(Base):
    __tablename__ = "engineering_graph_edges"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("reviewed_projects.id", ondelete="CASCADE"), index=True, nullable=False)
    version_id: Mapped[int] = mapped_column(ForeignKey("engineering_graph_versions.id", ondelete="CASCADE"), index=True, nullable=False)
    source_canonical_id: Mapped[str] = mapped_column(String(300), index=True, nullable=False)
    target_canonical_id: Mapped[str] = mapped_column(String(300), index=True, nullable=False)
    rel_type: Mapped[str] = mapped_column(String(60), index=True, nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=1.0)
    evidence_location: Mapped[str | None] = mapped_column(String(500), nullable=True)
    analyzer_source: Mapped[str] = mapped_column(String(80), nullable=False, default="ast")
    provenance: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    version: Mapped[EngineeringGraphVersion] = relationship(back_populates="edges")


class EngineeringIdentityTransition(Base):
    __tablename__ = "engineering_identity_transitions"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("reviewed_projects.id", ondelete="CASCADE"), index=True, nullable=False)
    from_version_id: Mapped[int | None] = mapped_column(ForeignKey("engineering_graph_versions.id", ondelete="CASCADE"), index=True, nullable=True)
    to_version_id: Mapped[int] = mapped_column(ForeignKey("engineering_graph_versions.id", ondelete="CASCADE"), index=True, nullable=False)
    old_canonical_id: Mapped[str] = mapped_column(String(300), index=True, nullable=False)
    new_canonical_id: Mapped[str] = mapped_column(String(300), index=True, nullable=False)
    transition_type: Mapped[str] = mapped_column(String(50), nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=1.0)
    evidence: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    from_version: Mapped[EngineeringGraphVersion | None] = relationship(foreign_keys=[from_version_id])
    to_version: Mapped[EngineeringGraphVersion] = relationship(foreign_keys=[to_version_id])


class EngineeringGraphUpdateJournal(Base):
    __tablename__ = "engineering_graph_update_journals"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("reviewed_projects.id", ondelete="CASCADE"), index=True, nullable=False)
    version_id: Mapped[int] = mapped_column(ForeignKey("engineering_graph_versions.id", ondelete="CASCADE"), index=True, nullable=False)
    stage: Mapped[str] = mapped_column(String(50), nullable=False)
    manifest: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    version: Mapped[EngineeringGraphVersion] = relationship()


class PredictiveDatasetRecord(Base):
    __tablename__ = "predictive_datasets"
    id: Mapped[int] = mapped_column(primary_key=True)
    dataset_id: Mapped[str] = mapped_column(String(100), unique=True, index=True, nullable=False)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("reviewed_projects.id", ondelete="CASCADE"), index=True, nullable=True)
    dataset_version: Mapped[str] = mapped_column(String(50), nullable=False, default="v1.0.0")
    provenance_classification: Mapped[str] = mapped_column(String(50), nullable=False, default="CURATED_REAL")
    label_source: Mapped[str] = mapped_column(String(100), nullable=False)
    label_confidence: Mapped[float] = mapped_column(Float, nullable=False, default=1.0)
    time_range_start: Mapped[str | None] = mapped_column(String(50), nullable=True)
    time_range_end: Mapped[str | None] = mapped_column(String(50), nullable=True)
    sample_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    feature_schema_version: Mapped[str] = mapped_column(String(50), nullable=False, default="v1.0.0")
    metadata_json: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    project: Mapped[ReviewedProject | None] = relationship()


class PredictiveModelRecord(Base):
    __tablename__ = "predictive_models"
    id: Mapped[int] = mapped_column(primary_key=True)
    model_id: Mapped[str] = mapped_column(String(100), unique=True, index=True, nullable=False)
    model_version: Mapped[str] = mapped_column(String(50), nullable=False)
    prediction_task: Mapped[str] = mapped_column(String(80), index=True, nullable=False)
    algorithm: Mapped[str] = mapped_column(String(80), nullable=False)
    training_dataset_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    feature_schema_version: Mapped[str] = mapped_column(String(50), nullable=False, default="v1.0.0")
    status: Mapped[str] = mapped_column(String(50), nullable=False, default="PRODUCTION")
    evaluation_metrics: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    artifact_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    artifact_sha256: Mapped[str | None] = mapped_column(String(80), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)


class PredictivePredictionRecord(Base):
    __tablename__ = "predictive_predictions"
    id: Mapped[int] = mapped_column(primary_key=True)
    prediction_id: Mapped[str] = mapped_column(String(100), unique=True, index=True, nullable=False)
    project_id: Mapped[int] = mapped_column(ForeignKey("reviewed_projects.id", ondelete="CASCADE"), index=True, nullable=False)
    target_entity: Mapped[str] = mapped_column(String(500), index=True, nullable=False)
    prediction_task: Mapped[str] = mapped_column(String(80), index=True, nullable=False)
    prediction_horizon: Mapped[str] = mapped_column(String(50), nullable=False, default="NEXT_CHANGE")
    model_id: Mapped[str] = mapped_column(String(100), nullable=False)
    model_version: Mapped[str] = mapped_column(String(50), nullable=False)
    dataset_version: Mapped[str] = mapped_column(String(50), nullable=False, default="v1.0.0")
    feature_schema_version: Mapped[str] = mapped_column(String(50), nullable=False, default="v1.0.0")
    state: Mapped[str] = mapped_column(String(50), nullable=False, default="PREDICTION_AVAILABLE")
    predicted_outcome: Mapped[str] = mapped_column(String(200), nullable=False)
    probability: Mapped[float | None] = mapped_column(Float, nullable=True)
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    supporting_evidence: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    explanation: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    limitations: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    project: Mapped[ReviewedProject] = relationship()
    feedback: Mapped[list["PredictiveFeedbackRecord"]] = relationship(back_populates="prediction", cascade="all, delete-orphan")


class PredictiveFeedbackRecord(Base):
    __tablename__ = "predictive_feedback"
    id: Mapped[int] = mapped_column(primary_key=True)
    prediction_id: Mapped[str] = mapped_column(ForeignKey("predictive_predictions.prediction_id", ondelete="CASCADE"), index=True, nullable=False)
    project_id: Mapped[int] = mapped_column(ForeignKey("reviewed_projects.id", ondelete="CASCADE"), index=True, nullable=False)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    feedback_category: Mapped[str] = mapped_column(String(50), nullable=False)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    prediction: Mapped[PredictivePredictionRecord] = relationship(back_populates="feedback")
    project: Mapped[ReviewedProject] = relationship()


# =====================================================================
# Phase 5.1: Autonomous Remediation Orchestrator Persistence Models
# =====================================================================


class RemediationWorkflowRecord(Base):
    __tablename__ = "remediation_workflows"

    id: Mapped[int] = mapped_column(primary_key=True)
    workflow_id: Mapped[str] = mapped_column(String(80), unique=True, index=True, nullable=False)
    project_id: Mapped[int] = mapped_column(ForeignKey("reviewed_projects.id", ondelete="CASCADE"), index=True, nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(80), index=True, nullable=False)
    state: Mapped[str] = mapped_column(String(50), index=True, nullable=False, default="DISCOVERED")
    risk_level: Mapped[str] = mapped_column(String(20), nullable=False, default="MEDIUM")
    approval_policy: Mapped[str] = mapped_column(String(50), nullable=False, default="REQUIRE_HUMAN")
    idempotency_key: Mapped[str] = mapped_column(String(120), unique=True, index=True, nullable=False)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Concurrency and lease governance
    version_id: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    lease_holder: Mapped[str | None] = mapped_column(String(120), nullable=True)
    worker_instance_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    fencing_token: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # Retry and timeout handling
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_retries: Mapped[int] = mapped_column(Integer, nullable=False, default=3)

    # Active pointers
    active_plan_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    active_candidate_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    active_transaction_id: Mapped[str | None] = mapped_column(String(80), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)

    project: Mapped[ReviewedProject] = relationship(back_populates="remediation_workflows")
    workflow_findings: Mapped[list["RemediationWorkflowFinding"]] = relationship(back_populates="workflow", cascade="all, delete-orphan")
    hypotheses: Mapped[list["RemediationRootCauseHypothesisRecord"]] = relationship(back_populates="workflow", cascade="all, delete-orphan")
    clusters: Mapped[list["RemediationFindingClusterRecord"]] = relationship(back_populates="workflow", cascade="all, delete-orphan")
    plans: Mapped[list["RemediationPlanRecord"]] = relationship(back_populates="workflow", cascade="all, delete-orphan")
    candidates: Mapped[list["RemediationCandidateRecord"]] = relationship(back_populates="workflow", cascade="all, delete-orphan")
    approvals: Mapped[list["RemediationApprovalRecord"]] = relationship(back_populates="workflow", cascade="all, delete-orphan")
    audit_events: Mapped[list["RemediationAuditEvent"]] = relationship(back_populates="workflow", passive_deletes=True)
    outbox_events: Mapped[list["RemediationOutboxEvent"]] = relationship(back_populates="workflow", cascade="all, delete-orphan")


class RemediationRootCauseHypothesisRecord(Base):
    __tablename__ = "remediation_root_cause_hypotheses"

    id: Mapped[int] = mapped_column(primary_key=True)
    hypothesis_id: Mapped[str] = mapped_column(String(80), unique=True, index=True, nullable=False)
    workflow_id: Mapped[str] = mapped_column(ForeignKey("remediation_workflows.workflow_id", ondelete="CASCADE"), index=True, nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(80), index=True, nullable=False)
    project_id: Mapped[int] = mapped_column(ForeignKey("reviewed_projects.id", ondelete="CASCADE"), index=True, nullable=False)
    category: Mapped[str] = mapped_column(String(80), nullable=False)
    status: Mapped[str] = mapped_column(String(40), nullable=False, default="INFERRED")
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    explanation: Mapped[str] = mapped_column(Text, nullable=False)
    supporting_evidence: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    contradicting_evidence: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    affected_files: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    affected_symbols: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    related_finding_ids: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    confidence_score: Mapped[float] = mapped_column(Float, nullable=False, default=0.5)
    evidence_completeness: Mapped[float] = mapped_column(Float, nullable=False, default=0.5)
    verification_requirements: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    provenance: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)

    @property
    def evidence_completeness_score(self) -> float:
        return self.evidence_completeness

    workflow: Mapped[RemediationWorkflowRecord] = relationship(back_populates="hypotheses")


class RemediationFindingClusterRecord(Base):
    __tablename__ = "remediation_finding_clusters"

    id: Mapped[int] = mapped_column(primary_key=True)
    cluster_id: Mapped[str] = mapped_column(String(80), unique=True, index=True, nullable=False)
    workflow_id: Mapped[str] = mapped_column(ForeignKey("remediation_workflows.workflow_id", ondelete="CASCADE"), index=True, nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(80), index=True, nullable=False)
    project_id: Mapped[int] = mapped_column(ForeignKey("reviewed_projects.id", ondelete="CASCADE"), index=True, nullable=False)
    primary_finding_id: Mapped[int] = mapped_column(Integer, nullable=False)
    cluster_name: Mapped[str] = mapped_column(String(200), nullable=False)
    thematic_category: Mapped[str] = mapped_column(String(80), nullable=False)
    correlation_rationale: Mapped[str] = mapped_column(Text, nullable=False)
    confidence_score: Mapped[float] = mapped_column(Float, nullable=False, default=0.8)
    is_manually_adjusted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)

    workflow: Mapped[RemediationWorkflowRecord] = relationship(back_populates="clusters")
    cluster_findings: Mapped[list["RemediationClusterFinding"]] = relationship(back_populates="cluster", cascade="all, delete-orphan")


class RemediationClusterFinding(Base):
    __tablename__ = "remediation_cluster_findings"

    id: Mapped[int] = mapped_column(primary_key=True)
    cluster_id: Mapped[str] = mapped_column(ForeignKey("remediation_finding_clusters.cluster_id", ondelete="CASCADE"), index=True, nullable=False)
    finding_id: Mapped[int] = mapped_column(ForeignKey("project_findings.id", ondelete="CASCADE"), index=True, nullable=False)
    correlation_weight: Mapped[float] = mapped_column(Float, default=1.0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)

    __table_args__ = (UniqueConstraint("cluster_id", "finding_id", name="uq_cluster_finding"),)

    cluster: Mapped[RemediationFindingClusterRecord] = relationship(back_populates="cluster_findings")
    finding: Mapped[ProjectFinding] = relationship()


class RemediationWorkflowFinding(Base):
    __tablename__ = "remediation_workflow_findings"

    id: Mapped[int] = mapped_column(primary_key=True)
    workflow_id: Mapped[str] = mapped_column(ForeignKey("remediation_workflows.workflow_id", ondelete="CASCADE"), index=True, nullable=False)
    finding_id: Mapped[int] = mapped_column(ForeignKey("project_findings.id", ondelete="CASCADE"), index=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)

    __table_args__ = (UniqueConstraint("workflow_id", "finding_id", name="uq_remediation_workflow_finding"),)

    workflow: Mapped[RemediationWorkflowRecord] = relationship(back_populates="workflow_findings")
    finding: Mapped[ProjectFinding] = relationship()


class RemediationPlanRecord(Base):
    __tablename__ = "remediation_plans"

    id: Mapped[int] = mapped_column(primary_key=True)
    plan_id: Mapped[str] = mapped_column(String(80), unique=True, index=True, nullable=False)
    workflow_id: Mapped[str] = mapped_column(ForeignKey("remediation_workflows.workflow_id", ondelete="CASCADE"), index=True, nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(80), index=True, nullable=False)
    project_id: Mapped[int] = mapped_column(ForeignKey("reviewed_projects.id", ondelete="CASCADE"), index=True, nullable=False)
    strategy_name: Mapped[str] = mapped_column(String(100), nullable=False, default="TARGETED_FIX")
    strategy_description: Mapped[str | None] = mapped_column(Text, nullable=True)
    target_findings: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    affected_files: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    root_cause_reference: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    proposed_changes_summary: Mapped[str] = mapped_column(Text, nullable=False)
    regression_risks: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    required_tests: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    rollback_strategy: Mapped[str] = mapped_column(String(100), nullable=False, default="MULTI_FILE_JOURNAL_RESTORE")
    risk_assessment: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    plan_score: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    score_breakdown: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    ranking_explanation: Mapped[str | None] = mapped_column(Text, nullable=True)
    approval_tier_required: Mapped[str] = mapped_column(String(50), default="REQUIRE_HUMAN", nullable=False)
    estimated_complexity: Mapped[str] = mapped_column(String(30), default="MEDIUM", nullable=False)
    is_preferred: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    abstain_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)

    workflow: Mapped[RemediationWorkflowRecord] = relationship(back_populates="plans")


class RemediationCandidateRecord(Base):
    __tablename__ = "remediation_candidates"

    id: Mapped[int] = mapped_column(primary_key=True)
    candidate_id: Mapped[str] = mapped_column(String(80), unique=True, index=True, nullable=False)
    workflow_id: Mapped[str] = mapped_column(ForeignKey("remediation_workflows.workflow_id", ondelete="CASCADE"), index=True, nullable=False)
    plan_id: Mapped[str] = mapped_column(String(80), index=True, nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(80), index=True, nullable=False)
    project_id: Mapped[int] = mapped_column(ForeignKey("reviewed_projects.id", ondelete="CASCADE"), index=True, nullable=False)
    strategy: Mapped[str] = mapped_column(String(50), nullable=False)
    diff_unified: Mapped[str] = mapped_column(Text, nullable=False)
    diff_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    files_manifest: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    lifecycle_state: Mapped[str] = mapped_column(String(50), nullable=False, default="GENERATED")
    candidate_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    base_commit_sha: Mapped[str | None] = mapped_column(String(80), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)

    @property
    def clean_diff(self) -> str:
        if not self.diff_unified:
            return ""
        lines = self.diff_unified.splitlines(keepends=True)
        start_idx = 0
        for idx, line in enumerate(lines):
            if line.startswith("--- "):
                start_idx = idx
                break
        return "".join(lines[start_idx:])

    @property
    def is_execution_eligible(self) -> bool:
        return False

    @property
    def verification_status(self) -> str:
        if self.verifications:
            latest = sorted(self.verifications, key=lambda v: v.created_at, reverse=True)[0]
            return latest.status
        if self.lifecycle_state == "VERIFIED":
            return "VERIFIED"
        return "UNVERIFIED_AWAITING_PHASE_5_3"

    workflow: Mapped[RemediationWorkflowRecord] = relationship(back_populates="candidates")
    verifications: Mapped[list["RemediationVerificationRecord"]] = relationship(back_populates="candidate", cascade="all, delete-orphan")
    approvals: Mapped[list["RemediationApprovalRecord"]] = relationship(back_populates="candidate", cascade="all, delete-orphan")


class RemediationVerificationRecord(Base):
    __tablename__ = "remediation_verifications"

    id: Mapped[int] = mapped_column(primary_key=True)
    verification_id: Mapped[str] = mapped_column(String(80), unique=True, index=True, nullable=False)
    candidate_id: Mapped[str] = mapped_column(ForeignKey("remediation_candidates.candidate_id", ondelete="CASCADE"), index=True, nullable=False)
    workflow_id: Mapped[str] = mapped_column(ForeignKey("remediation_workflows.workflow_id", ondelete="CASCADE"), index=True, nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(80), index=True, nullable=False)
    candidate_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    base_commit_sha: Mapped[str | None] = mapped_column(String(80), nullable=True)
    candidate_diff_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    sandbox_image_digest: Mapped[str | None] = mapped_column(String(120), nullable=True)
    policy_version: Mapped[str] = mapped_column(String(50), nullable=False, default="1.0.0")
    verification_mode: Mapped[str] = mapped_column(String(50), nullable=False, default="VERIFICATION_INCOMPLETE")
    base_source_tree_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    verifier_versions: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    status: Mapped[str] = mapped_column(String(50), nullable=False)
    stages_executed: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    stage_results: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    baseline_comparison: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    resource_metrics: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    failure_reasons: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    regressions_detected: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    tests_passed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tests_failed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    candidate: Mapped[RemediationCandidateRecord] = relationship(back_populates="verifications")


class RemediationApprovalRecord(Base):
    __tablename__ = "remediation_approvals"

    id: Mapped[int] = mapped_column(primary_key=True)
    approval_id: Mapped[str] = mapped_column(String(80), unique=True, index=True, nullable=False)
    workflow_id: Mapped[str] = mapped_column(ForeignKey("remediation_workflows.workflow_id", ondelete="CASCADE"), index=True, nullable=False)
    candidate_id: Mapped[str] = mapped_column(ForeignKey("remediation_candidates.candidate_id", ondelete="CASCADE"), index=True, nullable=False)
    candidate_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    base_commit_sha: Mapped[str | None] = mapped_column(String(80), nullable=True)
    patch_content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    target_finding_ids: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    approval_context_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    tenant_id: Mapped[str] = mapped_column(String(80), index=True, nullable=False)
    project_id: Mapped[int] = mapped_column(ForeignKey("reviewed_projects.id", ondelete="CASCADE"), index=True, nullable=False)
    approving_actor: Mapped[str] = mapped_column(String(120), nullable=False)
    decision: Mapped[str] = mapped_column(String(30), nullable=False)
    risk_classification: Mapped[str] = mapped_column(String(20), nullable=False)
    approval_policy: Mapped[str] = mapped_column(String(50), nullable=False)
    decision_rationale: Mapped[str] = mapped_column(Text, nullable=False)
    is_valid: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    revoked_by: Mapped[str | None] = mapped_column(String(120), nullable=True)
    revocation_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)

    # Phase 5.4.1 Cryptographic Binding and Immutable Governance
    schema_version: Mapped[str] = mapped_column(String(20), nullable=False, default="2.0")
    state: Mapped[str] = mapped_column(String(40), nullable=False, default="APPROVED")
    clean_diff_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    base_source_tree_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    affected_files: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    verification_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    verification_outcome: Mapped[str | None] = mapped_column(String(50), nullable=True)
    verification_policy_version: Mapped[str | None] = mapped_column(String(50), nullable=True, default="1.0.0")
    approval_policy_version: Mapped[str] = mapped_column(String(50), nullable=False, default="1.0.0")
    required_approval_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    approvals_received: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    requested_by: Mapped[str | None] = mapped_column(String(120), nullable=True)
    requested_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    consumed_by_transaction_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    version_id: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    canonical_context_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    @property
    def is_expired(self) -> bool:
        if self.expires_at is None:
            return False
        now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
        return self.expires_at < now_naive

    workflow: Mapped[RemediationWorkflowRecord] = relationship(back_populates="approvals")
    candidate: Mapped[RemediationCandidateRecord] = relationship(back_populates="approvals")


class RemediationAuditEvent(Base):
    __tablename__ = "remediation_audit_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[str] = mapped_column(String(80), unique=True, index=True, nullable=False)
    original_workflow_id: Mapped[str] = mapped_column(String(80), index=True, nullable=False)
    workflow_id: Mapped[str | None] = mapped_column(ForeignKey("remediation_workflows.workflow_id", ondelete="SET NULL"), index=True, nullable=True)
    tenant_id: Mapped[str] = mapped_column(String(80), index=True, nullable=False)
    project_id: Mapped[int] = mapped_column(ForeignKey("reviewed_projects.id", ondelete="CASCADE"), index=True, nullable=False)
    sequence_number: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    prev_event_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="GENESIS")
    event_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    from_state: Mapped[str | None] = mapped_column(String(50), nullable=True)
    to_state: Mapped[str] = mapped_column(String(50), nullable=False)
    action: Mapped[str] = mapped_column(String(80), nullable=False)
    actor: Mapped[str] = mapped_column(String(120), nullable=False)
    event_payload: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)

    __table_args__ = (UniqueConstraint("original_workflow_id", "sequence_number", name="uq_remediation_audit_seq"),)

    workflow: Mapped[RemediationWorkflowRecord | None] = relationship(back_populates="audit_events")


class RemediationOutboxEvent(Base):
    __tablename__ = "remediation_outbox_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[str] = mapped_column(String(80), unique=True, index=True, nullable=False)
    workflow_id: Mapped[str] = mapped_column(ForeignKey("remediation_workflows.workflow_id", ondelete="CASCADE"), index=True, nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(80), index=True, nullable=False)
    event_type: Mapped[str] = mapped_column(String(80), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="PENDING")
    locked_by: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)

    workflow: Mapped[RemediationWorkflowRecord] = relationship(back_populates="outbox_events")


