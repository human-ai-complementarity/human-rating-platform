export type ExperimentStatus = 'DRAFT' | 'LAUNCH' | 'FINISHED';

// What an assisted method runs on and with. Each option is sent when not
// null. `assistance_models`: the experiment's own entry; `default`: the
// platform's.
export interface ResolvedModel {
  model: string;
  reasoning_effort: string | null;
  text_verbosity: string | null;
  temperature: number | null;
  // The tools the model is given; empty or absent (an API older than tools)
  // for none.
  tools?: string[];
  source: 'assistance_models' | 'default';
}

// One method's entry in `assistance_params.assistance_models`, as an upload
// declares it. Every key but `tools` is required; null means the option is
// not sent, and a missing `tools` means none.
export interface AssistanceModelEntry {
  model: string;
  reasoning_effort: string | null;
  text_verbosity: string | null;
  temperature: number | null;
  tools?: string[];
}

export interface Experiment {
  id: number;
  name: string;
  internal_name: string | null;
  created_at: string;
  num_ratings_per_question: number;
  // Minutes each rater gets. Every other session clock is derived from it.
  // Frozen once the experiment leaves DRAFT.
  session_duration_minutes: number;
  prolific_completion_url: string | null;
  question_count: number;
  rating_count: number;
  assistance_method: string;
  assistance_params: Record<string, unknown> | null;
  // The model each assisted method would run on, resolved by the backend.
  resolved_models?: Record<string, ResolvedModel>;
  description: string | null;
  system_prompt: string | null;
  human_prompt_prefix: string | null;
  human_prompt_suffix: string | null;
  // Rater terms: the study's flags (any combination) and, for sensitive or
  // explicit studies, the content-warning details. The refs name the archived
  // statement versions pinned at first publish ("standard v2"); null while DRAFT.
  study_flags: StudyFlag[];
  content_warning_details: string | null;
  consent_statement_ref: string | null;
  debrief_statement_ref: string | null;
  is_markdown: boolean;
  render_math: boolean;
  forbid_outside_tools: boolean;
  prolific_pool: string | null;
  status: ExperimentStatus;
  // Non-null ISO timestamp when the experiment has been archived (soft-hidden
  // from the default admin list). null means active.
  archived_at: string | null;
  dataset_filenames: string[];
  // Set by the list endpoint when the experiment has a pending admin action
  // (rounds closed but target unmet, an unpublished round draft, or target met
  // and ready to finish). `attention_reason` is the tooltip shown on the dot.
  needs_attention: boolean;
  attention_reason: string | null;
  // Total Prolific spend across the experiment's rounds, in the workspace
  // currency's minor units (sum of each round's Prolific `total_cost`).
  // 0 until a round has been synced from Prolific.
  spend_minor_units: number;
  // Inherited from the experiment group when attached; all null if ungrouped.
  group_id: number | null;
  group_name: string | null;
  // Prefixed to keep the group's dataset entity distinct from
  // `dataset_filenames` above, which lists the uploaded question files.
  group_dataset_id: number | null;
  group_dataset_name: string | null;
  wave: string | null;
  tags: string[];
  // What still stops this experiment launching a study (#96). Empty means
  // ready; the list is exactly what the API would reject the launch with.
  launch_ready: boolean;
  launch_blockers: string[];
  // How to fix each blocker, one per blocker in the same order.
  launch_blocker_fixes: string[];
  // The blockers as one clause ("this experiment is missing questions"), as
  // the launch 400 words it. Null when ready.
  launch_blocker_summary: string | null;
  // The latest pilot check's state (docs/pilot-check.md), computed with the
  // launch gate's own function so the UI nags exactly when the API would 409.
  // Absent on responses from older endpoints; treat as unknown.
  pilot_check?: PilotCheckSummary | null;
}

// ── Pilot check (docs/pilot-check.md) ────────────────────────────────────

export type PilotCheckState =
  | 'not_run'
  | 'running'
  | 'stale'
  | 'passed'
  | 'warnings'
  | 'failed'
  | 'aborted';

export type PilotCheckSeverity = 'error' | 'warning' | 'info';

export interface PilotCheckSummary {
  state: PilotCheckState;
  run_id: number | null;
  created_at: string | null;
  finished_at: string | null;
  counts: Record<PilotCheckSeverity, number>;
  // True when creating a study answers 409 until the request carries
  // acknowledge_pilot_check: the admin is asked to confirm, never refused.
  needs_acknowledgement: boolean;
  // One sentence on why, or null when the run is clean.
  reason: string | null;
}

export interface PilotCheckFinding {
  check: string;
  check_label: string;
  severity: PilotCheckSeverity;
  message: string;
  // Every question the finding applies to; empty for an experiment-level one.
  question_ids: number[];
  detail: string | null;
}

export interface PilotCheckProbe {
  question_id: number;
  step_type: string;
  payload: Record<string, unknown>;
  failure_reason: string | null;
  failure_detail: string | null;
  latency_ms: number;
}

// sampling | assistance | checks | <judged check name> | done, labelled
// by the backend so the card never has to know the check names.
export interface PilotCheckStage {
  id: string;
  label: string;
}

export interface PilotCheckRun {
  id: number;
  experiment_id: number;
  status: 'running' | 'passed' | 'warnings' | 'failed' | 'aborted';
  // Where the run is and the stages it goes through (the card's stepper).
  stage: string | null;
  stage_detail: string | null;
  stages: PilotCheckStage[];
  requested_by: string | null;
  created_at: string;
  finished_at: string | null;
  fingerprint: string;
  config_sha256: string;
  terms_ref: string | null;
  sample_question_ids: number[];
  findings: PilotCheckFinding[];
  // null on a control arm: no method ran.
  assistance_steps: PilotCheckProbe[] | null;
  judge_model: string | null;
  error: string | null;
  // The experiment changed since this run looked at it.
  stale: boolean;
  sample_size: number;
}

// The structured body of the launch gate's 409.
export interface PilotCheckRefusal {
  code: 'pilot_check';
  message: string;
  pilot_check: PilotCheckSummary;
}

// A group whose wave is not the platform's current one.
export interface WaveWarning {
  group_wave: string;
  current_wave: string;
  message: string;
}

export interface ExperimentDuplicate extends Experiment {
  // Set when the copy kept a group from a wave other than the current one.
  wave_warning: WaveWarning | null;
}

// Router state the list hands the copy's detail page after a duplicate.
export interface DuplicateNavState {
  waveWarning: WaveWarning | null;
}

export interface Tag {
  name: string;
  usage_count: number;
}

// Card fields a dataset declares once so studies on it stop being retyped
// (#96). All optional: a card is filled in over time, and an unfinished one is
// legal — it just can't launch a study.
//
// Scope is how a *study* is run. The dataset's own presentation (rater
// instructions, prompt prefix/suffix, system prompt, Prolific pool) is not
// here: the inference pipeline stamps it into the exported file and the
// upload applies it to the experiment — see DATASET_META_FIELDS below.
export interface DatasetCardFields {
  external_study_name: string | null;
  internal_study_name: string | null;
  study_blurb: string | null;
  estimated_completion_time: number | null;
  reward: number | null;
  num_ratings_per_question: number | null;
  study_label: StudyLabel | null;
  screeners: Screener[] | null;
}

export interface Dataset extends DatasetCardFields {
  id: number;
  name: string;
  waves: string[];
  created_at: string;
  // Card readiness: complete once the study names, blurb, estimated completion
  // time and reward are declared. Not needed to upload or analyse, and not a
  // launch signal: whether a study can launch is decided on the experiment.
  complete: boolean;
  missing_for_complete: string[];
}

export interface ExperimentGroup {
  id: number;
  name: string;
  dataset_id: number;
  dataset_name: string;
  wave: string;
  experiment_count: number;
  created_at: string;
}

// Keys an upload may declare as dataset-level metadata (CSV `#META:` line or
// Parquet `dataset_meta` schema key). Kept in sync with DATASET_META_FIELDS in
// backend/services/admin/uploads.py.
export const DATASET_META_FIELDS = [
  'description',
  'system_prompt',
  'human_prompt_prefix',
  'human_prompt_suffix',
  'prolific_pool',
] as const;
export type DatasetMetaField = (typeof DATASET_META_FIELDS)[number];

// Keys an upload reports in meta_applied / meta_conflicts. `assistance_models`
// is reported per method.
export const UPLOAD_META_KEYS = [
  ...DATASET_META_FIELDS,
  'assistance_models.top_n',
  'assistance_models.human_as_a_tool',
  'render_math',
  'render_markdown',
] as const;
export type UploadMetaKey = (typeof UPLOAD_META_KEYS)[number];
// What an upload declared; `assistance_models` maps method to an entry. Rows
// uploaded before entries carried options hold a bare model id.
export type DatasetMeta = Partial<Record<DatasetMetaField, string>> & {
  assistance_models?: Record<string, AssistanceModelEntry | string>;
  render_math?: boolean;
  render_markdown?: boolean;
};

export type StudyLabel =
  | 'annotation'
  | 'survey'
  | 'decision_making_task'
  | 'writing_task'
  | 'interview'
  | 'other';

export type Screener =
  | 'ai_taskers'
  | 'fact_checkers'
  | 'approval_rate'
  | 'harmful_content'
  | 'deception';

// What a study exposes raters to. Any combination. What each flag means for
// Prolific, prescreeners, consent and debrief is tabled in
// backend/services/terms/flags.py; STUDY_FLAG_EFFECTS mirrors the parts the
// UI needs.
export type StudyFlag = 'sensitive' | 'explicit' | 'deception';

export const STUDY_FLAGS: StudyFlag[] = ['sensitive', 'explicit', 'deception'];

export const STUDY_FLAG_EFFECTS: Record<
  StudyFlag,
  { label: string; hint: string; prescreener: Screener; warned: boolean; debrief: boolean }
> = {
  sensitive: {
    label: 'Sensitive content',
    hint: "Deeply personal or potentially distressing topics (Prolific's 'sensitive' warning).",
    prescreener: 'harmful_content',
    warned: true,
    debrief: false,
  },
  explicit: {
    label: 'Explicit content',
    hint: "Graphic, violent, sexual or otherwise egregious material (Prolific's 'explicit' warning).",
    prescreener: 'harmful_content',
    warned: true,
    debrief: false,
  },
  deception: {
    label: 'Deception',
    hint: 'Raters are misled about some element of the study. Prolific requires its deception prescreener and a debrief at the end.',
    prescreener: 'deception',
    warned: false,
    debrief: true,
  },
};

// The prescreeners a flag set forces onto every round.
export function forcedScreeners(flags: StudyFlag[]): Screener[] {
  return Array.from(new Set(flags.map((flag) => STUDY_FLAG_EFFECTS[flag].prescreener)));
}

export function flagsWarn(flags: StudyFlag[]): boolean {
  return flags.some((flag) => STUDY_FLAG_EFFECTS[flag].warned);
}

export function flagsDebrief(flags: StudyFlag[]): boolean {
  return flags.some((flag) => STUDY_FLAG_EFFECTS[flag].debrief);
}

// A live read of the terms manifest: the current version of each document.
export interface TermsStatus {
  source_url: string;
  ok: boolean;
  error: string | null;
  documents: Record<string, number>;
}

export interface TermsPreview {
  pinned: boolean;
  consent_ref: string;
  consent_markdown: string;
  debrief_ref: string | null;
  debrief_markdown: string | null;
}

// One piece of a question's stimulus. Text blocks are rendered like
// question_text; an image block's `url` is fetchable until it expires (a
// signed GCS URL, or an API path the client prefixes with its API host).
export type ContentBlock =
  | { type: 'text'; text: string }
  | { type: 'image'; url: string; mime_type: string };

export interface Question {
  assignment_id?: number | null;
  assignment_generation?: number | null;
  id: number;
  question_text: string;
  options: string | null;
  question_type: string;
  parent_question_text?: string | null;
  // The stimulus as blocks when it carries images; null means render the
  // text field.
  content?: ContentBlock[] | null;
  is_markdown: boolean;
  render_math: boolean;
}

export interface ExperimentStats {
  experiment_name: string;
  total_questions: number;
  questions_complete: number;
  total_ratings: number;
  // Per-question counts capped at the target, then summed. Unlike
  // total_ratings, overshoot on one question can't mask a shortfall on
  // another, so effective_ratings === total_questions × target means
  // every question is individually complete.
  effective_ratings: number;
  total_raters: number;
  target_ratings_per_question: number;
}

export interface Upload {
  id: number;
  filename: string;
  uploaded_at: string;
  question_count: number;
  dataset_meta: DatasetMeta | null;
}

// Response shape for POST /api/admin/experiments/{id}/upload.
// `meta_applied` lists fields the experiment picked up from this upload's
// dataset metadata. `meta_conflicts` lists fields whose declared value
// disagreed with the experiment's existing value — the existing value wins.
// Keys are UploadMetaKeys, or `assistance_models.<method>` for a method added
// to the backend registry since.
export interface UploadResponse {
  message: string;
  meta_applied: string[];
  meta_conflicts: string[];
}

export interface Session {
  rater_id: number;
  session_start: string;
  session_end_time: string;
  // Extra seconds past session_end_time in which the question already on
  // screen may still be submitted. New questions stop at session_end_time.
  session_grace_seconds: number;
  experiment_name: string;
  // The researcher's study description, as Markdown.
  experiment_description_markdown: string | null;
  // Per-question framing rendered above (prefix) and below (suffix) the
  // question text. Constant for the session.
  human_prompt_prefix: string | null;
  human_prompt_suffix: string | null;
  completion_url: string | null;
  rater_session_token: string;
  assistance_method: string;
  assistance_instructions: string | null;
  // The instructions forbid internet and AI tools, and the rating screen
  // blocks copy and paste. Absent on a session stored before it existed,
  // which reads as off.
  forbid_outside_tools?: boolean;
  // The consent statement with the study's placeholders filled, as Markdown.
  // Shown until `consented_at` is set.
  consent_statement_markdown: string;
  consented_at: string | null;
  // Only deception studies have a debrief; when present the completion
  // screen shows it and the redirect to Prolific is manual.
  debrief_markdown: string | null;
}

export interface ConsentResponse {
  consented_at: string;
  // The session clock starts at consent: the deadline moves and the token
  // is reissued. Replace the stored session and token with these.
  session_start: string;
  session_end_time: string;
  session_grace_seconds: number;
  rater_session_token: string;
}

export interface RatingSubmit {
  assignment_id?: number;
  assignment_generation?: number;
  question_id: number;
  answer: string;
  confidence: number;
  time_started: string;
  assistance_session_id?: number;
}

// ── Assistance ────────────────────────────────────────────────────────────────

export type SubtaskType = 'binary' | 'multiple_choice' | 'free_text' | 'rating_scale';

export interface Subtask {
  index: number;
  question: string;
  my_answer?: string;
  confidence?: number;
  type: SubtaskType;
  options: string[] | null;
}

export type AssistanceStepType = 'none' | 'display' | 'ask_input' | 'complete' | 'skip';

export interface AssistanceStep {
  session_id: number;
  type: AssistanceStepType;
  is_terminal: boolean;
  // Which step of the session this is; echoed back on advance so a duplicate
  // submit is recognised server-side instead of advancing the session twice.
  turn: number;
  payload: {
    kind?: 'top_n' | string;
    top_n?: number;
    candidates?: Array<{
      rank: number;
      answer: string;
      confidence?: number;
      rationale?: string;
    }>;
    has_options?: boolean;
    parse_status?: 'clean' | 'unparseable' | 'no_candidates';
    subtasks?: Subtask[];
    iteration?: number;
    max_rounds?: number;
    confidence_threshold?: number;
    history?: Array<{ subtasks: Subtask[]; answers: Record<string, { answer: string; confidence?: number }> }>;
    synthesis?: { answer: string; reasoning: string } | null;
  };
}

export interface Analytics {
  experiment_name: string;
  overview: {
    total_ratings: number;
    total_questions: number;
    total_raters: number;
    // Raters whose session was closed out by the clock rather than by them
    // finishing. Counted off rater rows, so it includes raters who submitted
    // nothing and therefore appear nowhere else in this payload.
    timed_out_raters: number;
    avg_response_time_seconds: number;
    min_response_time_seconds?: number;
    max_response_time_seconds?: number;
    avg_confidence: number;
  };
  questions: QuestionAnalytics[];
  raters: RaterAnalytics[];
}

export interface QuestionAnalytics {
  question_id: string;
  // Primary key, for deep-linking into the rater preview (which addresses
  // questions by id, not by the dataset-provided question_id string).
  question_db_id: number;
  question_text: string;
  num_ratings: number;
  avg_response_time_seconds: number;
  avg_confidence: number;
  answer_distribution: Record<string, number>;
}

export interface RaterAnalytics {
  prolific_id: string;
  study_id: string | null;
  session_start: string | null;
  timed_out: boolean;
  // What they wrote on the optional end-of-session screen; null if skipped.
  feedback: string | null;
  // "standard v1" and when they agreed; null for raters from before consent
  // was recorded.
  consent_version: string | null;
  consented_at: string | null;
  num_ratings: number;
  total_response_time_seconds: number;
  avg_response_time_seconds: number;
  avg_confidence: number;
}

// The experiment feedback page: what raters wrote on the optional screen after
// their last question, and the stored AI summary of it.
export type FeedbackTone = 'positive' | 'negative' | 'neutral';

export interface FeedbackTheme {
  label: string;
  tone: FeedbackTone;
  // Raters whose feedback raised it; the list filters by these.
  rater_ids: number[];
  // Copied word for word from one of those responses; null when the model's
  // quote could not be found in them.
  quote: string | null;
}

export interface FeedbackSummary {
  overview: string;
  themes: FeedbackTheme[];
  response_count: number;
  current_response_count: number;
  model: string;
  requested_by: string | null;
  created_at: string;
  // Feedback was added or changed since it was written.
  stale: boolean;
}

export interface FeedbackResponse {
  rater_id: number;
  prolific_id: string;
  study_id: string | null;
  session_start: string;
  session_end: string | null;
  timed_out: boolean;
  is_preview: boolean;
  num_ratings: number;
  feedback: string;
}

export interface ExperimentFeedback {
  total_raters: number;
  responses: FeedbackResponse[];
  summary: FeedbackSummary | null;
  // Non-preview responses: what a summary reads, whatever the preview toggle.
  summary_response_count: number;
  summary_min_responses: number;
  summary_unavailable_reason: string | null;
}

export interface ProlificStudyConfig {
  description: string;
  estimated_completion_time: number;
  reward: number;
  total_available_places: number;
  device_compatibility: string[];
}

/**
 * Prolific's fee rates, as fractions (0.2 = 20%). `fees_percentage` and
 * `fees_per_submission` apply to the reward subtotal; `vat_percentage` applies
 * to the resulting fee, not to the rewards.
 */
export interface ProlificPricing {
  fees_percentage: number;
  vat_percentage: number;
  fees_per_submission: number;
}

export interface PlatformStatus {
  prolific_enabled: boolean;
  currency_code: string | null;
  currency_symbol: string | null;
  // Null when Prolific is disabled or the rates could not be fetched; cost
  // estimates then fall back to showing the reward subtotal alone.
  pricing: ProlificPricing | null;
  // The wave collections are being run for now.
  current_wave: string;
}

export interface ExperimentCreate {
  // A blank name, internal name or ratings target comes from the group's
  // dataset card when it has one; the ratings target otherwise defaults to 3.
  name: string;
  internal_name?: string | null;
  num_ratings_per_question?: number;
  session_duration_minutes: number;
  prolific_completion_url: string;
  prolific?: ProlificStudyConfig;
  assistance_method?: string;
  assistance_params?: Record<string, unknown>;
  group_id?: number | null;
  tags?: string[];
}

export interface ExperimentRound {
  id: number;
  round_number: number;
  prolific_study_id: string;
  prolific_study_status: string;
  places_requested: number;
  description: string;
  estimated_completion_time: number;
  reward: number;
  device_compatibility: string[];
  study_label: StudyLabel | null;
  screeners: Screener[];
  excluded_experiment_ids: number[];
  created_at: string;
  prolific_study_url: string;
  // Prolific's own cost for this round's study (rewards + platform fee + VAT),
  // in minor units. Null until the round has been synced from Prolific.
  total_cost: number | null;
  // Raters who submitted the study, and raters holding a place and still
  // working. Null until the round has been synced from Prolific.
  submissions_completed: number | null;
  submissions_in_progress: number | null;
  // The pilot check run this round was launched against, and who launched
  // past a check the gate would have stopped (docs/pilot-check.md).
  pilot_check_run_id?: number | null;
  pilot_check_acknowledged_by?: string | null;
}

export interface ExperimentRoundUpdate {
  description?: string;
  estimated_completion_time?: number;
  reward?: number;
  places?: number;
  device_compatibility?: string[];
  study_label?: StudyLabel;
  screeners?: Screener[];
  excluded_experiment_ids?: number[];
}

export interface PilotStudyCreate {
  description: string;
  estimated_completion_time: number;
  reward: number;
  pilot_places: number;
  device_compatibility: string[];
  study_label: StudyLabel;
  screeners: Screener[];
  excluded_experiment_ids: number[];
  // The admin saw the pilot check's refusal and chose to launch anyway.
  acknowledge_pilot_check?: boolean;
}

export interface RecommendationResponse {
  avg_time_per_question_seconds: number;
  remaining_rating_actions: number;
  total_hours_remaining: number;
  recommended_places: number;
  is_complete: boolean;
}

// `read` reaches /api/v1 only; `admin` also passes the /api/admin gate, for
// CLIs that create studies and upload questions.
export type ApiKeyScope = 'read' | 'admin';

export interface ApiKey {
  id: number;
  name: string;
  // Non-secret display form: prefix + a masked tail. The raw key is only
  // returned once, on creation/regeneration.
  masked_key: string;
  created_at: string;
  last_used_at: string | null;
  revoked_at: string | null;
  created_by: string | null;
  scope: ApiKeyScope;
  is_active: boolean;
}

// Returned only by create/regenerate: the full secret, shown to the user once.
export interface ApiKeyCreated extends ApiKey {
  plaintext_key: string;
}
