"""Database models using SQLModel.

These models are the source of truth for the schema. Database migrations
are generated from these definitions using `alembic revision --autogenerate`,
then reviewed and committed. See README Migrations section for workflow.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import Enum
from typing import Optional

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlmodel import Field, SQLModel

from session_policy import DEFAULT_SESSION_DURATION_MINUTES


class ProlificStudyStatus(str, Enum):
    """Prolific study lifecycle states."""

    UNPUBLISHED = "UNPUBLISHED"
    PUBLISHING = "PUBLISHING"
    ACTIVE = "ACTIVE"
    SCHEDULED = "SCHEDULED"
    PAUSED = "PAUSED"
    AWAITING_REVIEW = "AWAITING_REVIEW"
    COMPLETED = "COMPLETED"

    @classmethod
    def _missing_(cls, value: object) -> "ProlificStudyStatus | None":
        # Prolific's API returns some statuses space-separated (e.g.
        # "AWAITING REVIEW") while our members use underscores. Normalize
        # before giving up so a STOP transition or status refresh doesn't
        # raise ValueError on the space form. Unknown values still fall
        # through to the standard ValueError.
        if isinstance(value, str):
            normalized = value.strip().upper().replace(" ", "_")
            for member in cls:
                if member.value == normalized:
                    return member
        return None


ROUND_TERMINAL_STATUSES = frozenset(
    {ProlificStudyStatus.AWAITING_REVIEW, ProlificStudyStatus.COMPLETED}
)


class StudyFlag(str, Enum):
    """What a study exposes raters to. Any combination is allowed; what each
    one means for Prolific, prescreeners, consent and debrief is tabled in
    services/terms/flags.py."""

    # Deeply personal or potentially distressing topics (Prolific: "sensitive").
    SENSITIVE = "sensitive"
    # Graphic, violent, sexual or otherwise egregious material (Prolific: "explicit").
    EXPLICIT = "explicit"
    # Raters are misled about some element of the study, which a debrief must undo.
    DECEPTION = "deception"


class ExperimentStatus(str, Enum):
    """Experiment lifecycle states.

    DRAFT     — freshly created or piloting; all config editable.
    LAUNCH    — first main round created; experiment-level config is frozen.
    FINISHED  — terminal (no more rounds); becomes selectable as an exclusion
                source for other experiments.
    """

    DRAFT = "DRAFT"
    LAUNCH = "LAUNCH"
    FINISHED = "FINISHED"


class StepType(str, Enum):
    """Assistance interaction step types."""

    NONE = "none"  # method produced no assistance (terminal)
    DISPLAY = "display"  # show static content to the rater (terminal)
    ASK_INPUT = "ask_input"  # ask the rater a sub-question, then call advance()
    COMPLETE = "complete"  # multi-turn interaction finished, show final result (terminal)
    SKIP = "skip"  # unrecoverable error mid-session; question skipped for retry later (terminal)


class Experiment(SQLModel, table=True):
    __tablename__ = "experiments"

    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(sa_column=Column(String(255), nullable=False))
    internal_name: Optional[str] = Field(
        default=None,
        sa_column=Column(String(255), nullable=True),
    )
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_column=Column(
            DateTime(timezone=True),
            nullable=False,
            server_default=text("CURRENT_TIMESTAMP"),
        ),
    )
    num_ratings_per_question: int = Field(
        default=3,
        sa_column=Column(Integer, nullable=False, server_default=text("3")),
    )
    # How long each rater gets, in minutes. Every other clock in a session —
    # the grace window, the token TTL, the per-question reservation — is
    # derived from this one number in session_policy.py. Defaults to
    # the 60 minutes that used to be hard-coded.
    session_duration_minutes: int = Field(
        default=DEFAULT_SESSION_DURATION_MINUTES,
        sa_column=Column(Integer, nullable=False, server_default=text("60")),
    )
    prolific_completion_url: Optional[str] = Field(
        default=None,
        sa_column=Column(String(2048), nullable=True),
    )
    assistance_method: str = Field(
        default="none",
        sa_column=Column(String(64), nullable=False, server_default=text("'none'")),
    )
    assistance_params: Optional[str] = Field(
        default=None,
        sa_column=Column(Text, nullable=True),
    )  # JSON-encoded method-specific parameters
    description: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))
    system_prompt: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))
    # Per-question framing. `human_prompt_prefix` is rendered above the question text,
    # `human_prompt_suffix` below it. Either or both may be set; the AI's analogue is
    # the system message append handled via `system_prompt`.
    human_prompt_prefix: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))
    human_prompt_suffix: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))
    # Rater terms. `study_flags` is a JSON list of StudyFlag values (any
    # combination); what each flag means for Prolific, prescreeners, consent
    # and debrief is tabled in services/terms/flags.py. The details are
    # required for a sensitive or explicit study: sent to Prolific, prepended
    # to the study description, and rendered into the warned consent text.
    # The two ids pin the archived statement versions from the first publish
    # on, so every rater in a study saw the same text.
    study_flags: list[str] = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=False, server_default=text("'[]'")),
    )
    content_warning_details: Optional[str] = Field(
        default=None, sa_column=Column(Text, nullable=True)
    )
    consent_statement_id: Optional[int] = Field(
        default=None,
        sa_column=Column(
            Integer, ForeignKey("terms_statements.id", ondelete="RESTRICT"), nullable=True
        ),
    )
    debrief_statement_id: Optional[int] = Field(
        default=None,
        sa_column=Column(
            Integer, ForeignKey("terms_statements.id", ondelete="RESTRICT"), nullable=True
        ),
    )
    # Render question text, context and the prompt prefix/suffix as Markdown on
    # the rater card.
    is_markdown: bool = Field(
        default=False,
        sa_column=Column(Boolean, nullable=False, server_default=text("false")),
    )
    # Render TeX between math delimiters ($…$, $$…$$, \(…\), \[…\]) on the
    # rater card. Opt-in: other datasets use "$" for money.
    render_math: bool = Field(
        default=False,
        sa_column=Column(Boolean, nullable=False, server_default=text("false")),
    )
    # The one rater restriction, with two effects: the instruction screen says
    # internet and AI tools are strictly forbidden (the study's own built-in
    # assistance is exempt), and the rating screen blocks select, copy, cut
    # and paste. The retired `block_copy_paste` column is still in the table,
    # unmapped, until a later migration drops it: the release before this one
    # selects it, so dropping it here would break that release mid-deploy.
    forbid_outside_tools: bool = Field(
        default=False,
        sa_column=Column(Boolean, nullable=False, server_default=text("false")),
    )
    prolific_pool: Optional[str] = Field(
        default=None,
        sa_column=Column(String(255), nullable=True),
    )
    # Prolific participant group ID that collects everyone who joins this
    # experiment. Populated lazily on first rater entry. Used as the source
    # for `excluded_experiment_ids` blocklists on later experiments.
    prolific_participant_group_id: Optional[str] = Field(
        default=None,
        sa_column=Column(String(64), nullable=True),
    )
    status: ExperimentStatus = Field(
        default=ExperimentStatus.DRAFT,
        sa_column=Column(
            String(16),
            nullable=False,
            server_default=text("'DRAFT'"),
        ),
    )
    # Soft-archive flag, orthogonal to `status`. Non-null timestamp means the
    # experiment is archived: hidden from the default admin list but not
    # deleted. Reversible via unarchive (sets this back to NULL).
    archived_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
    )
    # Optional — ungrouped experiments are valid (scratch / pilot). RESTRICT
    # so deleting a group with experiments attached is a clean 409, not a
    # silent ungroup.
    group_id: Optional[int] = Field(
        default=None,
        sa_column=Column(
            Integer,
            ForeignKey("experiment_groups.id", ondelete="RESTRICT"),
            nullable=True,
            index=True,
        ),
    )


class Question(SQLModel, table=True):
    __tablename__ = "questions"

    id: Optional[int] = Field(default=None, primary_key=True)
    experiment_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("experiments.id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    question_id: str = Field(sa_column=Column(String(255), nullable=False))
    question_text: str = Field(sa_column=Column(Text, nullable=False))
    gt_answer: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))
    options: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))
    question_type: str = Field(
        default="MC",
        sa_column=Column(String(16), nullable=False, server_default=text("'MC'")),
    )
    extra_data: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))
    # The stimulus as a JSON list of text and image blocks (services/media),
    # when it carries more than text. NULL means question_text is all there is.
    content: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))
    parent_question_id: Optional[int] = Field(
        default=None,
        sa_column=Column(
            Integer,
            ForeignKey("questions.id", ondelete="CASCADE"),
            nullable=True,
        ),
    )
    # Questions sharing a key are related (e.g. the vulnerable and patched
    # versions of one function), so a rater is served at most one of them.
    # NULL opts the question out.
    exclusion_key: Optional[str] = Field(default=None, sa_column=Column(String(255), nullable=True))


class Rater(SQLModel, table=True):
    __tablename__ = "raters"
    __table_args__ = (
        UniqueConstraint(
            "prolific_id",
            "experiment_id",
            name="uq_rater_prolific_experiment",
        ),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    queue_revision: int = Field(
        default=0, sa_column=Column(Integer, nullable=False, server_default=text("0"))
    )
    queue_mode: bool = Field(
        default=False, sa_column=Column(Boolean, nullable=False, server_default=text("false"))
    )
    prolific_id: str = Field(sa_column=Column(String(64), nullable=False))
    study_id: Optional[str] = Field(
        default=None,
        sa_column=Column(String(128), nullable=True),
    )  # Prolific STUDY_ID
    session_id: Optional[str] = Field(
        default=None,
        sa_column=Column(String(128), nullable=True),
    )  # Prolific SESSION_ID
    experiment_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("experiments.id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    session_start: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_column=Column(
            DateTime(timezone=True),
            nullable=False,
            server_default=text("CURRENT_TIMESTAMP"),
        ),
    )
    session_end: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
    )
    is_active: bool = Field(
        default=True,
        sa_column=Column(Boolean, nullable=False, server_default=text("true")),
    )
    is_preview: bool = Field(
        default=False,
        sa_column=Column(Boolean, nullable=False, server_default=text("false")),
    )
    # True when the session was closed out by the clock rather than by the
    # rater finishing. Without it a timeout and a clean finish leave identical
    # rows, and "how often does the hour bite?" is unanswerable (issue #102).
    timed_out: bool = Field(
        default=False,
        sa_column=Column(Boolean, nullable=False, server_default=text("false")),
    )
    # What the rater wrote on the optional feedback screen after their last
    # question. NULL when they skipped it.
    feedback: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))


class Rating(SQLModel, table=True):
    __tablename__ = "ratings"
    __table_args__ = (
        UniqueConstraint(
            "question_id",
            "rater_id",
            name="uq_rating_question_rater",
        ),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    question_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("questions.id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    rater_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("raters.id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    assistance_session_id: Optional[int] = Field(
        default=None,
        sa_column=Column(
            Integer,
            ForeignKey("assistance_sessions.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    answer: str = Field(sa_column=Column(Text, nullable=False))
    confidence: int = Field(sa_column=Column(Integer, nullable=False))
    time_started: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    time_submitted: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_column=Column(
            DateTime(timezone=True),
            nullable=False,
            server_default=text("CURRENT_TIMESTAMP"),
        ),
    )


class QuestionAssignment(SQLModel, table=True):
    """In-flight reservation of one rating slot on a question for a rater.

    Created when a question is served, marked complete when the rating is
    submitted. A live assignment (not completed, not expired) counts toward
    the question's rating target during selection, so concurrent raters
    can't all be handed the same remaining slot. Expiry frees slots held by
    abandoned sessions; a rating submitted after expiry is still accepted.
    """

    __tablename__ = "question_assignments"
    __table_args__ = (
        UniqueConstraint(
            "question_id",
            "rater_id",
            name="uq_assignment_question_rater",
        ),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    question_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("questions.id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    rater_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("raters.id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    generation: int = Field(
        default=1, sa_column=Column(Integer, nullable=False, server_default=text("1"))
    )
    activated_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
    assigned_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_column=Column(
            DateTime(timezone=True),
            nullable=False,
            server_default=text("CURRENT_TIMESTAMP"),
        ),
    )
    expires_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    completed_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
    )


class ExperimentRound(SQLModel, table=True):
    """Tracks each Prolific study launched for an experiment."""

    __tablename__ = "experiment_rounds"
    __table_args__ = (
        UniqueConstraint(
            "experiment_id",
            "round_number",
            name="uq_experiment_round_number",
        ),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    experiment_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("experiments.id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    round_number: int = Field(
        sa_column=Column(Integer, nullable=False)
    )  # 0 = pilot, 1+ = main rounds
    prolific_study_id: str = Field(sa_column=Column(String(128), nullable=False))
    prolific_study_status: ProlificStudyStatus = Field(sa_column=Column(String(32), nullable=False))
    description: str = Field(sa_column=Column(Text, nullable=False))
    estimated_completion_time: int = Field(sa_column=Column(Integer, nullable=False))
    reward: int = Field(sa_column=Column(Integer, nullable=False))
    device_compatibility: str = Field(
        sa_column=Column(String(256), nullable=False)
    )  # JSON-encoded list, e.g. '["desktop"]'
    study_label: Optional[str] = Field(
        default=None,
        sa_column=Column(String(64), nullable=True),
    )
    screeners: Optional[str] = Field(
        default=None,
        sa_column=Column(String(256), nullable=True),
    )  # JSON-encoded list, e.g. '["ai_taskers", "fact_checkers"]'
    excluded_experiment_ids: Optional[str] = Field(
        default=None,
        sa_column=Column(Text, nullable=True),
    )  # JSON-encoded list of experiment IDs whose participant groups block this round
    places_requested: int = Field(sa_column=Column(Integer, nullable=False))
    # The pilot check run the admin launched against, and who acknowledged
    # launching past a missing, stale or failing one (docs/pilot-check.md).
    # Both NULL when the gate was off or the run was clean.
    pilot_check_run_id: Optional[int] = Field(
        default=None,
        sa_column=Column(
            Integer,
            ForeignKey("pilot_check_runs.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    pilot_check_acknowledged_by: Optional[str] = Field(
        default=None,
        sa_column=Column(String(255), nullable=True),
    )
    # Prolific's own `total_cost` for this round's study, in the workspace
    # currency's minor units. This is the full charge Prolific's study page
    # totals: rewards + platform fee + VAT on that fee. Captured on Prolific
    # sync; NULL until first sync.
    total_cost: Optional[int] = Field(
        default=None,
        sa_column=Column(Integer, nullable=True),
    )
    # Prolific submission counts for this round's study, tallied from the
    # submission statuses on Prolific sync. "Completed" means the rater
    # submitted the study (awaiting review or approved); "in progress" means
    # they hold a place and are still working. Returned and timed-out
    # submissions release their place, so they count toward neither. NULL until
    # first sync; places still open = places_requested minus both.
    submissions_completed: Optional[int] = Field(
        default=None,
        sa_column=Column(Integer, nullable=True),
    )
    submissions_in_progress: Optional[int] = Field(
        default=None,
        sa_column=Column(Integer, nullable=True),
    )
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_column=Column(
            DateTime(timezone=True),
            nullable=False,
            server_default=text("CURRENT_TIMESTAMP"),
        ),
    )


class Upload(SQLModel, table=True):
    __tablename__ = "uploads"

    id: Optional[int] = Field(default=None, primary_key=True)
    experiment_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("experiments.id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    filename: str = Field(sa_column=Column(String(512), nullable=False))
    uploaded_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_column=Column(
            DateTime(timezone=True),
            nullable=False,
            server_default=text("CURRENT_TIMESTAMP"),
        ),
    )
    question_count: int = Field(sa_column=Column(Integer, nullable=False))
    dataset_meta: Optional[str] = Field(
        default=None,
        sa_column=Column(Text, nullable=True),
    )  # JSON of the dataset metadata parsed from this upload, if any


class AssistanceSession(SQLModel, table=True):
    """Tracks the state of a multi-turn assistance interaction for a rater/question pair."""

    __tablename__ = "assistance_sessions"
    __table_args__ = (
        UniqueConstraint(
            "rater_id",
            "question_id",
            name="uq_assistance_session_rater_question",
        ),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    rater_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("raters.id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    experiment_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("experiments.id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    question_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("questions.id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    method_name: str = Field(sa_column=Column(String(64), nullable=False))
    params: Optional[str] = Field(
        default=None,
        sa_column=Column(Text, nullable=True),
    )  # JSON-encoded snapshot of experiment.assistance_params at session creation
    # NULL identifies sessions created before context snapshots were supported.
    # Null means historical/unknown, never an inferred success.
    outcome: Optional[str] = Field(default=None, sa_column=Column(String(32), nullable=True))
    context_snapshot: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))
    advance_token: Optional[str] = Field(default=None, sa_column=Column(String(32)))
    advance_expires_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
    step_type: str = Field(sa_column=Column(String(32), nullable=False))
    state: Optional[str] = Field(
        default=None,
        sa_column=Column(Text, nullable=True),
    )  # JSON-encoded backend-only state passed to advance() between turns
    payload: Optional[str] = Field(
        default=None,
        sa_column=Column(Text, nullable=True),
    )  # JSON-encoded last payload sent to frontend (used to restore UI on resume)
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_column=Column(
            DateTime(timezone=True),
            nullable=False,
            server_default=text("CURRENT_TIMESTAMP"),
        ),
    )
    updated_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_column=Column(
            DateTime(timezone=True),
            nullable=False,
            server_default=text("CURRENT_TIMESTAMP"),
        ),
    )
    is_complete: bool = Field(
        default=False,
        sa_column=Column(Boolean, nullable=False, server_default=text("false")),
    )
    # Number of steps the method has produced for this session, failed attempts
    # included; 1 once start() has run. Returned to the client with every step
    # and echoed back on advance, so a duplicate submit of an already-answered
    # step can be recognised instead of advancing the session twice.
    turn: int = Field(
        default=1,
        sa_column=Column(Integer, nullable=False, server_default=text("1")),
    )


class AssistanceEvent(SQLModel, table=True):
    """Append-only log of every call across the assistance method boundary.

    One row per start()/advance() call: what went in, what came out, how long
    it took, and what went wrong. AssistanceSession.state/payload hold only the
    *current* step; each advance overwrites them. This table keeps every step,
    so a failed or surprising session can be reconstructed after the fact, and
    what the rater was shown at each turn is recoverable for reliance analysis
    without a separate presented-candidates field.

    Rows are written by services.assistance.operations and never updated or
    deleted on their own; they go away only with their session (CASCADE).
    """

    __tablename__ = "assistance_events"

    id: Optional[int] = Field(default=None, primary_key=True)
    assistance_session_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("assistance_sessions.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_column=Column(
            DateTime(timezone=True),
            nullable=False,
            server_default=text("CURRENT_TIMESTAMP"),
        ),
    )
    # The step type the call produced.
    step_type: str = Field(sa_column=Column(String(32), nullable=False))
    # Wall-clock duration of the method call.
    latency_ms: int = Field(sa_column=Column(Integer, nullable=False))
    # JSON: {"request": {...}, "response": {...}}. request holds the inputs
    # ({"params", "retried_step_type"} on start, {"human_input", "step_type"}
    # on advance); response holds the step's payload, state, is_terminal and,
    # when set, failure_reason.
    payload: str = Field(sa_column=Column(Text, nullable=False))
    # Exception text or the method's failure_reason; null when the call succeeded.
    error: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))


class Dataset(SQLModel, table=True):
    """Identity anchor for a rating dataset.

    `name` is unique case-insensitively (functional index on lower(name), plus
    a service-layer check for a clean 409). Where the dataset comes from the
    inference pipeline, `name` matches the pipeline's card name — that is the
    cross-repo join key, so it is stored verbatim (trimmed only, internal
    punctuation/casing preserved).

    `waves` is the set of waves the dataset is scheduled for (the card's
    wave inclusion) *or* was collected in (the waves of its groups). The two
    diverge: a card can drop a wave after a collection for it has run. Which
    wave a given run was for lives on the experiment group. Maintained via the
    API for now; automated card sync is a deferred follow-up.
    """

    __tablename__ = "datasets"
    # Declared here as well as in the migration so autogenerate sees the
    # functional index in model metadata and never proposes dropping it.
    __table_args__ = (Index("uq_datasets_name_lower", text("lower(name)"), unique=True),)

    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(sa_column=Column(String(255), nullable=False))
    waves: str = Field(
        default="[]",
        sa_column=Column(Text, nullable=False, server_default=text("'[]'")),
    )  # JSON-encoded list of wave tokens, e.g. '["fall25", "sp26"]'

    # --- Dataset card (#96) -------------------------------------------------
    # Study configuration declared once per dataset, set by editing the
    # dataset (POST/PATCH /admin/datasets). All nullable: a card is filled in
    # over time, and an unfinished one is legal.
    #
    # Prefixed `card_` so a card column never reads as the same thing as the
    # `experiments` column next to it. `None` means undeclared.
    #
    # This card covers how a *study* is run. What the dataset is and how it
    # must be presented — rater instructions, prompt prefix/suffix, system
    # prompt, Prolific pool — is not here: the pipeline's DatasetCard owns it
    # and stamps it into the export, which `services/admin/uploads.py`
    # applies to the experiment. The models and per-dataset tools are absent
    # too: they change between waves, so inference-pipeline's
    # `configs/waves/<wave>.yaml` owns them.
    card_external_study_name: Optional[str] = Field(
        default=None, sa_column=Column(String(255), nullable=True)
    )
    card_internal_study_name: Optional[str] = Field(
        default=None, sa_column=Column(String(255), nullable=True)
    )
    card_study_blurb: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))
    card_estimated_completion_time: Optional[int] = Field(
        default=None, sa_column=Column(Integer, nullable=True)
    )
    card_reward: Optional[int] = Field(default=None, sa_column=Column(Integer, nullable=True))
    card_num_ratings_per_question: Optional[int] = Field(
        default=None, sa_column=Column(Integer, nullable=True)
    )
    card_study_label: Optional[str] = Field(
        default=None, sa_column=Column(String(64), nullable=True)
    )
    card_screeners: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_column=Column(
            DateTime(timezone=True),
            nullable=False,
            server_default=text("CURRENT_TIMESTAMP"),
        ),
    )


class ExperimentGroup(SQLModel, table=True):
    """Collection-run container: one dataset × one attribution wave.

    `wave` is the wave the collection run was conducted for — never a later
    wave that reuses the ratings (that reuse is recorded in the pipeline, not
    by regrouping). A later wave re-collecting the dataset is a new group. It
    is picked from the parent dataset's wave set (auto-filled when that set is
    a singleton). `dataset_id` and `wave` lock once any
    experiment in the group leaves DRAFT — same idea as the experiment
    config lock. Name stays editable (organizational).
    """

    __tablename__ = "experiment_groups"
    __table_args__ = (
        UniqueConstraint(
            "dataset_id",
            "wave",
            name="uq_experiment_groups_dataset_wave",
        ),
        # Same name on the same dataset, any casing, is the same group.
        Index(
            "uq_experiment_groups_dataset_name_lower",
            "dataset_id",
            text("lower(name)"),
            unique=True,
        ),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(sa_column=Column(String(255), nullable=False))
    dataset_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("datasets.id", ondelete="RESTRICT"),
            nullable=False,
        )
    )
    wave: str = Field(sa_column=Column(String(64), nullable=False))
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_column=Column(
            DateTime(timezone=True),
            nullable=False,
            server_default=text("CURRENT_TIMESTAMP"),
        ),
    )


class Tag(SQLModel, table=True):
    """Free-form label on an experiment (project, client, one-offs).

    Names are unique case-insensitively (functional index + service-layer
    reuse). First-seen casing is stored. Derived properties (method, wave,
    status) are never stored as tags.
    """

    __tablename__ = "tags"
    __table_args__ = (Index("uq_tags_name_lower", text("lower(name)"), unique=True),)

    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(sa_column=Column(String(64), nullable=False))
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_column=Column(
            DateTime(timezone=True),
            nullable=False,
            server_default=text("CURRENT_TIMESTAMP"),
        ),
    )


class ExperimentTag(SQLModel, table=True):
    """Many-to-many link between experiments and tags."""

    __tablename__ = "experiment_tags"

    experiment_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("experiments.id", ondelete="CASCADE"),
            primary_key=True,
        )
    )
    tag_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("tags.id", ondelete="CASCADE"),
            primary_key=True,
        )
    )


class ApiKey(SQLModel, table=True):
    """A bearer credential for programmatic clients.

    Every key reads the /api/v1 API. An ``admin``-scoped key also passes the
    /api/admin gate (`require_admin`), so a CLI such as the inference
    pipeline's study creator can run the dashboard's workflows without a
    browser session.

    The raw key is shown to the admin exactly once at creation/regeneration;
    only its SHA-256 hash is persisted. `prefix` is the leading, non-secret
    slice of the key (``hrp_`` + 8 chars) — indexed so a presented key is
    looked up by prefix, then confirmed by constant-time hash compare, and
    shown in the dashboard so a key is identifiable without revealing it.
    """

    __tablename__ = "api_keys"

    id: Optional[int] = Field(default=None, primary_key=True)
    # Human label so a key is recognizable (e.g. "inference-pipeline").
    name: str = Field(sa_column=Column(String(255), nullable=False))
    prefix: str = Field(sa_column=Column(String(16), nullable=False, index=True))
    key_hash: str = Field(sa_column=Column(String(64), nullable=False))
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_column=Column(
            DateTime(timezone=True),
            nullable=False,
            server_default=text("CURRENT_TIMESTAMP"),
        ),
    )
    # Best-effort, throttled: stamped on use so admins can spot stale keys.
    last_used_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
    )
    # Soft-revoke: a non-null timestamp means the key no longer authenticates.
    # The row is kept for audit rather than deleted.
    revoked_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
    )
    # Allowlisted admin email that minted the key, for the audit trail.
    created_by: Optional[str] = Field(
        default=None,
        sa_column=Column(String(255), nullable=True),
    )
    # `read` (/api/v1 only) or `admin` (also /api/admin). Fixed at creation:
    # regenerating rotates the secret, never the reach. Keys minted before
    # scopes existed are `read`, so none gained write access by migrating.
    scope: str = Field(
        default="read",
        sa_column=Column(String(16), nullable=False, server_default=text("'read'")),
    )


class AssistancePreparation(SQLModel, table=True):
    """Private work for one rater and immutable input snapshot.

    Claim expiry bounds crash recovery. Publication also checks owner_token,
    so an expired worker cannot overwrite its replacement's result.
    """

    __tablename__ = "assistance_preparations"
    __table_args__ = (UniqueConstraint("identity", name="uq_preparation_identity"),)

    id: Optional[int] = Field(default=None, primary_key=True)
    identity: str = Field(sa_column=Column(String(64), nullable=False))
    rater_id: int = Field(foreign_key="raters.id", ondelete="CASCADE", index=True)
    question_id: int = Field(foreign_key="questions.id", ondelete="CASCADE")
    assignment_id: Optional[int] = Field(
        default=None, foreign_key="question_assignments.id", ondelete="CASCADE"
    )
    assignment_generation: Optional[int] = None
    session_start: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    method_name: str = Field(sa_column=Column(String(64), nullable=False))
    spec_json: str = Field(sa_column=Column(Text, nullable=False))
    params_json: str = Field(sa_column=Column(Text, nullable=False))
    context_snapshot: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))
    status: str = Field(default="queued", sa_column=Column(String(16), nullable=False, index=True))
    demanded: bool = Field(default=False)
    artifact_json: Optional[str] = Field(default=None, sa_column=Column(Text))
    owner_token: Optional[str] = Field(default=None, sa_column=Column(String(32)))
    claim_expires_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
    execution_ms: int = Field(default=0)
    deadline_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False, index=True)
    )
    attempts: int = Field(default=0)
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_column=Column(DateTime(timezone=True), nullable=False),
    )
    updated_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_column=Column(DateTime(timezone=True), nullable=False),
    )


class ConsentRecord(SQLModel, table=True):
    """One rater's agreement to the consent statement, with the text as shown.

    `rendered_text` is the statement after placeholders were filled, exactly
    what the rater saw; `statement`, `version` and `sha256` identify the source
    file it came from. One record per rater: consent is asked once per
    experiment.
    """

    __tablename__ = "consent_records"

    id: Optional[int] = Field(default=None, primary_key=True)
    rater_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("raters.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        )
    )
    experiment_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("experiments.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    prolific_id: str = Field(sa_column=Column(String(64), nullable=False))
    # Which consent statement: "standard", "warned", or "placeholder" when no
    # terms source was configured.
    statement: str = Field(sa_column=Column(String(64), nullable=False))
    version: int = Field(sa_column=Column(Integer, nullable=False))
    sha256: str = Field(sa_column=Column(String(64), nullable=False))
    source_url: str = Field(sa_column=Column(Text, nullable=False))
    rendered_text: str = Field(sa_column=Column(Text, nullable=False))
    accepted_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_column=Column(DateTime(timezone=True), nullable=False),
    )
    is_preview: bool = Field(
        default=False,
        sa_column=Column(Boolean, nullable=False, server_default=text("false")),
    )


class ForwardedProlificMessage(SQLModel, table=True):
    """Dedup ledger for Prolific messages forwarded to Slack.

    Ephemeral, not a record: a row exists only so each message is posted once,
    and is deleted after the retention window.
    """

    __tablename__ = "forwarded_prolific_messages"

    prolific_message_id: str = Field(sa_column=Column(String(128), primary_key=True))
    forwarded_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_column=Column(
            DateTime(timezone=True),
            nullable=False,
            server_default=text("CURRENT_TIMESTAMP"),
        ),
    )


class TermsStatement(SQLModel, table=True):
    """An archived copy of one consent or debrief statement version.

    Rows are written when an experiment pins its terms (first publish), never
    edited, and never deleted while an experiment references them. The source
    of truth for *current* text is the terms source (see services/terms); this
    table exists so a published experiment keeps serving the exact version it
    went live with, whatever happens at the source afterwards.
    """

    __tablename__ = "terms_statements"
    __table_args__ = (UniqueConstraint("document", "version", name="uq_terms_statement_version"),)

    id: Optional[int] = Field(default=None, primary_key=True)
    # "consent/standard", "consent/warned" or "debrief" (services/terms/source.py).
    document: str = Field(sa_column=Column(String(64), nullable=False))
    version: int = Field(sa_column=Column(Integer, nullable=False))
    body_markdown: str = Field(sa_column=Column(Text, nullable=False))
    sha256: str = Field(sa_column=Column(String(64), nullable=False))
    source_url: str = Field(sa_column=Column(Text, nullable=False))
    imported_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_column=Column(
            DateTime(timezone=True),
            nullable=False,
            server_default=text("CURRENT_TIMESTAMP"),
        ),
    )


class PilotCheckRun(SQLModel, table=True):
    """One admin-triggered pilot check of an experiment (docs/pilot-check.md).

    The run samples questions, walks each through the rater-facing view and
    the assistance method, and stores what it found. `fingerprint` is a hash
    of the experiment inputs the run saw; the experiment read recomputes it
    and reports the run as stale when it differs. Nothing here touches the
    assistance tables: the probed steps live on the run itself.
    """

    __tablename__ = "pilot_check_runs"

    id: Optional[int] = Field(default=None, primary_key=True)
    experiment_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("experiments.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    # running | passed | warnings | failed | aborted
    status: str = Field(sa_column=Column(String(16), nullable=False))
    # Where a running run is (sampling, assistance, checks, a judged check's
    # name, done) with a short human detail ("9 of 15 questions probed").
    stage: Optional[str] = Field(default=None, sa_column=Column(String(32), nullable=True))
    stage_detail: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))
    requested_by: Optional[str] = Field(default=None, sa_column=Column(String(255), nullable=True))
    fingerprint: str = Field(sa_column=Column(String(64), nullable=False))
    config_sha256: str = Field(sa_column=Column(String(64), nullable=False))
    # The consent statement the run saw, as "label v<version>:<sha256>".
    terms_ref: Optional[str] = Field(default=None, sa_column=Column(String(128), nullable=True))
    sample_question_ids: str = Field(
        default="[]", sa_column=Column(Text, nullable=False, server_default=text("'[]'"))
    )
    # JSON list of {check, severity, question_id?, message, detail?}.
    findings: str = Field(
        default="[]", sa_column=Column(Text, nullable=False, server_default=text("'[]'"))
    )
    # JSON list of {question_id, step_type, payload, failure_reason,
    # failure_detail, latency_ms}; NULL for a control arm.
    assistance_steps: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))
    judge_model: Optional[str] = Field(default=None, sa_column=Column(String(128), nullable=True))
    error: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_column=Column(
            DateTime(timezone=True),
            nullable=False,
            server_default=text("CURRENT_TIMESTAMP"),
        ),
    )
    # Touched on every progress write; a running row left untouched for
    # `runs.STALE_AFTER` reads as aborted.
    updated_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
    )
    finished_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
    )


class FeedbackSummary(SQLModel, table=True):
    """An AI summary of the feedback raters left on an experiment's
    end-of-session screen, written when an admin asks for one.

    Each request adds a row and the page shows the latest. `fingerprint` is a
    hash of the (rater, feedback) pairs the summary read; the page recomputes
    it and offers an update when they differ. Preview sessions never go in.
    """

    __tablename__ = "feedback_summaries"

    id: Optional[int] = Field(default=None, primary_key=True)
    experiment_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("experiments.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    overview: str = Field(sa_column=Column(Text, nullable=False))
    # JSON list of {label, tone, rater_ids, quote}.
    themes: str = Field(
        default="[]", sa_column=Column(Text, nullable=False, server_default=text("'[]'"))
    )
    response_count: int = Field(sa_column=Column(Integer, nullable=False))
    fingerprint: str = Field(sa_column=Column(String(64), nullable=False))
    model: str = Field(sa_column=Column(String(128), nullable=False))
    requested_by: Optional[str] = Field(default=None, sa_column=Column(String(255), nullable=True))
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_column=Column(
            DateTime(timezone=True),
            nullable=False,
            server_default=text("CURRENT_TIMESTAMP"),
        ),
    )
