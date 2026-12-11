from datetime import datetime
from enum import Enum
from typing import Annotated, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from models import ExperimentStatus, ProlificStudyStatus, StepType, StudyFlag
from session_policy import (
    DEFAULT_SESSION_DURATION_MINUTES,
    MAX_SESSION_DURATION_MINUTES,
    MIN_SESSION_DURATION_MINUTES,
)


# Allowed values for Prolific's `study_labels` field. The Prolific API also
# accepts AI-task variants, but we expose only the data-collection set our
# researchers actually pick from.
StudyLabel = Literal[
    "annotation",
    "survey",
    "decision_making_task",
    "writing_task",
    "interview",
    "other",
]


# Pre-screener filter keys we apply to Prolific studies. Concrete filter IDs
# and thresholds live in services.admin.prolific.SCREENER_FILTERS.
Screener = Literal["ai_taskers", "fact_checkers", "approval_rate", "harmful_content", "deception"]


# Prolific schemas
class ProlificStudyConfig(BaseModel):
    description: str
    estimated_completion_time: int = Field(ge=1)
    reward: int = Field(ge=1)
    total_available_places: int = Field(ge=1)
    device_compatibility: list[Literal["desktop", "tablet", "mobile"]] = Field(
        default_factory=lambda: ["desktop"]
    )


def _dedupe_preserve_order(ids: list[int]) -> list[int]:
    return list(dict.fromkeys(ids))


class PilotStudyCreate(BaseModel):
    description: str
    estimated_completion_time: int = Field(ge=1)
    reward: int = Field(ge=1)
    pilot_places: int = Field(default=5, ge=1)
    device_compatibility: list[Literal["desktop", "tablet", "mobile"]] = Field(
        default_factory=lambda: ["desktop"]
    )
    study_label: StudyLabel = "annotation"
    screeners: list[Screener] = Field(
        default_factory=lambda: ["ai_taskers", "fact_checkers", "approval_rate"]
    )
    excluded_experiment_ids: list[int] = Field(default_factory=list)
    # The admin saw the pilot check's 409 and chose to launch anyway
    # (docs/pilot-check.md). Recorded on the round.
    acknowledge_pilot_check: bool = False

    @field_validator("excluded_experiment_ids")
    @classmethod
    def _dedupe(cls, v: list[int]) -> list[int]:
        return _dedupe_preserve_order(v)


class ExperimentRoundCreate(BaseModel):
    places: int = Field(ge=1)
    acknowledge_pilot_check: bool = False


class ExperimentRoundUpdate(BaseModel):
    description: Optional[str] = None
    estimated_completion_time: Optional[int] = Field(default=None, ge=1)
    reward: Optional[int] = Field(default=None, ge=1)
    places: Optional[int] = Field(default=None, ge=1)
    device_compatibility: Optional[list[Literal["desktop", "tablet", "mobile"]]] = None
    study_label: Optional[StudyLabel] = None
    screeners: Optional[list[Screener]] = None
    excluded_experiment_ids: Optional[list[int]] = None

    @field_validator("excluded_experiment_ids")
    @classmethod
    def _dedupe(cls, v: Optional[list[int]]) -> Optional[list[int]]:
        return None if v is None else _dedupe_preserve_order(v)

    def has_any(self) -> bool:
        return any(
            getattr(self, field) is not None
            for field in (
                "description",
                "estimated_completion_time",
                "reward",
                "places",
                "device_compatibility",
                "study_label",
                "screeners",
                "excluded_experiment_ids",
            )
        )


class RecommendationResponse(BaseModel):
    avg_time_per_question_seconds: float
    remaining_rating_actions: int
    total_hours_remaining: float
    recommended_places: int
    is_complete: bool


class ExperimentRoundResponse(BaseModel):
    id: int
    round_number: int
    prolific_study_id: str
    prolific_study_status: ProlificStudyStatus
    places_requested: int
    description: str
    estimated_completion_time: int
    reward: int
    device_compatibility: list[str]
    study_label: Optional[str] = None
    screeners: list[Screener] = Field(default_factory=list)
    excluded_experiment_ids: list[int] = Field(default_factory=list)
    created_at: datetime
    prolific_study_url: str
    # The pilot check run this round was launched against, and who launched
    # past a check the gate would have stopped (docs/pilot-check.md).
    pilot_check_run_id: Optional[int] = None
    pilot_check_acknowledged_by: Optional[str] = None
    # Prolific's own `total_cost` for this round's study (rewards + fee + VAT),
    # in minor units. Null until the round has been synced from Prolific.
    total_cost: Optional[int] = None
    # Raters who submitted the study, and raters holding a place and still
    # working. Null until the round has been synced from Prolific. Places still
    # open = places_requested minus both.
    submissions_completed: Optional[int] = None
    submissions_in_progress: Optional[int] = None

    model_config = ConfigDict(from_attributes=True)


class ProlificPricingResponse(BaseModel):
    """Prolific's fee rates, as fractions (0.2 = 20%).

    Lets the round form estimate what Prolific will charge (rewards + fee + VAT
    on the fee) before a study exists to read `total_cost` from. Null when the
    integration is disabled or the rates could not be fetched.
    """

    fees_percentage: float
    vat_percentage: float
    fees_per_submission: float


class PlatformStatus(BaseModel):
    prolific_enabled: bool
    currency_code: str | None = None
    currency_symbol: str | None = None
    pricing: ProlificPricingResponse | None = None
    # The wave collections are being run for now (`waves.CURRENT_WAVE`).
    current_wave: str


# --- Tags (free-form experiment labels) ------------------------------------
TagName = Annotated[str, Field(min_length=1, max_length=64)]
# Cap on the *stored* set, not the request array: names are trimmed and deduped
# case-insensitively before they are attached, so a payload that repeats a label
# under different casing is not over the limit. Enforced in set_experiment_tags,
# after normalization and before any tag rows are touched.
MAX_TAGS_PER_EXPERIMENT = 20
# Reserved tag: a preview-only draft that must never reach Prolific (#174).
# A contract with the inference pipeline's `scripts/create_human_rating_study.py`,
# whose `--mode testing` sets it on `-TESTONLY` drafts holding a subsample of
# the questions. Matched case-insensitively, like every tag name. The launch
# gate lists it as a blocker, and the round routes refuse it too.
PREVIEW_TESTING_TAG = "preview-testing"


class TagResponse(BaseModel):
    name: str
    usage_count: int = 0


# Experiment schemas
class ExperimentCreate(BaseModel):
    # Optional only because a grouped experiment can take its name from the
    # dataset card's `external_study_name` template. Without a card template
    # to fall back on, the service rejects a missing name with a 400.
    name: Optional[str] = Field(default=None, max_length=255)
    # `internal_name` is capped to match the DB column (`String(255)`) so an
    # overlong value is rejected by Pydantic as a clean 422 instead of falling
    # through to Postgres and surfacing as a 500.
    internal_name: Optional[str] = Field(default=None, max_length=255)
    num_ratings_per_question: int = 3
    # Minutes each rater gets. Bounded so a typo cannot create a session nobody
    # can finish a question in, or one that runs for days.
    session_duration_minutes: int = Field(
        default=DEFAULT_SESSION_DURATION_MINUTES,
        ge=MIN_SESSION_DURATION_MINUTES,
        le=MAX_SESSION_DURATION_MINUTES,
    )
    prolific_completion_url: Optional[str] = None
    prolific: Optional[ProlificStudyConfig] = None
    assistance_method: str = "none"
    assistance_params: Optional[dict] = None
    # Optional — ungrouped experiments are valid (scratch / pilot).
    group_id: Optional[int] = None
    tags: list[TagName] = Field(default_factory=list)
    # Rater terms; see ExperimentUpdate. Empty flags for an ordinary study.
    study_flags: list[StudyFlag] = Field(default_factory=list)
    content_warning_details: Optional[str] = None
    forbid_outside_tools: bool = False


class ResolvedModel(BaseModel):
    """What an assisted method would run on and with, from `resolve_model`."""

    model: str
    # Request options; null means the option is not sent.
    reasoning_effort: Optional[str] = None
    text_verbosity: Optional[str] = None
    temperature: Optional[float] = None
    # The tools the model is given; empty for none.
    tools: list[str] = Field(default_factory=list)
    # "assistance_models": the experiment's own entry. "default": the platform's.
    source: Literal["assistance_models", "default"]


# Pilot check schemas (docs/pilot-check.md)
PilotCheckState = Literal["not_run", "running", "stale", "passed", "warnings", "failed", "aborted"]


class PilotCheckSummary(BaseModel):
    """The latest run's state as the experiment page shows it and the launch
    gate reads it, computed by one function so the two agree."""

    state: PilotCheckState
    run_id: Optional[int] = None
    created_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    counts: dict[str, int] = Field(default_factory=lambda: {"error": 0, "warning": 0, "info": 0})
    # True when creating a study answers 409 until the request carries
    # `acknowledge_pilot_check`: the admin is asked to confirm, never refused.
    needs_acknowledgement: bool
    # One sentence on why, or None when the run is clean.
    reason: Optional[str] = None


class PilotCheckFinding(BaseModel):
    check: str
    check_label: str = ""
    severity: Literal["error", "warning", "info"]
    message: str
    # Every question the finding applies to; empty for an experiment-level one.
    question_ids: list[int] = Field(default_factory=list)
    detail: Optional[str] = None


class PilotCheckProbe(BaseModel):
    question_id: int
    step_type: str
    payload: dict
    failure_reason: Optional[str] = None
    failure_detail: Optional[str] = None
    latency_ms: int


class PilotCheckStage(BaseModel):
    # sampling | assistance | checks | <judged check name> | done
    id: str
    label: str


class PilotCheckRunResponse(BaseModel):
    id: int
    experiment_id: int
    status: Literal["running", "passed", "warnings", "failed", "aborted"]
    # Where the run is, a short detail for that stage while it runs, and the
    # stages a run of this experiment goes through, for the card's stepper.
    stage: Optional[str] = None
    stage_detail: Optional[str] = None
    stages: list[PilotCheckStage] = Field(default_factory=list)
    requested_by: Optional[str] = None
    created_at: datetime
    finished_at: Optional[datetime] = None
    fingerprint: str
    config_sha256: str
    terms_ref: Optional[str] = None
    sample_question_ids: list[int] = Field(default_factory=list)
    findings: list[PilotCheckFinding] = Field(default_factory=list)
    # None on a control arm: no method ran.
    assistance_steps: Optional[list[PilotCheckProbe]] = None
    judge_model: Optional[str] = None
    error: Optional[str] = None
    # The experiment changed since this run looked at it.
    stale: bool = False
    sample_size: int = 0


class ExperimentResponse(BaseModel):
    id: int
    name: str
    internal_name: Optional[str] = None
    created_at: datetime
    num_ratings_per_question: int
    session_duration_minutes: int = DEFAULT_SESSION_DURATION_MINUTES
    prolific_completion_url: Optional[str] = None
    question_count: int = 0
    rating_count: int = 0
    assistance_method: str = "none"
    assistance_params: Optional[dict] = None
    # Keyed by assisted method, whichever is selected, so the UI shows the
    # backend's answer rather than re-deriving defaults.
    resolved_models: dict[str, ResolvedModel] = Field(default_factory=dict)
    description: Optional[str] = None
    system_prompt: Optional[str] = None
    human_prompt_prefix: Optional[str] = None
    human_prompt_suffix: Optional[str] = None
    # Rater terms. The refs name the archived versions pinned at first
    # publish ("standard v2"); None while the experiment is still DRAFT.
    study_flags: list[StudyFlag] = Field(default_factory=list)
    content_warning_details: Optional[str] = None
    consent_statement_ref: Optional[str] = None
    debrief_statement_ref: Optional[str] = None
    is_markdown: bool = False
    render_math: bool = False
    forbid_outside_tools: bool = False
    prolific_pool: Optional[str] = Field(default=None, max_length=255)
    status: ExperimentStatus = ExperimentStatus.DRAFT
    # Non-null when the experiment has been archived (soft-hidden from the
    # default admin list). NULL/absent means active.
    archived_at: Optional[datetime] = None
    # Filenames of every Upload attached to this experiment. Used client-side
    # so admins can find an experiment by its dataset filename when picking
    # experiments to exclude from a new round.
    dataset_filenames: list[str] = Field(default_factory=list)
    # Set when the experiment has a pending admin action (e.g. rounds closed
    # but target unmet, or an unpublished round draft). `attention_reason` is a
    # short human sentence; the list view shows a dot with it as the tooltip.
    # Computed by both the list and single-experiment (get_experiment) reads
    # via the shared _build_experiment_responses helper.
    needs_attention: bool = False
    attention_reason: Optional[str] = None
    # Total Prolific spend across this experiment's rounds, in the workspace
    # currency's minor units (sum of each round's Prolific `total_cost`).
    # 0 when no round has been synced yet. Populated by both the list and
    # single-experiment reads via the shared enrichment helper.
    spend_minor_units: int = 0
    # Inherited from the experiment group when one is attached; all None
    # when the experiment is ungrouped.
    group_id: Optional[int] = None
    group_name: Optional[str] = None
    # Prefixed to keep the group's dataset entity distinct from
    # `dataset_filenames` above, which lists the uploaded question files.
    group_dataset_id: Optional[int] = None
    group_dataset_name: Optional[str] = None
    wave: Optional[str] = None
    # Free-form tags, alphabetical. Empty when none are attached.
    tags: list[str] = Field(default_factory=list)
    # What still stops this experiment launching a study (#96). Empty means
    # ready. Not needed to upload or analyse — only to launch.
    launch_ready: bool = True
    launch_blockers: list[str] = Field(default_factory=list)
    # The latest pilot check's state (docs/pilot-check.md). Computed with the
    # launch gate's own function, so the UI nags exactly when the API would 409.
    pilot_check: Optional[PilotCheckSummary] = None
    # How to fix each blocker, one per blocker in the same order.
    launch_blocker_fixes: list[str] = Field(default_factory=list)
    # The blockers as one clause ("this experiment is missing questions"), the
    # wording the launch 400 uses, so the UI need not compose its own. None
    # when ready.
    launch_blocker_summary: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class WaveWarning(BaseModel):
    """A group whose wave is not the current one."""

    group_wave: str
    current_wave: str
    message: str


class ExperimentDuplicateResponse(ExperimentResponse):
    # Set when the copy kept a group from another wave than the current one;
    # it may be a new wave's collection that belongs in a new group.
    wave_warning: Optional[WaveWarning] = None


# --- Paged experiment list (GET /admin/experiments/page) ------------------
# The bare list (GET /admin/experiments) stays as it was for the dashboard;
# this envelope is what a paging UI reads instead. A page's rows are full
# ExperimentResponses, so the enrichment cost scales with `limit`: hence the
# smaller default and maximum than the bare list's 100 / 1000.
EXPERIMENT_PAGE_DEFAULT_LIMIT = 50
EXPERIMENT_PAGE_MAX_LIMIT = 200


class ArchivedScope(str, Enum):
    """Which rows the archived flag lets through."""

    EXCLUDE = "exclude"  # active rows only (default)
    ONLY = "only"  # archived rows only
    INCLUDE = "include"  # both


class ExperimentSort(str, Enum):
    """Page order. Each one ends on `id`, so equal keys still page stably."""

    NEWEST = "newest"  # created_at desc, id desc (default)
    OLDEST = "oldest"  # created_at asc, id asc
    NAME = "name"  # internal name, else public name, case-insensitive A-Z; id asc
    SPEND = "spend"  # spend_minor_units desc, id desc
    RATINGS = "ratings"  # rating_count desc, id desc


class ExperimentListCounts(BaseModel):
    """Per-tab counts for the status/archived/attention selectors.

    Counted over every filter except that selection (`status`, `archived`,
    `needs_attention`), so each tab shows what picking it would return. The
    status counts and `needs_attention` cover active rows, as the status tabs
    do; `archived` covers archived rows of any status. Active rows in total
    are DRAFT + LAUNCH + FINISHED.
    """

    DRAFT: int = 0
    LAUNCH: int = 0
    FINISHED: int = 0
    archived: int = 0
    needs_attention: int = 0


class ExperimentPage(BaseModel):
    items: list[ExperimentResponse]
    # Every row matching all filters, not just this page: page until
    # `skip + len(items) >= total`.
    total: int
    skip: int
    limit: int
    counts: ExperimentListCounts


class ExperimentUpdate(BaseModel):
    assistance_method: str
    assistance_params: Optional[dict] = None
    # `name` is the public, rater-facing name. None means "leave unchanged"; an
    # empty/whitespace value is rejected in update_experiment (the public name is
    # required). Capped to the DB column width so an overlong value 422s cleanly.
    name: Optional[str] = Field(default=None, max_length=255)
    internal_name: Optional[str] = Field(default=None, max_length=255)
    # Dataset metadata fields — each is sent only when the admin edits it.
    # An explicit "" clears the value; None means "leave unchanged".
    description: Optional[str] = None
    system_prompt: Optional[str] = None
    human_prompt_prefix: Optional[str] = None
    human_prompt_suffix: Optional[str] = None
    # Rater terms. None means "leave unchanged". Locked after the first publish.
    study_flags: Optional[list[StudyFlag]] = None
    content_warning_details: Optional[str] = None
    is_markdown: Optional[bool] = None
    render_math: Optional[bool] = None
    forbid_outside_tools: Optional[bool] = None
    prolific_pool: Optional[str] = Field(default=None, max_length=255)
    # None means "leave unchanged". Locked once the experiment leaves DRAFT:
    # raters already in a session hold a session_end_time computed from the old
    # value, and their browsers will not hear about a change.
    session_duration_minutes: Optional[int] = Field(
        default=None,
        ge=MIN_SESSION_DURATION_MINUTES,
        le=MAX_SESSION_DURATION_MINUTES,
    )
    # Omitted = leave unchanged; explicit null ungroups. Locked once the
    # experiment leaves DRAFT (group is spend-attribution, not just a label).
    group_id: Optional[int] = None
    # None = leave unchanged; [] clears. Organizational, so editable after lock.
    tags: Optional[list[TagName]] = None


# Question schemas
class TextBlockOut(BaseModel):
    type: Literal["text"]
    text: str


class ImageBlockOut(BaseModel):
    """An image a rater's browser can fetch at `url` until it expires."""

    type: Literal["image"]
    url: str
    mime_type: str


ContentBlockOut = Annotated[TextBlockOut | ImageBlockOut, Field(discriminator="type")]


class QuestionResponse(BaseModel):
    assignment_id: Optional[int] = None
    assignment_generation: Optional[int] = None
    # `question_id` is deliberately absent: it is the dataset's own identifier,
    # and serving it to a rater points straight at the source rows.
    id: int
    question_text: str
    options: Optional[str] = None
    question_type: str
    parent_question_text: Optional[str] = None
    # The stimulus as blocks when it carries images, text blocks as stored
    # and each image by a URL. None means render question_text.
    content: Optional[list[ContentBlockOut]] = None
    is_markdown: bool = False
    render_math: bool = False

    model_config = ConfigDict(from_attributes=True)


# Rater schemas
class RaterStartResponse(BaseModel):
    queue_enabled: bool = False
    rater_id: int
    session_start: datetime
    session_end_time: datetime
    # Extra seconds past session_end_time in which the question already on
    # screen may still be submitted. New questions stop at session_end_time.
    session_grace_seconds: int = 0
    experiment_name: str
    # The study description for the rater intro screen, as Markdown the
    # frontend renders. None when no description is set; "" never appears.
    experiment_description_markdown: Optional[str] = None
    # Per-question framing. `human_prompt_prefix` is rendered above each question,
    # `human_prompt_suffix` below it. Constant for the session, sent once at start.
    human_prompt_prefix: Optional[str] = None
    human_prompt_suffix: Optional[str] = None
    completion_url: Optional[str] = None
    rater_session_token: str
    assistance_method: str = "none"
    assistance_instructions: Optional[str] = None
    forbid_outside_tools: bool = False
    # The consent statement this rater must agree to, rendered with the
    # study's placeholders filled, as Markdown like the description.
    consent_statement_markdown: str
    # None until the rater agrees. The frontend shows the consent screen while
    # this is None; the backend refuses questions until it is set.
    consented_at: Optional[datetime] = None
    # Debrief shown on the completion screen. Only deception studies have
    # one; when present the completion redirect is manual.
    debrief_markdown: Optional[str] = None


class SessionStatusResponse(BaseModel):
    is_active: bool
    time_remaining_seconds: int
    # Seconds until the grace window closes too. Equals time_remaining_seconds
    # plus the grace period while the session is live, then counts down alone.
    grace_seconds_remaining: int = 0
    questions_completed: int


RATER_FEEDBACK_MAX_LENGTH = 5000


class RaterFeedbackSubmit(BaseModel):
    feedback: str = Field(max_length=RATER_FEEDBACK_MAX_LENGTH)


class ConsentResponse(BaseModel):
    consented_at: datetime
    # The session clock starts at consent, so the deadline moves and the
    # token (which expires relative to session_start) is reissued. The client
    # replaces its stored session and token with these.
    session_start: datetime
    session_end_time: datetime
    session_grace_seconds: int
    rater_session_token: str


# Rater terms (admin)
class TermsStatusResponse(BaseModel):
    """A live read of the terms manifest: the current version of each document."""

    source_url: str
    ok: bool
    error: Optional[str] = None
    # "consent/standard", "consent/warned", "debrief" -> current version.
    documents: dict[str, int] = Field(default_factory=dict)


class TermsPreviewResponse(BaseModel):
    """What this experiment's raters see, rendered with its placeholders."""

    pinned: bool
    consent_ref: str
    consent_markdown: str
    debrief_ref: Optional[str] = None
    debrief_markdown: Optional[str] = None


# Rating schemas
class RatingSubmit(BaseModel):
    assignment_id: Optional[int] = None
    assignment_generation: Optional[int] = None
    question_id: int
    answer: str
    confidence: int = Field(ge=1, le=5)
    time_started: datetime
    assistance_session_id: Optional[int] = None


class RatingResponse(BaseModel):
    id: int
    success: bool


# Assistance schemas
class AssistanceStartRequest(BaseModel):
    question_id: int


class AssistanceAdvanceRequest(BaseModel):
    session_id: int
    human_input: str
    # The `turn` of the step this input answers, echoed from the last
    # AssistanceStepResponse. Lets the server recognise a duplicate submit
    # (retry, double-click) and return the step already produced instead of
    # advancing the session twice. Optional so older clients keep working.
    turn: Optional[int] = None


class AssistanceStepResponse(BaseModel):
    session_id: int
    type: StepType
    payload: dict
    is_terminal: bool
    # Monotonic per session: the number of steps the method has produced so
    # far, including failed attempts. Send it back as `turn` on advance.
    turn: int


# Admin read models over the assistance tables. Both decode the JSON text
# columns so callers get structured data rather than strings to parse.
class AssistanceSessionResponse(BaseModel):
    id: int
    rater_id: int
    experiment_id: int
    question_id: int
    method_name: str
    params: dict
    step_type: str
    is_complete: bool
    turn: int
    created_at: datetime
    updated_at: datetime
    event_count: int = 0


class AssistanceEventResponse(BaseModel):
    id: int
    created_at: datetime
    step_type: str
    latency_ms: int
    payload: dict
    error: Optional[str] = None


class AssistanceSessionDetail(AssistanceSessionResponse):
    # Current step as the rater sees it, and the full event log in order.
    payload: dict
    events: list[AssistanceEventResponse]


# ---------------------------------------------------------------------------
# /api/v1 programmatic read API
# ---------------------------------------------------------------------------
class V1RatingRow(BaseModel):
    """One human rating with its full question context.

    JSON equivalent of a CSV export row: full (untruncated) question text and
    ground truth, plus the rater and their answer/timing.
    """

    rating_id: int
    # The dataset-provided question identifier (string) plus our internal PK,
    # so a client can join back to whichever it holds.
    question_id: str
    question_db_id: int
    question_text: str
    gt_answer: Optional[str] = None
    options: Optional[str] = None
    question_type: str
    rater_prolific_id: str
    rater_study_id: Optional[str] = None
    rater_session_id: Optional[str] = None
    is_preview: bool
    answer: str
    confidence: int
    time_started: datetime
    time_submitted: datetime
    response_time_seconds: float
    # False for overshoot ratings beyond num_ratings_per_question (matches the
    # export's ranking) so analysis can truncate to the intended target.
    counts_toward_target: bool


class V1RatingsPage(BaseModel):
    experiment_id: int
    # Total matching ratings, not just this page: page to `offset >= total`.
    total: int
    limit: int
    offset: int
    ratings: list[V1RatingRow]


class V1ExperimentResponse(BaseModel):
    """Public projection of an experiment for the /api/v1 API.

    Deliberately narrower than ExperimentResponse: internal-only fields
    (internal_name, spend, attention flags, dataset filenames, Prolific/prompt
    config) are omitted so a bearer-key holder — and the public OpenAPI doc —
    never sees them.
    """

    id: int
    name: str
    created_at: datetime
    status: ExperimentStatus
    num_ratings_per_question: int
    question_count: int
    rating_count: int
    archived_at: Optional[datetime] = None
    study_flags: list[StudyFlag] = Field(default_factory=list)
    assistance_method: str = "none"
    description: Optional[str] = None


# --- Datasets (identity anchor for experiment grouping) --------------------
# Wave tokens are short enum-like identifiers ("fall25", "sp26"). They are
# normalized to lowercase in the service layer so a group's attribution wave
# (validated against this set) can never miss on casing.
WaveToken = Annotated[str, Field(min_length=1, max_length=64)]
MAX_WAVES_PER_DATASET = 20


class DatasetCardFields(BaseModel):
    """The dataset card: study configuration declared once per dataset (#96).

    Shared by create / update / response so the three cannot drift. Every
    field is optional — a card is filled in over time, and an unfinished one
    is still legal (it just isn't complete). On PATCH an omitted field is
    left unchanged and an explicit `null` clears it.

    Scope is how a *study* on the dataset is run. The dataset's own
    presentation (rater instructions, prompt prefix/suffix, system prompt,
    Prolific pool) travels with the pipeline's export instead — see
    `DATASET_META_FIELDS` in services/admin/uploads.py.
    """

    external_study_name: Optional[str] = Field(default=None, max_length=255)
    internal_study_name: Optional[str] = Field(default=None, max_length=255)
    study_blurb: Optional[str] = None

    estimated_completion_time: Optional[int] = Field(default=None, ge=1)
    reward: Optional[int] = Field(default=None, ge=1)
    num_ratings_per_question: Optional[int] = Field(default=None, ge=1)
    study_label: Optional[StudyLabel] = None
    screeners: Optional[list[Screener]] = None


class DatasetCreate(DatasetCardFields):
    # Strip before length validation so a whitespace-only name is rejected as
    # empty. Internal casing/punctuation is preserved — for pipeline datasets
    # the name must match the card name verbatim (cross-repo join key).
    model_config = ConfigDict(str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=255)
    waves: list[WaveToken] = Field(default_factory=list, max_length=MAX_WAVES_PER_DATASET)


class DatasetUpdate(DatasetCardFields):
    # None = leave unchanged; both fields optional so PATCH is partial.
    model_config = ConfigDict(str_strip_whitespace=True)
    name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    waves: Optional[list[WaveToken]] = Field(default=None, max_length=MAX_WAVES_PER_DATASET)


class DatasetResponse(DatasetCardFields):
    id: int
    name: str
    waves: list[str] = Field(default_factory=list)
    created_at: datetime
    # Card readiness: `complete` once every field in `COMPLETE_REQUIRED_FIELDS`
    # is declared; `missing_for_complete` lists the rest. Not needed to
    # create, upload to, or analyse a dataset, and not a launch signal:
    # whether a study can launch is decided on the experiment.
    complete: bool = False
    missing_for_complete: list[str] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class ExperimentGroupCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=255)
    dataset_id: int
    # Omit to auto-fill when the dataset's wave set is a singleton.
    wave: Optional[WaveToken] = None


class ExperimentGroupUpdate(BaseModel):
    # None = leave unchanged. `dataset_id` / `wave` are rejected once any
    # experiment in the group has left DRAFT.
    model_config = ConfigDict(str_strip_whitespace=True)
    name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    dataset_id: Optional[int] = None
    wave: Optional[WaveToken] = None


class ExperimentGroupResponse(BaseModel):
    id: int
    name: str
    dataset_id: int
    dataset_name: str
    wave: str
    experiment_count: int = 0
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


# --- API key management (dashboard, cookie-authed) -------------------------
# `read` keys reach /api/v1 only; `admin` keys also pass the /api/admin gate.
ApiKeyScope = Literal["read", "admin"]


class ApiKeyCreate(BaseModel):
    # Strip before length validation so a whitespace-only name (" ") is rejected
    # as empty rather than stored as a blank, unlabeled key.
    model_config = ConfigDict(str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=255)
    # Least privilege by default: write access is asked for, never assumed.
    scope: ApiKeyScope = "read"


class ApiKeyResponse(BaseModel):
    id: int
    name: str
    # Non-secret display form: prefix + a masked tail. The full key is never
    # returned after creation.
    masked_key: str
    created_at: datetime
    last_used_at: Optional[datetime] = None
    revoked_at: Optional[datetime] = None
    created_by: Optional[str] = None
    scope: ApiKeyScope = "read"
    is_active: bool


class ApiKeyCreated(ApiKeyResponse):
    # The full secret, returned exactly once (create or regenerate).
    plaintext_key: str


class QueueItem(BaseModel):
    assignment_id: int
    generation: int
    activated: bool
    question: QuestionResponse


class QueueSnapshot(BaseModel):
    session_generation: str
    revision: int
    phase: str
    prefetch_enabled: bool
    items: list[QueueItem]


class QueueRequest(BaseModel):
    action: Literal["reserve", "activate", "skip"] = "reserve"
    revision: Optional[int] = None
    assignment_id: Optional[int] = None
    generation: Optional[int] = None
    pinned_question_id: Optional[int] = None


class PreparationRequest(BaseModel):
    assignment_id: int
    generation: int


class AssistanceObservation(BaseModel):
    session_id: int
    wait_ms: float = Field(ge=0, le=600_000)


# Feedback page (admin)
FeedbackTone = Literal["positive", "negative", "neutral"]


class FeedbackTheme(BaseModel):
    label: str
    tone: FeedbackTone
    rater_ids: list[int]
    quote: Optional[str] = None


class FeedbackSummaryResponse(BaseModel):
    overview: str
    themes: list[FeedbackTheme]
    response_count: int
    current_response_count: int
    model: str
    requested_by: Optional[str] = None
    created_at: datetime
    stale: bool = False


class FeedbackResponseItem(BaseModel):
    rater_id: int
    prolific_id: str
    study_id: Optional[str] = None
    session_start: datetime
    session_end: Optional[datetime] = None
    timed_out: bool
    is_preview: bool
    num_ratings: int
    feedback: str


class ExperimentFeedbackResponse(BaseModel):
    total_raters: int
    responses: list[FeedbackResponseItem]
    summary: Optional[FeedbackSummaryResponse] = None
    summary_writing: bool = False
    summary_error: Optional[str] = None
    summary_response_count: int
    summary_min_responses: int
    summary_unavailable_reason: Optional[str] = None
