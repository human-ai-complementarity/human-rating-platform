import { expect, test, type Page, type Route } from '@playwright/test';
import { fileURLToPath } from 'node:url';

type ExperimentRecord = {
  id: number;
  name: string;
  internal_name: string | null;
  dataset_filenames: string[];
  created_at: string;
  num_ratings_per_question: number;
  session_duration_minutes: number;
  prolific_completion_url: string | null;
  question_count: number;
  rating_count: number;
  status: 'DRAFT' | 'LAUNCH' | 'FINISHED';
  archived_at: string | null;
  is_markdown: boolean;
  render_math: boolean;
  forbid_outside_tools: boolean;
  assistance_method: string;
  resolved_models?: Record<
    string,
    {
      model: string;
      reasoning_effort: string | null;
      text_verbosity: string | null;
      temperature: number | null;
      tools: string[];
      source: 'assistance_models' | 'default';
    }
  >;
  needs_attention: boolean;
  attention_reason: string | null;
  spend_minor_units: number;
  group_id: number | null;
  group_name: string | null;
  group_dataset_id: number | null;
  group_dataset_name: string | null;
  wave: string | null;
  tags: string[];
  study_flags: Array<'sensitive' | 'explicit' | 'deception'>;
  content_warning_details: string | null;
  consent_statement_ref: string | null;
  debrief_statement_ref: string | null;
  launch_ready?: boolean;
  launch_blockers?: string[];
  launch_blocker_fixes?: string[];
  pilot_check: PilotCheckSummaryRecord;
};

const MOCK_TERMS_STATUS = {
  source_url: 'file://rater_terms',
  ok: true,
  error: null,
  documents: { 'consent/standard': 1, 'consent/warned': 1, debrief: 1 },
};

// The pilot check (docs/pilot-check.md): the summary the experiment carries
// and the run the Launch tab's card fetches.
type PilotCheckSummaryRecord = {
  state: 'not_run' | 'running' | 'stale' | 'passed' | 'warnings' | 'failed' | 'aborted';
  run_id: number | null;
  created_at: string | null;
  finished_at: string | null;
  counts: { error: number; warning: number; info: number };
  needs_acknowledgement: boolean;
  reason: string | null;
};

type PilotCheckRunRecord = {
  id: number;
  experiment_id: number;
  status: 'queued' | 'running' | 'passed' | 'warnings' | 'failed' | 'aborted';
  stage: string | null;
  stage_detail: string | null;
  stages: { id: string; label: string }[];
  requested_by: string | null;
  created_at: string;
  finished_at: string | null;
  fingerprint: string;
  config_sha256: string;
  terms_ref: string | null;
  sample_question_ids: number[];
  findings: {
    check: string;
    check_label: string;
    severity: 'error' | 'warning' | 'info';
    message: string;
    question_ids: number[];
    detail: string | null;
  }[];
  assistance_steps: null;
  judge_model: string | null;
  error: string | null;
  stale: boolean;
  sample_size: number;
};

const PILOT_CHECK_PASSED: PilotCheckSummaryRecord = {
  state: 'passed',
  run_id: 1,
  created_at: '2026-03-09T00:03:00Z',
  finished_at: '2026-03-09T00:04:00Z',
  counts: { error: 0, warning: 0, info: 2 },
  needs_acknowledgement: false,
  reason: null,
};

const PILOT_CHECK_NOT_RUN: PilotCheckSummaryRecord = {
  state: 'not_run',
  run_id: null,
  created_at: null,
  finished_at: null,
  counts: { error: 0, warning: 0, info: 0 },
  needs_acknowledgement: true,
  reason: 'The pilot check has not been run.',
};

type DatasetRecord = {
  id: number;
  name: string;
  waves: string[];
  created_at: string;
  // Card fields and readiness, for specs that read or edit the card.
  external_study_name?: string | null;
  internal_study_name?: string | null;
  study_blurb?: string | null;
  estimated_completion_time?: number | null;
  reward?: number | null;
  num_ratings_per_question?: number | null;
  study_label?: string | null;
  screeners?: string[] | null;
  complete?: boolean;
  missing_for_complete?: string[];
};

const COMPLETE_CARD_FIELDS = [
  'external_study_name',
  'internal_study_name',
  'study_blurb',
  'estimated_completion_time',
  'reward',
] as const;

// Mirrors the backend's card readiness for the mocked card.
function withCardReadiness(dataset: DatasetRecord): DatasetRecord {
  const missing = COMPLETE_CARD_FIELDS.filter((field) => dataset[field] == null);
  return { ...dataset, complete: missing.length === 0, missing_for_complete: missing };
}

type GroupRecord = {
  id: number;
  name: string;
  dataset_id: number;
  dataset_name: string;
  wave: string;
  experiment_count: number;
  created_at: string;
};

type UploadRecord = {
  id: number;
  filename: string;
  uploaded_at: string;
  question_count: number;
  dataset_meta: Record<string, unknown> | null;
};

type ExperimentRoundRecord = {
  id: number;
  round_number: number;
  prolific_study_id: string;
  prolific_study_status: 'UNPUBLISHED' | 'ACTIVE' | 'AWAITING_REVIEW' | 'COMPLETED';
  places_requested: number;
  description: string;
  estimated_completion_time: number;
  reward: number;
  device_compatibility: string[];
  created_at: string;
  prolific_study_url: string;
  total_cost: number | null;
  submissions_completed: number | null;
  submissions_in_progress: number | null;
};

type RecommendationRecord = {
  avg_time_per_question_seconds: number;
  remaining_rating_actions: number;
  total_hours_remaining: number;
  recommended_places: number;
  is_complete: boolean;
};

type RaterSessionRecord = {
  rater_id: number;
  session_start: string;
  session_end_time: string;
  session_grace_seconds?: number;
  experiment_name: string;
  experiment_description_markdown?: string | null;
  completion_url: string | null;
  rater_session_token: string;
  // Omitted: the mock serves a stub statement with consent not yet given, so
  // every rater flow goes through the consent screen the way real ones do.
  consent_statement_markdown?: string;
  consented_at?: string | null;
  debrief_markdown?: string | null;
  human_prompt_prefix?: string | null;
  human_prompt_suffix?: string | null;
  forbid_outside_tools?: boolean;
};

// The create form lives in a side panel opened from the page header.
async function openCreatePanel(page: Page) {
  await page.getByTestId('new-experiment-button').click();
  await expect(page.getByTestId('create-drawer')).toBeVisible();
}

const MOCK_CONSENT_MARKDOWN = '## Purpose of the study\n\nMock consent statement.\n\n';

// Ticks the box and agrees on the consent screen, the first thing every rater
// sees. Waits for the screen to be gone so the caller can go straight to
// asserting on whatever comes next (intro or first question).
async function agreeToConsent(page: Page) {
  const screen = page.getByTestId('consent-screen');
  await expect(screen).toBeVisible();
  await screen.getByRole('checkbox').check();
  await screen.getByRole('button', { name: 'I agree' }).click();
  await expect(screen).toHaveCount(0);
}

type RaterAnalyticsRecord = {
  prolific_id: string;
  study_id: string | null;
  session_start: string | null;
  session_end: string | null;
  is_active: boolean;
  timed_out: boolean;
  consent_version: string | null;
  consented_at: string | null;
  num_ratings: number;
  total_response_time_seconds: number;
  avg_response_time_seconds: number;
  avg_confidence: number;
};

type AnalyticsRecord = {
  experiment_name: string;
  overview: {
    total_ratings: number;
    total_questions: number;
    total_raters: number;
    timed_out_raters: number;
    avg_response_time_seconds: number;
    avg_confidence: number;
  };
  questions: unknown[];
  raters: RaterAnalyticsRecord[];
};

type RaterContentBlock =
  | { type: 'text'; text: string }
  | { type: 'image'; url: string; mime_type: string };

type RaterQuestionRecord = {
  id: number;
  question_text: string;
  options: string | null;
  question_type: string;
  parent_question_text?: string | null;
  content?: RaterContentBlock[] | null;
  parent_content?: RaterContentBlock[] | null;
  is_markdown: boolean;
  render_math?: boolean;
};

// A 1x1 PNG: enough for the browser to decode, which is what proves the
// image bytes came back through the API path the backend handed out.
const ONE_PIXEL_PNG = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==',
  'base64',
);
const MEDIA_DIGEST = 'a'.repeat(64);
const MEDIA_URL = `/api/raters/media/${MEDIA_DIGEST}?exp=4102444800&sig=0123456789abcdef0123456789abcdef`;

type MockState = {
  experiments: ExperimentRecord[];
  datasets: DatasetRecord[];
  groups: GroupRecord[];
  uploads: Record<number, UploadRecord[]>;
  rounds: Record<number, ExperimentRoundRecord[]>;
  recommendations: Record<number, RecommendationRecord>;
  statsRequests: string[];
  recommendationRequests: string[];
  datasetPatches: Record<string, unknown>[];
  experimentCreates: Record<string, unknown>[];
  // Every pilot create's body, in order.
  pilotPayloads: Record<string, unknown>[];
  // Pilot check runs per experiment, and every study creation's
  // acknowledge_pilot_check flag, in order.
  pilotCheckRuns: Record<number, PilotCheckRunRecord>;
  pilotCheckRequests: number[];
  // How many GET polls still see the started run in flight before it lands.
  pilotCheckRunningPolls: number;
  launchAcknowledgements: boolean[];
  startRequests: string[];
  previewStartRequests: string[];
  nextQuestionSessionTokens: string[];
  mediaRequests: string[];
  consentSessionTokens: string[];
  experimentPatches: Record<string, unknown>[];
  pinnedQuestionRequests: number[];
  submittedRatings: Record<string, unknown>[];
  submittedFeedback: string[];
  sessionsByExperimentId: Record<number, RaterSessionRecord>;
  analyticsByExperimentId: Record<number, AnalyticsRecord>;
  feedbackByExperimentId: Record<number, Record<string, unknown>>;
  // Experiment ids of every summary request, and what the next one answers
  // (null: the call fails).
  feedbackSummaryRequests: number[];
  feedbackSummaryReply: Record<string, unknown> | null;
  feedbackSummaryPolls: number;
  statsByExperimentId: Record<number, Record<string, unknown>>;
  questionsBySessionToken: Record<string, RaterQuestionRecord>;
  nextExperimentId: number;
  nextDatasetId: number;
  nextGroupId: number;
  nextUploadId: number;
  nextRoundId: number;
};

function buildExperiment(state: MockState, partial: Partial<ExperimentRecord> = {}): ExperimentRecord {
  return {
    id: state.nextExperimentId++,
    name: 'Smoke Test Experiment',
    internal_name: null,
    dataset_filenames: [],
    created_at: '2026-03-09T00:00:00Z',
    num_ratings_per_question: 3,
    session_duration_minutes: 60,
    prolific_completion_url: null,
    question_count: 0,
    rating_count: 0,
    status: 'DRAFT',
    archived_at: null,
    is_markdown: false,
    render_math: false,
    forbid_outside_tools: false,
    assistance_method: 'none',
    needs_attention: false,
    attention_reason: null,
    spend_minor_units: 0,
    group_id: null,
    group_name: null,
    group_dataset_id: null,
    group_dataset_name: null,
    wave: null,
    tags: [],
    // Ready by default so existing pilot coverage is unaffected; the gate has
    // its own test below.
    launch_ready: true,
    launch_blockers: [],
    launch_blocker_fixes: [],
    launch_blocker_summary: null,
    study_flags: [],
    content_warning_details: null,
    consent_statement_ref: null,
    debrief_statement_ref: null,
    // Clean by default so existing launch coverage is unaffected; the gate
    // has its own tests below.
    pilot_check: PILOT_CHECK_PASSED,
    ...partial,
  };
}

/** The same run while still probing assistance: what the stepper shows mid-run. */
function inFlight(run: PilotCheckRunRecord): PilotCheckRunRecord {
  return {
    ...run,
    status: 'running',
    stage: 'assistance',
    stage_detail: '3 of 15 questions probed',
    finished_at: null,
    findings: [],
  };
}

function buildPilotCheckRun(
  experimentId: number,
  partial: Partial<PilotCheckRunRecord> = {},
): PilotCheckRunRecord {
  return {
    id: 1,
    experiment_id: experimentId,
    status: 'passed',
    stage: 'done',
    stage_detail: null,
    stages: [
      { id: 'sampling', label: 'Sample questions' },
      { id: 'assistance', label: 'Probe assistance' },
      { id: 'checks', label: 'Check rendering' },
      { id: 'instructions_coherent', label: 'Review instructions' },
      { id: 'question_coherent', label: 'Review question coherence' },
      { id: 'assistance_useful', label: 'Review assistance usefulness' },
      { id: 'done', label: 'Result' },
    ],
    requested_by: 'dev@local',
    created_at: '2026-03-09T00:03:00Z',
    finished_at: '2026-03-09T00:04:00Z',
    fingerprint: 'fp',
    config_sha256: 'cfg',
    terms_ref: 'standard v1:abc',
    sample_question_ids: [11, 12],
    findings: [
      {
        check: 'consent_configured',
        check_label: 'Consent statement',
        severity: 'info',
        message: 'Raters will be shown the standard v1 consent statement.',
        question_ids: [],
        detail: null,
      },
    ],
    assistance_steps: null,
    judge_model: 'openrouter/anthropic/claude-sonnet-4-6',
    error: null,
    stale: false,
    sample_size: 15,
    ...partial,
  };
}

// The gate's 409 (docs/pilot-check.md): refused unless acknowledged.
async function refuseUnlessAcknowledged(
  route: Route,
  state: MockState,
  experiment: ExperimentRecord | undefined,
  payload: { acknowledge_pilot_check?: boolean },
): Promise<boolean> {
  const acknowledged = payload.acknowledge_pilot_check === true;
  state.launchAcknowledgements.push(acknowledged);
  if (!experiment || !experiment.pilot_check.needs_acknowledgement) return false;
  if (acknowledged) return false;
  await fulfillJson(route, 409, {
    detail: {
      code: 'pilot_check',
      message: `${experiment.pilot_check.reason} Run the pilot check first, or acknowledge and create the draft anyway.`,
      pilot_check: experiment.pilot_check,
    },
  });
  return true;
}

function listTagRecords(state: MockState): { name: string; usage_count: number }[] {
  const usage = new Map<string, { name: string; usage_count: number }>();
  for (const experiment of state.experiments) {
    if (experiment.archived_at !== null) continue;
    for (const tag of experiment.tags) {
      const key = tag.toLowerCase();
      const existing = usage.get(key);
      if (existing) existing.usage_count += 1;
      else usage.set(key, { name: tag, usage_count: 1 });
    }
  }
  return [...usage.values()].sort(
    (a, b) => b.usage_count - a.usage_count || a.name.localeCompare(b.name),
  );
}

function createMockState(): MockState {
  return {
    experiments: [],
    datasets: [],
    groups: [],
    uploads: {},
    rounds: {},
    recommendations: {},
    statsRequests: [],
    recommendationRequests: [],
    datasetPatches: [],
    experimentCreates: [],
    pilotPayloads: [],
    pilotCheckRuns: {},
    pilotCheckRequests: [],
    pilotCheckRunningPolls: 0,
    launchAcknowledgements: [],
    startRequests: [],
    previewStartRequests: [],
    nextQuestionSessionTokens: [],
    mediaRequests: [],
    consentSessionTokens: [],
    experimentPatches: [],
    pinnedQuestionRequests: [],
    submittedRatings: [],
    submittedFeedback: [],
    sessionsByExperimentId: {},
    analyticsByExperimentId: {},
    feedbackByExperimentId: {},
    feedbackSummaryRequests: [],
    feedbackSummaryReply: null,
    feedbackSummaryPolls: 0,
    statsByExperimentId: {},
    questionsBySessionToken: {},
    nextExperimentId: 1,
    nextDatasetId: 1,
    nextGroupId: 1,
    nextUploadId: 1,
    nextRoundId: 1,
  };
}

function extractExperimentId(url: URL): number {
  const match = url.pathname.match(/\/experiments\/(\d+)\//);
  if (!match) {
    throw new Error(`Missing experiment id in path: ${url.pathname}`);
  }
  return Number(match[1]);
}

function buildRound(state: MockState, round: Partial<ExperimentRoundRecord>): ExperimentRoundRecord {
  return {
    id: state.nextRoundId++,
    round_number: 0,
    prolific_study_id: `study-${state.nextRoundId}`,
    prolific_study_status: 'UNPUBLISHED',
    places_requested: 0,
    description: 'Mock study description',
    estimated_completion_time: 60,
    reward: 900,
    device_compatibility: ['desktop'],
    created_at: '2026-03-09T00:00:00Z',
    prolific_study_url: 'https://app.prolific.com/researcher/workspaces/studies/mock-study',
    total_cost: null,
    submissions_completed: null,
    submissions_in_progress: null,
    ...round,
  };
}

async function fulfillJson(route: Route, status: number, body: unknown) {
  await route.fulfill({
    status,
    contentType: 'application/json',
    body: JSON.stringify(body),
  });
}

async function installApiMocks(
  page: Page,
  state: MockState,
  options: {
    prolificEnabled?: boolean;
    currencyCode?: string | null;
    currencySymbol?: string | null;
    spendMinorUnits?: number;
    currentWave?: string;
  } = {}
) {
  const prolificEnabled = options.prolificEnabled ?? true;
  const currencyCode = options.currencyCode ?? null;
  const currencySymbol = options.currencySymbol ?? null;
  const spendMinorUnits = options.spendMinorUnits ?? 0;
  const currentWave = options.currentWave ?? 'fall26';

  await page.context().route('**/api/**', async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const { pathname, search } = url;
    const method = request.method();

    if (pathname === '/api/v1/intercom/tokens/') {
      await route.fulfill({ status: 204, body: '' });
      return;
    }

    if (pathname === '/api/admin/auth/logout') {
      await fulfillJson(route, 200, { ok: true });
      return;
    }

    if (pathname === '/api/admin/platform-status') {
      await fulfillJson(route, 200, {
        prolific_enabled: prolificEnabled,
        currency_code: currencyCode,
        currency_symbol: currencySymbol,
        // Prolific's real rates for a GBP academic workspace: a third on top of
        // rewards, plus VAT on that fee.
        pricing: { fees_percentage: 0.333333, vat_percentage: 0.2, fees_per_submission: 0 },
        current_wave: currentWave,
      });
      return;
    }

    if (pathname === '/api/admin/datasets' && method === 'GET') {
      await fulfillJson(route, 200, state.datasets.map(withCardReadiness));
      return;
    }

    if (pathname === '/api/admin/datasets' && method === 'POST') {
      const payload = request.postDataJSON() as { name: string; waves?: string[] };
      const dataset: DatasetRecord = {
        id: state.nextDatasetId++,
        name: payload.name,
        waves: (payload.waves ?? []).map((wave) => wave.trim().toLowerCase()).filter(Boolean),
        created_at: '2026-03-09T00:00:00Z',
      };
      state.datasets = [...state.datasets, dataset];
      await fulfillJson(route, 200, dataset);
      return;
    }

    const datasetByIdMatch = pathname.match(/^\/api\/admin\/datasets\/(\d+)$/);
    if (datasetByIdMatch && (method === 'GET' || method === 'PATCH')) {
      const index = state.datasets.findIndex((item) => item.id === Number(datasetByIdMatch[1]));
      if (index === -1) {
        await fulfillJson(route, 404, { detail: 'Dataset not found' });
        return;
      }
      if (method === 'PATCH') {
        const payload = request.postDataJSON() as Record<string, unknown> & { waves?: string[] };
        state.datasetPatches.push(payload);
        const waves = payload.waves?.map((wave) => wave.trim().toLowerCase()).filter(Boolean);
        state.datasets[index] = { ...state.datasets[index], ...payload, ...(waves && { waves }) };
      }
      await fulfillJson(route, 200, withCardReadiness(state.datasets[index]));
      return;
    }

    if (pathname === '/api/admin/tags' && method === 'GET') {
      await fulfillJson(route, 200, listTagRecords(state));
      return;
    }

    if (pathname === '/api/admin/experiment-groups' && method === 'GET') {
      const datasetId = url.searchParams.get('dataset_id');
      await fulfillJson(
        route,
        200,
        state.groups.filter((group) => datasetId === null || group.dataset_id === Number(datasetId)),
      );
      return;
    }

    if (pathname === '/api/admin/experiment-groups' && method === 'POST') {
      const payload = request.postDataJSON() as {
        name: string;
        dataset_id: number;
        wave?: string;
      };
      const dataset = state.datasets.find((item) => item.id === payload.dataset_id);
      if (!dataset) {
        await fulfillJson(route, 404, { detail: 'Dataset not found' });
        return;
      }
      const wave = payload.wave?.trim().toLowerCase() || (dataset.waves.length === 1 ? dataset.waves[0] : '');
      if (!wave || (dataset.waves.length > 0 && !dataset.waves.includes(wave))) {
        await fulfillJson(route, 400, { detail: 'Wave is not in the dataset set' });
        return;
      }
      if (state.groups.some((item) => item.dataset_id === dataset.id && item.wave === wave)) {
        await fulfillJson(route, 409, { detail: 'A group for this dataset in wave already exists.' });
        return;
      }
      const group: GroupRecord = {
        id: state.nextGroupId++,
        name: payload.name,
        dataset_id: dataset.id,
        dataset_name: dataset.name,
        wave,
        experiment_count: 0,
        created_at: '2026-03-09T00:00:00Z',
      };
      state.groups = [...state.groups, group];
      await fulfillJson(route, 200, group);
      return;
    }

    if (pathname === '/api/admin/experiments' && method === 'GET') {
      // Mirror the backend's archived filtering so the detail page's per-id
      // fetch (not the list) is what resolves an archived experiment:
      // `include_archived=true` returns both, `archived=true` returns only
      // archived, and the default hides archived rows.
      const includeArchived = url.searchParams.get('include_archived') === 'true';
      const archivedOnly = url.searchParams.get('archived') === 'true';
      const rows = includeArchived
        ? state.experiments
        : archivedOnly
          ? state.experiments.filter((item) => item.archived_at !== null)
          : state.experiments.filter((item) => item.archived_at === null);
      // Page like the backend does: 100 rows unless the caller asks for more.
      const skip = Number(url.searchParams.get('skip') ?? 0);
      const limit = Number(url.searchParams.get('limit') ?? 100);
      await fulfillJson(route, 200, rows.slice(skip, skip + limit));
      return;
    }

    if (pathname === '/api/admin/experiments' && method === 'POST') {
      const payload = request.postDataJSON() as {
        name: string;
        num_ratings_per_question?: number;
        session_duration_minutes: number;
        assistance_method?: string;
        group_id?: number | null;
        tags?: string[];
      };
      state.experimentCreates.push(payload);
      if (payload.name === 'TRIGGER-FAIL') {
        await fulfillJson(route, 400, { detail: 'Could not create experiment' });
        return;
      }
      if (payload.name === 'TRIGGER-422') {
        // FastAPI's real request-validation body for this schema, captured
        // verbatim — including the `input` echoes the UI must not render.
        await fulfillJson(route, 422, {
          detail: [
            {
              type: 'int_parsing',
              loc: ['body', 'num_ratings_per_question'],
              msg: 'Input should be a valid integer, unable to parse string as an integer',
              input: 'three',
            },
            {
              type: 'string_too_long',
              loc: ['body', 'tags', 0],
              msg: 'String should have at most 64 characters',
              input: 'x'.repeat(65),
              ctx: { max_length: 64 },
            },
          ],
        });
        return;
      }
      const group = payload.group_id
        ? state.groups.find((item) => item.id === payload.group_id)
        : undefined;
      // Like the backend, a blank name or ratings target comes from the card.
      const card = state.datasets.find((item) => item.id === group?.dataset_id);
      const experiment = buildExperiment(state, {
        name: payload.name || card?.external_study_name || '',
        num_ratings_per_question:
          payload.num_ratings_per_question ?? card?.num_ratings_per_question ?? 3,
        session_duration_minutes: payload.session_duration_minutes,
        assistance_method: payload.assistance_method ?? 'none',
        group_id: group?.id ?? null,
        group_name: group?.name ?? null,
        group_dataset_id: group?.dataset_id ?? null,
        group_dataset_name: group?.dataset_name ?? null,
        wave: group?.wave ?? null,
        tags: payload.tags ?? [],
      });
      state.experiments = [experiment];
      state.uploads[experiment.id] = [];
      state.rounds[experiment.id] = [];
      state.recommendations[experiment.id] = {
        avg_time_per_question_seconds: 0,
        remaining_rating_actions: 0,
        total_hours_remaining: 0,
        recommended_places: 0,
        is_complete: false,
      };
      await fulfillJson(route, 200, experiment);
      return;
    }

    const duplicateMatch = pathname.match(/^\/api\/admin\/experiments\/(\d+)\/duplicate$/);
    if (duplicateMatch && method === 'POST') {
      const source = state.experiments.find((item) => item.id === Number(duplicateMatch[1]));
      if (!source) {
        await fulfillJson(route, 404, { detail: 'Experiment not found' });
        return;
      }
      // Mirrors duplicate_experiment: a DRAFT copy in the source's group, with
      // a warning when that group's wave is not the current one.
      const copy = buildExperiment(state, {
        name: `${source.name} COPY`,
        group_id: source.group_id,
        group_name: source.group_name,
        group_dataset_id: source.group_dataset_id,
        group_dataset_name: source.group_dataset_name,
        wave: source.wave,
      });
      state.experiments = [...state.experiments, copy];
      state.uploads[copy.id] = [];
      state.rounds[copy.id] = [];
      state.recommendations[copy.id] = {
        avg_time_per_question_seconds: 0,
        remaining_rating_actions: 0,
        total_hours_remaining: 0,
        recommended_places: 0,
        is_complete: false,
      };
      const waveWarning =
        copy.wave !== null && copy.wave !== currentWave
          ? {
              group_wave: copy.wave,
              current_wave: currentWave,
              message:
                `Copied into ${copy.group_name} (wave ${copy.wave}), but the current wave is ` +
                `${currentWave}. If this copy is for ${currentWave}, move it to a ` +
                `${currentWave} group before launch.`,
            }
          : null;
      await fulfillJson(route, 200, { ...copy, wave_warning: waveWarning });
      return;
    }

    const experimentByIdMatch = pathname.match(/^\/api\/admin\/experiments\/(\d+)$/);
    if (experimentByIdMatch && method === 'GET') {
      const experimentId = Number(experimentByIdMatch[1]);
      const experiment = state.experiments.find((item) => item.id === experimentId);
      if (!experiment) {
        await fulfillJson(route, 404, { detail: 'Experiment not found' });
        return;
      }
      await fulfillJson(route, 200, experiment);
      return;
    }

    if (experimentByIdMatch && method === 'PATCH') {
      const experiment = state.experiments.find((item) => item.id === Number(experimentByIdMatch[1]));
      if (!experiment) {
        await fulfillJson(route, 404, { detail: 'Experiment not found' });
        return;
      }
      const payload = request.postDataJSON() as {
        name?: string;
        internal_name?: string;
        group_id?: number | null;
      };
      // Mirrors update_experiment: an omitted group_id is unchanged, null
      // ungroups, and the group locks once the experiment leaves DRAFT.
      if ('group_id' in payload && payload.group_id !== experiment.group_id) {
        if (experiment.status !== 'DRAFT') {
          await fulfillJson(route, 400, { detail: 'Cannot edit group_id' });
          return;
        }
        const group = state.groups.find((item) => item.id === payload.group_id);
        Object.assign(experiment, {
          group_id: group?.id ?? null,
          group_name: group?.name ?? null,
          group_dataset_id: group?.dataset_id ?? null,
          group_dataset_name: group?.dataset_name ?? null,
          wave: group?.wave ?? null,
        });
      }
      if (payload.name !== undefined) experiment.name = payload.name;
      if (payload.internal_name !== undefined) experiment.internal_name = payload.internal_name || null;
      const body = payload as Record<string, unknown>;
      state.experimentPatches.push(body);
      // Mirrors the backend: only fields present in the body change.
      for (const key of [
        'study_flags',
        'content_warning_details',
        'description',
        'system_prompt',
        'human_prompt_prefix',
        'human_prompt_suffix',
        'prolific_pool',
        'is_markdown',
        'render_math',
        'forbid_outside_tools',
      ] as const) {
        if (body[key] !== undefined) {
          (experiment as Record<string, unknown>)[key] = body[key];
        }
      }
      await fulfillJson(route, 200, experiment);
      return;
    }

    if (pathname === '/api/admin/terms' && method === 'GET') {
      await fulfillJson(route, 200, MOCK_TERMS_STATUS);
      return;
    }

    const termsPreviewMatch = pathname.match(/^\/api\/admin\/experiments\/(\d+)\/terms\/preview$/);
    if (termsPreviewMatch && method === 'GET') {
      const experiment = state.experiments.find(
        (item) => item.id === Number(termsPreviewMatch[1]),
      );
      // Mirrors the backend: an unsaved selection in the query wins while
      // nothing is pinned.
      const pinned = experiment?.consent_statement_ref != null;
      const unsaved = !pinned && url.searchParams.get('selection') === 'true';
      const selected = {
        study_flags: unsaved ? url.searchParams.getAll('study_flags') : experiment?.study_flags ?? [],
        content_warning_details: unsaved
          ? url.searchParams.get('content_warning_details') || null
          : experiment?.content_warning_details || null,
      };
      const warned = selected.study_flags.some((flag) => flag === 'sensitive' || flag === 'explicit');
      const debrief = selected.study_flags.includes('deception');
      await fulfillJson(route, 200, {
        pinned,
        consent_ref: warned ? 'warned v1' : 'standard v1',
        consent_markdown: `## Preview consent\n\n${(warned && selected.content_warning_details) || 'No warning.'}\n\n`,
        debrief_ref: debrief ? 'debrief v1' : null,
        debrief_markdown: debrief ? '## Preview debrief\n\nContinue to Prolific.\n\n' : null,
      });
      return;
    }

    if (pathname.endsWith('/upload') && method === 'POST') {
      const experimentId = extractExperimentId(url);
      const upload = {
        id: state.nextUploadId++,
        filename: 'sample_questions.csv',
        uploaded_at: '2026-03-09T00:01:00Z',
        question_count: 2,
        dataset_meta: null,
      };
      state.uploads[experimentId] = [upload];
      const experiment = state.experiments.find((item) => item.id === experimentId);
      if (experiment) {
        experiment.question_count = 2;
      }
      await fulfillJson(route, 200, {
        message: 'Uploaded 2 questions',
        meta_applied: [],
        meta_conflicts: [],
      });
      return;
    }

    if (pathname.endsWith('/uploads') && method === 'GET') {
      const experimentId = extractExperimentId(url);
      await fulfillJson(route, 200, state.uploads[experimentId] || []);
      return;
    }

    if (pathname.endsWith('/stats') && method === 'GET') {
      const experimentId = extractExperimentId(url);
      state.statsRequests.push(search);
      const experiment = state.experiments.find((item) => item.id === experimentId);
      const override = state.statsByExperimentId[experimentId];
      await fulfillJson(route, 200, override ?? {
        experiment_name: experiment?.name ?? 'Unknown',
        total_questions: experiment?.question_count ?? 0,
        questions_complete: 0,
        total_ratings: 0,
        effective_ratings: 0,
        total_raters: 0,
        target_ratings_per_question: experiment?.num_ratings_per_question ?? 3,
      });
      return;
    }

    if (pathname.startsWith('/api/admin/') && pathname.endsWith('/feedback/summary') && method === 'POST') {
      const experimentId = extractExperimentId(url);
      state.feedbackSummaryRequests.push(experimentId);
      const feedback = state.feedbackByExperimentId[experimentId];
      if (state.feedbackSummaryPolls > 0) {
        feedback.summary_writing = true;
      } else if (state.feedbackSummaryReply) {
        feedback.summary = state.feedbackSummaryReply;
      } else {
        feedback.summary_error = "Couldn't write the summary (RuntimeError). Try again.";
      }
      await fulfillJson(route, 202, { status: 'writing' });
      return;
    }

    if (pathname.startsWith('/api/admin/') && pathname.endsWith('/feedback') && method === 'GET') {
      const feedback = state.feedbackByExperimentId[extractExperimentId(url)];
      if (feedback?.summary_writing && --state.feedbackSummaryPolls <= 0) {
        feedback.summary_writing = false;
        feedback.summary = state.feedbackSummaryReply;
      }
      await fulfillJson(route, 200, feedback);
      return;
    }

    if (pathname.endsWith('/analytics') && method === 'GET') {
      const analytics = state.analyticsByExperimentId[extractExperimentId(url)];
      await fulfillJson(route, 200, analytics ?? {
        experiment_name: 'Smoke Test Experiment',
        overview: {
          total_ratings: 0,
          total_questions: 2,
          total_raters: 0,
          timed_out_raters: 0,
          avg_response_time_seconds: 0,
          avg_confidence: 0,
        },
        questions: [],
        raters: [],
      });
      return;
    }

    if (pathname.endsWith('/prolific/recommend') && method === 'GET') {
      const experimentId = extractExperimentId(url);
      state.recommendationRequests.push(search);
      await fulfillJson(route, 200, state.recommendations[experimentId]);
      return;
    }

    if (pathname.endsWith('/pilot-check') && method === 'GET') {
      const experimentId = extractExperimentId(url);
      const run = state.pilotCheckRuns[experimentId];
      if (!run) {
        await fulfillJson(route, 200, null);
        return;
      }
      if (state.pilotCheckRunningPolls > 0) {
        state.pilotCheckRunningPolls -= 1;
        await fulfillJson(route, 200, inFlight(run));
        return;
      }
      await fulfillJson(route, 200, run);
      return;
    }

    if (pathname.endsWith('/pilot-check') && method === 'POST') {
      // The run lands at once: the card's next poll sees it finished.
      const experimentId = extractExperimentId(url);
      state.pilotCheckRequests.push(experimentId);
      const run = buildPilotCheckRun(experimentId, {
        id: state.pilotCheckRequests.length,
        status: 'warnings',
        findings: [
          {
            check: 'question_renders',
            check_label: 'Question rendering',
            severity: 'warning',
            message: 'The options contain duplicates.',
            question_ids: [12],
            detail: 'Yes|Yes',
          },
          {
            check: 'consent_configured',
            check_label: 'Consent statement',
            severity: 'info',
            message: 'Raters will be shown the standard v1 consent statement.',
            question_ids: [],
            detail: null,
          },
        ],
      });
      state.pilotCheckRuns[experimentId] = run;
      const experiment = state.experiments.find((item) => item.id === experimentId);
      if (experiment) {
        experiment.pilot_check = {
          state: 'warnings',
          run_id: run.id,
          created_at: run.created_at,
          finished_at: run.finished_at,
          counts: { error: 0, warning: 1, info: 1 },
          needs_acknowledgement: true,
          reason: 'The last pilot check found 0 error(s) and 1 warning(s).',
        };
      }
      // The card sees the run probing assistance once, then lands on the next poll.
      state.pilotCheckRunningPolls = 1;
      await fulfillJson(route, 202, inFlight(run));
      return;
    }

    if (pathname.endsWith('/prolific/rounds') && method === 'GET') {
      const experimentId = extractExperimentId(url);
      await fulfillJson(route, 200, state.rounds[experimentId] || []);
      return;
    }

    if (pathname.endsWith('/prolific/sync-spend') && method === 'POST') {
      await fulfillJson(route, 200, { spend_minor_units: spendMinorUnits });
      return;
    }

    if (pathname.endsWith('/prolific/pilot') && method === 'POST') {
      const experimentId = extractExperimentId(url);
      const payload = request.postDataJSON() as {
        description: string;
        estimated_completion_time: number;
        reward: number;
        pilot_places: number;
        acknowledge_pilot_check?: boolean;
      };
      state.pilotPayloads.push(payload);
      const gated = state.experiments.find((item) => item.id === experimentId);
      if (await refuseUnlessAcknowledged(route, state, gated, payload)) return;
      const pilot = buildRound(state, {
        round_number: 0,
        prolific_study_id: 'study-pilot-1',
        prolific_study_status: 'UNPUBLISHED',
        places_requested: payload.pilot_places,
        prolific_study_url: 'https://app.prolific.com/researcher/workspaces/studies/study-pilot-1',
      });
      state.rounds[experimentId] = [pilot];
      state.recommendations[experimentId] = {
        avg_time_per_question_seconds: 42,
        remaining_rating_actions: 320,
        total_hours_remaining: 3.7,
        recommended_places: 4,
        is_complete: false,
      };
      const experiment = state.experiments.find((item) => item.id === experimentId);
      if (experiment) {
        experiment.prolific_completion_url = 'https://app.prolific.com/submissions/complete?cc=TEST1234';
      }
      await fulfillJson(route, 200, pilot);
      return;
    }

    const publishMatch = pathname.match(/\/prolific\/rounds\/(\d+)\/publish$/);
    if (publishMatch && method === 'POST') {
      const experimentId = extractExperimentId(url);
      const roundId = Number(publishMatch[1]);
      const round = (state.rounds[experimentId] || []).find((item) => item.id === roundId);
      if (!round) {
        await fulfillJson(route, 404, { detail: 'Experiment round not found' });
        return;
      }
      round.prolific_study_status = 'ACTIVE';
      await fulfillJson(route, 200, { message: 'Study published on Prolific', status: 'ACTIVE' });
      return;
    }

    const closeMatch = pathname.match(/\/prolific\/rounds\/(\d+)\/close$/);
    if (closeMatch && method === 'POST') {
      const experimentId = extractExperimentId(url);
      const roundId = Number(closeMatch[1]);
      const round = (state.rounds[experimentId] || []).find((item) => item.id === roundId);
      if (!round) {
        await fulfillJson(route, 404, { detail: 'Experiment round not found' });
        return;
      }
      round.prolific_study_status = 'AWAITING_REVIEW';
      await fulfillJson(route, 200, { message: 'Round closed on Prolific', status: 'AWAITING_REVIEW' });
      return;
    }

    if (pathname.endsWith('/prolific/rounds') && method === 'POST') {
      const experimentId = extractExperimentId(url);
      const payload = request.postDataJSON() as { places: number };
      const nextRoundNumber = (state.rounds[experimentId] || []).length;
      const round = buildRound(state, {
        round_number: nextRoundNumber,
        prolific_study_id: `study-round-${nextRoundNumber}`,
        prolific_study_status: 'UNPUBLISHED',
        places_requested: payload.places,
        prolific_study_url: `https://app.prolific.com/researcher/workspaces/studies/study-round-${nextRoundNumber}`,
      });
      state.rounds[experimentId] = [...(state.rounds[experimentId] || []), round];
      await fulfillJson(route, 200, round);
      return;
    }

    if (pathname === '/api/raters/start' && method === 'POST') {
      state.startRequests.push(search);
      state.previewStartRequests.push(search);
      const experimentId = Number(url.searchParams.get('experiment_id') || '0');
      const experiment = state.experiments.find((item) => item.id === experimentId);
      const session =
        state.sessionsByExperimentId[experimentId] || {
          rater_id: 101,
          session_start: '2026-03-09T00:02:00Z',
          session_end_time: '2099-03-09T01:02:00Z',
          experiment_name: experiment?.name ?? 'Smoke Test Experiment',
          completion_url:
            experiment?.prolific_completion_url ??
            'https://app.prolific.com/submissions/complete?cc=TEST1234',
          rater_session_token: `token-exp-${experimentId || 'default'}`,
        };
      await fulfillJson(route, 200, {
        consent_statement_markdown: MOCK_CONSENT_MARKDOWN,
        consented_at: null,
        debrief_markdown: null,
        ...session,
      });
      return;
    }

    if (pathname === '/api/raters/consent' && method === 'POST') {
      state.consentSessionTokens.push(request.headers()['x-rater-session'] || '');
      // Mirrors the backend: the clock starts at consent and the token is
      // reissued (unchanged here so token-based assertions keep working).
      const token = request.headers()['x-rater-session'] || '';
      const consentedSession = Object.values(state.sessionsByExperimentId).find(
        (item) => item.rater_session_token === token,
      );
      await fulfillJson(route, 200, {
        consented_at: '2026-03-09T00:02:30Z',
        // Keep the mocked session's own window so intro timing assertions hold.
        session_start: consentedSession?.session_start ?? '2026-03-09T00:02:30Z',
        session_end_time: consentedSession?.session_end_time ?? '2099-03-09T01:02:30Z',
        session_grace_seconds: consentedSession?.session_grace_seconds ?? 0,
        rater_session_token: token,
      });
      return;
    }

    if (pathname.startsWith('/api/raters/media/') && method === 'GET') {
      state.mediaRequests.push(`${pathname}?${url.searchParams.toString()}`);
      await route.fulfill({
        status: 200,
        contentType: 'image/png',
        headers: { 'cache-control': 'private, max-age=600' },
        body: ONE_PIXEL_PNG,
      });
      return;
    }

    if (pathname === '/api/raters/next-question' && method === 'GET') {
      const sessionToken = request.headers()['x-rater-session'] || '';
      state.nextQuestionSessionTokens.push(sessionToken);
      await fulfillJson(
        route,
        200,
        state.questionsBySessionToken[sessionToken] || {
          id: 500,
          question_text: 'Is this workflow ready for release?',
          options: 'Yes|No',
          question_type: 'MC',
          is_markdown: false,
        }
      );
      return;
    }

    const pinnedQuestionMatch = pathname.match(/^\/api\/raters\/questions\/(\d+)$/);
    if (pinnedQuestionMatch && method === 'GET') {
      const questionId = Number(pinnedQuestionMatch[1]);
      state.pinnedQuestionRequests.push(questionId);
      await fulfillJson(route, 200, {
        id: questionId,
        question_id: `dataset-q-${questionId}`,
        question_text: `Pinned question ${questionId}`,
        options: 'Yes|No',
        question_type: 'MC',
        is_markdown: false,
      });
      return;
    }

    if (pathname === '/api/raters/submit' && method === 'POST') {
      state.submittedRatings.push(request.postDataJSON());
      await fulfillJson(route, 200, { id: 1, success: true });
      return;
    }

    if (pathname === '/api/raters/session-status' && method === 'GET') {
      await fulfillJson(route, 200, {
        is_active: true,
        time_remaining_seconds: 3600,
        grace_seconds_remaining: 3600 + 300,
        questions_completed: 0,
      });
      return;
    }

    if (pathname === '/api/raters/end-session' && method === 'POST') {
      await fulfillJson(route, 200, { message: 'ok' });
      return;
    }

    if (pathname === '/api/raters/feedback' && method === 'POST') {
      state.submittedFeedback.push(request.postDataJSON().feedback);
      await fulfillJson(route, 200, { message: 'ok' });
      return;
    }

    throw new Error(`Unhandled API request: ${method} ${pathname}`);
  });
}

test.beforeEach(async ({ page }) => {
  page.on('dialog', (dialog) => dialog.accept());
});

test('a long-context experiment is created with its own session length', async ({ page }) => {
  const state = createMockState();
  await installApiMocks(page, state);

  await page.goto('/admin');

  await openCreatePanel(page);
  await page.getByTestId('experiment-name-input').fill('Two Hour Reading Task');
  await page.getByTestId('ratings-per-question-input').fill('3');
  await page.getByTestId('session-duration-input').fill('120');
  await page.getByRole('button', { name: 'Create Experiment' }).click();

  await expect(page.getByRole('heading', { name: 'Two Hour Reading Task' })).toBeVisible();
  expect(state.experiments[0].session_duration_minutes).toBe(120);

  // The pilot form's rater-count hint quotes the real session length rather
  // than the hard-coded hour it used to claim.
  await page.getByTestId('tab-launch').click();
  await expect(page.getByText(/Each rater does one 2 hour session/)).toBeVisible();
});

test('editing a round warns when the estimate exceeds the session length', async ({ page }) => {
  const state = createMockState();
  state.experiments = [
    buildExperiment(state, {
      id: 1,
      name: 'Round Edit Experiment',
      question_count: 2,
      session_duration_minutes: 60,
      status: 'LAUNCH',
    }),
  ];
  state.nextExperimentId = 2;
  state.uploads[1] = [];
  state.rounds[1] = [buildRound(state, { round_number: 0, estimated_completion_time: 30 })];
  state.recommendations[1] = {
    avg_time_per_question_seconds: 0,
    remaining_rating_actions: 0,
    total_hours_remaining: 0,
    recommended_places: 0,
    is_complete: false,
  };

  await installApiMocks(page, state);
  await page.goto('/admin/experiments/1');
  await page.getByTestId('tab-launch').click();

  await page.getByRole('button', { name: 'Edit', exact: true }).first().click();
  const estimate = page.getByTestId('edit-round-time-0');
  await expect(estimate).toBeVisible();

  await expect(page.getByTestId('edit-round-estimate-warning-0')).toHaveCount(0);
  // Past the session length the study would advertise unfinishable work.
  await estimate.fill('90');
  await expect(page.getByTestId('edit-round-estimate-warning-0')).toBeVisible();
});

test('the rater intro states the session length before they commit', async ({ page }) => {
  const state = createMockState();
  state.experiments = [
    buildExperiment(state, {
      id: 1,
      name: 'Expectations Experiment',
      question_count: 1,
      session_duration_minutes: 110,
      prolific_completion_url: 'https://app.prolific.com/submissions/complete?cc=TEST1234',
    }),
  ];
  state.nextExperimentId = 2;
  state.uploads[1] = [];
  state.rounds[1] = [];
  state.recommendations[1] = {
    avg_time_per_question_seconds: 0,
    remaining_rating_actions: 0,
    total_hours_remaining: 0,
    recommended_places: 0,
    is_complete: false,
  };
  const start = new Date();
  state.sessionsByExperimentId[1] = {
    rater_id: 401,
    session_start: start.toISOString(),
    session_end_time: new Date(start.getTime() + 110 * 60000).toISOString(),
    session_grace_seconds: 300,
    experiment_name: 'Expectations Experiment',
    experiment_description_markdown: 'Read each passage carefully.\n\n',
    completion_url: 'https://app.prolific.com/submissions/complete?cc=TEST1234',
    rater_session_token: 'token-expectations',
  };
  state.questionsBySessionToken['token-expectations'] = {
    id: 701,
    question_id: 'exp-q',
    question_text: 'Does the intro set expectations?',
    options: 'Yes|No',
    question_type: 'MC',
    is_markdown: false,
  };

  await installApiMocks(page, state);
  await page.goto(RATER_URL);
  await agreeToConsent(page);

  const expectations = page.getByTestId('session-expectations');
  await expect(expectations).toBeVisible();
  await expect(expectations).toContainText('Before you start');
  await expect(expectations).toContainText('you have 1 hour 50 minutes in total.');
  await expect(expectations).toContainText('If the time runs out');
  await expect(expectations).toContainText('an extra 5 minutes to finish and submit it.');
});

// Whether a copy / cut / paste / drop on the text goes through (true) or is
// cancelled by the page (false).
const clipboardAllowed = (page: Page, text: string) =>
  page.getByText(text).evaluate((el) =>
    ['copy', 'cut', 'paste', 'drop'].map((type) =>
      el.dispatchEvent(new Event(type, { bubbles: true, cancelable: true })),
    ),
  );

test('a rater may use AI tools and copy the question unless the experiment restricts them', async ({ page }) => {
  const state = createMockState();
  seedRaterWithQuestion(state, {
    id: 703,
    question_text: 'Is this question open to copying?',
    options: 'Yes|No',
    question_type: 'MC',
    is_markdown: false,
  });
  state.sessionsByExperimentId[1].experiment_description_markdown = 'Rate each item.';

  await installApiMocks(page, state);
  await page.goto(RATER_URL);
  await agreeToConsent(page);
  await expect(page.getByTestId('outside-tools-policy')).toContainText('use them however you like');
  await page.getByRole('button', { name: 'Continue' }).click();

  await expect(page.getByText('Is this question open to copying?')).toBeVisible();
  await expect(page.locator('.rater-no-copy')).toHaveCount(0);
  expect(await clipboardAllowed(page, 'Is this question open to copying?')).toEqual([true, true, true, true]);
});

test('a restricted experiment forbids AI tools on the intro and blocks copy and paste while rating', async ({ page, context }) => {
  const state = createMockState();
  seedRaterWithQuestion(state, {
    id: 704,
    question_text: 'Is this question closed to copying?',
    options: 'Yes|No',
    question_type: 'MC',
    is_markdown: false,
    parent_question_text: `RESTRICTED DOCUMENT ${'padding '.repeat(400)}`,
  });
  // No description: the ban alone is enough to show the intro screen.
  state.sessionsByExperimentId[1].forbid_outside_tools = true;

  await installApiMocks(page, state);
  await page.goto(RATER_URL);
  await agreeToConsent(page);
  const policy = page.getByTestId('outside-tools-policy');
  await expect(policy).toContainText('Internet and AI tools: strictly forbidden. Do not use web search');
  await expect(policy).not.toContainText('built into this study');
  await expect(page.getByTestId('session-expectations')).not.toContainText('however you like');
  await page.getByRole('button', { name: 'Continue' }).click();

  const question = page.getByText('Is this question closed to copying?');
  await expect(question).toBeVisible();
  expect(await question.evaluate((el) => getComputedStyle(el).userSelect)).toBe('none');
  expect(await clipboardAllowed(page, 'Is this question closed to copying?')).toEqual([false, false, false, false]);

  const popupPromise = context.waitForEvent('page');
  await page.getByRole('link', { name: 'Open document in new tab' }).click();
  const popup = await popupPromise;
  expect((await clipboardAllowed(popup, 'RESTRICTED DOCUMENT'))[0]).toBe(false);

  // The ban stays readable from the rating screen.
  await page.getByTestId('instructions-button').click();
  await expect(page.getByRole('dialog').getByTestId('outside-tools-policy')).toContainText('strictly forbidden');
});

test('the rating screen reopens the intro instructions in a scrollable dialog', async ({ page }) => {
  const state = createMockState();
  seedRaterWithQuestion(state, {
    id: 702,
    question_text: 'Can the instructions be reopened?',
    options: 'Yes|No',
    question_type: 'MC',
    is_markdown: false,
  });
  state.sessionsByExperimentId[1].experiment_description_markdown =
    `## Guidelines\n\n${'A long paragraph of study guidance for the rater.\n\n'.repeat(40)}Final guideline.\n\n`;

  await installApiMocks(page, state);
  await page.goto(RATER_URL);
  await agreeToConsent(page);
  await page.getByRole('button', { name: 'Continue' }).click();
  await expect(page.getByText('Can the instructions be reopened?')).toBeVisible();

  // The button floats below the status panel, not in it; pointing at it
  // leaves the clocks collapsed and their help closed.
  await expect(page.getByTestId('rater-status-panel').getByTestId('instructions-button')).toHaveCount(0);
  const opener = page.getByTestId('instructions-button');
  await opener.hover();
  await expect(page.getByTestId('rater-status-help')).toHaveCount(0);
  await expect(page.getByTestId('completed-count')).toBeHidden();
  await opener.click();
  const dialog = page.getByRole('dialog', { name: state.sessionsByExperimentId[1].experiment_name });
  await expect(dialog).toBeVisible();
  await expect(dialog.getByTestId('session-expectations')).toBeVisible();
  await expect(dialog.getByRole('heading', { name: 'Guidelines' })).toBeVisible();

  // The instructions scroll inside the dialog; the page behind stays put.
  // They open focused, so the keyboard scrolls them straight away.
  const body = dialog.getByTestId('study-instructions-body');
  await expect(body).toBeFocused();
  expect(await body.evaluate((el) => el.scrollHeight > el.clientHeight)).toBe(true);
  await page.keyboard.press('PageDown');
  await expect.poll(() => body.evaluate((el) => el.scrollTop)).toBeGreaterThan(0);
  expect(await page.evaluate(() => document.body.style.overflow)).toBe('hidden');
  await dialog.getByText('Final guideline.').scrollIntoViewIfNeeded();
  const back = dialog.getByRole('button', { name: 'Back to rating' });
  const close = dialog.getByRole('button', { name: 'Close instructions' });
  await expect(back).toBeInViewport();

  // Tab wraps around inside the dialog in both directions.
  await back.focus();
  await page.keyboard.press('Tab');
  await expect(close).toBeFocused();
  await page.keyboard.press('Shift+Tab');
  await expect(back).toBeFocused();

  await page.keyboard.press('Escape');
  await expect(dialog).toHaveCount(0);
  await expect(opener).toBeFocused();
  expect(await page.evaluate(() => document.body.style.overflow)).toBe('');

  // The close button returns focus to the opener too.
  await opener.click();
  await close.click();
  await expect(dialog).toHaveCount(0);
  await expect(opener).toBeFocused();

  // A right-click on the backdrop leaves the dialog open; a left click closes it.
  await opener.click();
  await page.mouse.click(5, 5, { button: 'right' });
  await expect(dialog).toBeVisible();
  await page.mouse.click(5, 5);
  await expect(dialog).toHaveCount(0);

  await opener.click();
  await back.click();
  await expect(dialog).toHaveCount(0);
  await expect(page.getByText('Can the instructions be reopened?')).toBeVisible();
});

test('create experiment and upload CSV shows the upload and success toast', async ({ page }) => {
  const state = createMockState();
  await installApiMocks(page, state);

  await page.goto('/admin');

  await openCreatePanel(page);
  await page.getByTestId('experiment-name-input').fill('Hour Breakdown Smoke Test');
  await page.getByTestId('ratings-per-question-input').fill('3');
  await page.getByRole('button', { name: 'Create Experiment' }).click();

  await expect(page.getByRole('heading', { name: 'Hour Breakdown Smoke Test' })).toBeVisible();

  // Post-creation lands on Overview; upload lives on the Questions tab.
  await page.getByTestId('tab-questions').click();
  const csvPath = fileURLToPath(new URL('./fixtures/sample_questions.csv', import.meta.url));
  await page.getByTestId('upload-csv-input').setInputFiles(csvPath);
  await page.getByTestId('upload-csv-button').click();

  await expect(page.getByText('sample_questions.csv')).toBeVisible();
  await expect(page.getByText('2 questions', { exact: true })).toBeVisible();
  await expect(page.getByText('Uploaded 2 questions')).toBeVisible();

  // Pilot form lives on the Launch tab. When Prolific is enabled we
  // deliberately don't show a Prolific-mode banner (would be noise in prod).
  await page.getByTestId('tab-launch').click();
  await expect(page.getByTestId('prolific-mode-notice')).toHaveCount(0);
  await expect(page.getByTestId('run-pilot-button')).toBeVisible();
});

test('a slow upload shows progress and re-enables the form when it finishes', async ({ page }) => {
  const state = createMockState();
  await installApiMocks(page, state);

  // Hold the upload response open so the in-flight UI is observable. The
  // bytes are already sent by then, so this exercises the 'processing' phase.
  let releaseUpload: () => void = () => {};
  const uploadHeld = new Promise<void>((resolve) => {
    releaseUpload = resolve;
  });
  await page.route('**/experiments/*/upload', async (route) => {
    await uploadHeld;
    await route.fallback();
  });

  await page.goto('/admin');
  await openCreatePanel(page);
  await page.getByTestId('experiment-name-input').fill('Slow Upload Test');
  await page.getByTestId('ratings-per-question-input').fill('3');
  await page.getByRole('button', { name: 'Create Experiment' }).click();
  await expect(page.getByRole('heading', { name: 'Slow Upload Test' })).toBeVisible();

  await page.getByTestId('tab-questions').click();
  const csvPath = fileURLToPath(new URL('./fixtures/sample_questions.csv', import.meta.url));
  await page.getByTestId('upload-csv-input').setInputFiles(csvPath);
  await page.getByTestId('upload-csv-button').click();

  // Which phase shows depends on when the bytes clear the wire, so assert the
  // panel is up and naming the file rather than pinning it to one phase.
  const progress = page.getByTestId('upload-progress');
  await expect(progress).toBeVisible();
  await expect(progress).toContainText('sample_questions.csv');
  await expect(page.getByTestId('upload-csv-button')).toBeDisabled();
  await expect(page.getByTestId('upload-csv-input')).toBeDisabled();

  releaseUpload();

  await expect(page.getByText('Uploaded 2 questions')).toBeVisible();
  // Snapshot, not a retrying assertion: the panel must already be gone the
  // moment the success toast paints. A retrying toHaveCount(0) would happily
  // pass while the two contradicted each other for a few hundred ms.
  expect(await progress.count()).toBe(0);
  await expect(page.getByTestId('upload-csv-input')).toBeEnabled();
});

test('run pilot, close it, and launch a round from an experiment with uploaded questions', async ({ page }) => {
  const state = createMockState();
  state.experiments = [
    buildExperiment(state, {
      id: 1,
      name: 'Hour Breakdown Smoke Test',
      num_ratings_per_question: 3,
      question_count: 2,
      prolific_completion_url: null,
    }),
  ];
  state.nextExperimentId = 2;
  state.uploads[1] = [
    {
      id: 1,
      filename: 'sample_questions.csv',
      uploaded_at: '2026-03-09T00:01:00Z',
      question_count: 2,
      dataset_meta: null,
    },
  ];
  state.rounds[1] = [];
  state.recommendations[1] = {
    avg_time_per_question_seconds: 0,
    remaining_rating_actions: 0,
    total_hours_remaining: 0,
    recommended_places: 0,
    is_complete: false,
  };

  await installApiMocks(page, state);
  await page.goto('/admin/experiments/1');

  // Pilot form and round controls all live on the Launch tab.
  await page.getByTestId('tab-launch').click();
  await page.getByTestId('pilot-description-input').fill('Pilot description for smoke coverage');
  await page.getByTestId('pilot-estimated-completion-time-input').fill('60');
  await page.getByTestId('pilot-reward-input').fill('900');
  await page.getByTestId('pilot-places-input').fill('5');
  await page.getByTestId('run-pilot-button').click();

  // The default mock experiment has a passed pilot check, so no gate dialog.
  await expect(page.getByText('Pilot Round', { exact: true })).toBeVisible();
  await expect(page.getByTestId('pilot-check-dialog')).toHaveCount(0);
  expect(state.launchAcknowledgements).toEqual([false]);
  await expect(page.getByTestId('publish-round-0')).toBeVisible();
  await expect(page.getByTestId('completion-url-input')).toContainText(
    'https://app.prolific.com/submissions/complete?cc=TEST1234'
  );
  // No next round is recommended while the previous one is still open.
  await expect(page.getByTestId('recommendation-panel')).toHaveCount(0);

  await page.getByTestId('publish-round-0').click();
  await expect(page.getByTestId('close-round-0')).toBeVisible();
  await expect(page.getByTestId('study-rounds-list').getByText('ACTIVE')).toBeVisible();

  await page.getByTestId('close-round-0').click();
  await expect(page.getByTestId('study-rounds-list').getByText('AWAITING_REVIEW')).toBeVisible();
  await expect(page.getByTestId('recommendation-panel')).toContainText('Recommendation for next round');
  await expect(page.getByTestId('launch-round-button')).toBeVisible();

  await page.getByTestId('launch-round-button').click();
  await expect(page.getByTestId('study-rounds-list').getByText('Round 1')).toBeVisible();
  await expect(page.getByTestId('study-rounds-list').getByText('4 places', { exact: true })).toBeVisible();
  await expect(page.getByTestId('publish-round-1')).toBeVisible();

  const exportLink = page.getByTestId('export-link');
  await expect(exportLink).toHaveAttribute('href', /\/api\/admin\/experiments\/1\/export$/);
  await expect(page.getByTestId('export-documents-link')).toHaveAttribute(
    'href',
    /\/api\/admin\/experiments\/1\/export\/documents$/
  );
  // include-preview toggle lives on the Overview panel.
  await page.getByTestId('tab-overview').click();
  await page.getByTestId('include-preview-toggle').click();
  await expect(exportLink).toHaveAttribute('href', /include_preview=true/);
  await expect
    .poll(() => state.statsRequests.some((query) => query.includes('include_preview=true')))
    .toBeTruthy();
  await expect
    .poll(() => state.recommendationRequests.some((query) => query.includes('include_preview=true')))
    .toBeTruthy();
});

test('preview participant link opens /rate with preview mode and starts one preview session', async ({ page, context }) => {
  const state = createMockState();
  state.experiments = [
    buildExperiment(state, {
      id: 1,
      name: 'Preview Experiment',
      question_count: 2,
      prolific_completion_url: 'https://app.prolific.com/submissions/complete?cc=TEST1234',
    }),
  ];
  state.nextExperimentId = 2;
  state.uploads[1] = [
    {
      id: 1,
      filename: 'sample_questions.csv',
      uploaded_at: '2026-03-09T00:00:00Z',
      question_count: 2,
      dataset_meta: null,
    },
  ];
  state.rounds[1] = [];
  state.recommendations[1] = {
    avg_time_per_question_seconds: 0,
    remaining_rating_actions: 0,
    total_hours_remaining: 0,
    recommended_places: 0,
    is_complete: false,
  };

  await installApiMocks(page, state);
  await page.goto('/admin/experiments/1');

  // Preview button lives on the Launch tab.
  await page.getByTestId('tab-launch').click();
  const popupPromise = context.waitForEvent('page');
  await page.getByTestId('preview-participant-button').click();
  const popup = await popupPromise;
  await popup.waitForLoadState('networkidle');

  await expect(popup).toHaveURL(/preview=true/);
  await expect(popup.getByText('Preview mode')).toBeVisible();
  await expect(popup.getByText('Preview Experiment')).toBeVisible();
  await agreeToConsent(popup);
  await expect(popup.getByText('Is this workflow ready for release?')).toBeVisible();
  await expect.poll(() => state.previewStartRequests.length).toBe(1);
  await expect(state.previewStartRequests[0]).toContain('preview=true');
});

test('the question in hand survives the deadline and can still be submitted', async ({ page }) => {
  const state = createMockState();
  state.experiments = [
    buildExperiment(state, {
      id: 1,
      name: 'Grace Window Experiment',
      question_count: 1,
      prolific_completion_url: 'https://app.prolific.com/submissions/complete?cc=TEST1234',
    }),
  ];
  state.nextExperimentId = 2;
  state.uploads[1] = [];
  state.rounds[1] = [];
  state.recommendations[1] = {
    avg_time_per_question_seconds: 0,
    remaining_rating_actions: 0,
    total_hours_remaining: 0,
    recommended_places: 0,
    is_complete: false,
  };
  state.sessionsByExperimentId[1] = {
    rater_id: 303,
    session_start: '2026-03-09T00:05:00Z',
    // Two seconds out, so the deadline lands while the page is open.
    session_end_time: new Date(Date.now() + 2000).toISOString(),
    session_grace_seconds: 300,
    experiment_name: 'Grace Window Experiment',
    completion_url: 'https://app.prolific.com/submissions/complete?cc=TEST1234',
    rater_session_token: 'token-grace',
  };
  state.questionsBySessionToken['token-grace'] = {
    id: 601,
    question_id: 'grace-q',
    question_text: 'Does the grace window keep this answer?',
    options: 'Yes|No',
    question_type: 'MC',
    is_markdown: false,
  };

  await installApiMocks(page, state);
  await page.goto(RATER_URL);
  await agreeToConsent(page);

  await expect(page.getByText('Does the grace window keep this answer?')).toBeVisible();

  // The clock runs out with the question still on screen.
  await expect(page.getByTestId('grace-banner')).toBeVisible({ timeout: 10000 });
  await expect(page.getByTestId('timer-grace')).toBeVisible();

  // Crucially the question is still there — pre-#102 it was unmounted and the
  // in-progress answer discarded.
  await expect(page.getByText('Does the grace window keep this answer?')).toBeVisible();

  await page.getByRole('button', { name: 'Yes', exact: true }).click();
  await page.getByRole('button', { name: 'Moderately confident' }).click();
  await page.getByRole('button', { name: /submit/i }).click();

  // The optional feedback screen comes first, and holds the redirect: well
  // past the completion card's 3 seconds the rater is still here.
  await page.route('https://app.prolific.com/**', (route) =>
    route.fulfill({ status: 200, contentType: 'text/html', body: 'prolific' }),
  );
  await expect(page.getByTestId('feedback-screen')).toBeVisible();
  await expect(page.getByTestId('feedback-prolific-note')).toBeVisible();
  await expect(page.getByTestId('feedback-submit')).toBeDisabled();
  await page.waitForTimeout(3500);
  await expect(page).toHaveURL(/\/rate\?/);
  await page.getByTestId('feedback-input').fill('The timer was hard to see.');
  await page.getByTestId('feedback-submit').click();

  await expect(page.getByRole('heading', { name: 'Session Complete' })).toBeVisible();
  expect(state.submittedFeedback).toEqual(['The timer was hard to see.']);
  // Then the usual automatic return to Prolific, completion code intact.
  await page.waitForURL('https://app.prolific.com/submissions/complete?cc=TEST1234');
});

test('twenty minutes on one question warns the rater but still takes the answer', async ({
  page,
}) => {
  const state = createMockState();
  state.experiments = [
    buildExperiment(state, {
      id: 1,
      name: 'Question Timer Experiment',
      question_count: 1,
      prolific_completion_url: 'https://app.prolific.com/submissions/complete?cc=TEST1234',
    }),
  ];
  state.nextExperimentId = 2;
  state.uploads[1] = [];
  state.rounds[1] = [];
  state.recommendations[1] = {
    avg_time_per_question_seconds: 0,
    remaining_rating_actions: 0,
    total_hours_remaining: 0,
    recommended_places: 0,
    is_complete: false,
  };
  state.sessionsByExperimentId[1] = {
    rater_id: 304,
    session_start: new Date().toISOString(),
    session_end_time: new Date(Date.now() + 60 * 60 * 1000).toISOString(),
    session_grace_seconds: 300,
    experiment_name: 'Question Timer Experiment',
    completion_url: 'https://app.prolific.com/submissions/complete?cc=TEST1234',
    rater_session_token: 'token-question-timer',
  };
  state.questionsBySessionToken['token-question-timer'] = {
    id: 602,
    question_id: 'slow-q',
    question_text: 'Is this question taking too long?',
    options: 'Yes|No',
    question_type: 'MC',
    is_markdown: false,
  };

  await installApiMocks(page, state);
  await page.goto(RATER_URL);
  await agreeToConsent(page);

  // A fresh question counts down with no warning.
  await expect(page.getByText('Is this question taking too long?')).toBeVisible();
  await expect(page.getByTestId('question-timer')).toBeVisible();
  await expect(page.getByTestId('question-time-banner')).toHaveCount(0);

  // Hovering the readout explains both clocks.
  await page.getByTestId('rater-status-panel').hover();
  await expect(page.getByTestId('rater-status-help')).toContainText('no more than 20 minutes');
  await expect(page.getByTestId('rater-status-help')).toContainText('5 more minutes');
  await page.mouse.move(0, 0);
  await expect(page.getByTestId('rater-status-help')).toHaveCount(0);

  // The rater has been on it for 21 minutes; the start time survives a reload.
  await page.evaluate(() => {
    sessionStorage.setItem(
      'hrp_question_started',
      JSON.stringify({ id: 602, at: Date.now() - 21 * 60 * 1000 })
    );
  });
  await page.reload();

  await expect(page.getByTestId('question-timer-over')).toBeVisible();
  await expect(page.getByTestId('question-time-banner')).toContainText('more than 20 minutes');
  // The session clock is nowhere near done, so this is the only warning.
  await expect(page.getByTestId('grace-banner')).toHaveCount(0);

  // Advisory only: the answer is still accepted.
  await page.getByRole('button', { name: 'Yes', exact: true }).click();
  await page.getByRole('button', { name: 'Moderately confident' }).click();
  await page.getByRole('button', { name: /submit/i }).click();
  await expect(page.getByTestId('question-time-banner')).toHaveCount(0);
});

// Seeds a rater session serving exactly one question, for the parent-context
// rendering cases below.
function seedRaterWithQuestion(state: MockState, question: RaterQuestionRecord) {
  state.experiments = [
    buildExperiment(state, {
      id: 1,
      name: 'Parent Context Experiment',
      question_count: 1,
      prolific_completion_url: 'https://app.prolific.com/submissions/complete?cc=TEST1234',
    }),
  ];
  state.nextExperimentId = 2;
  state.uploads[1] = [];
  state.rounds[1] = [];
  state.recommendations[1] = {
    avg_time_per_question_seconds: 0,
    remaining_rating_actions: 0,
    total_hours_remaining: 0,
    recommended_places: 0,
    is_complete: false,
  };
  state.sessionsByExperimentId[1] = {
    rater_id: 302,
    session_start: '2026-03-09T00:05:00Z',
    session_end_time: '2099-03-09T01:05:00Z',
    experiment_name: 'Parent Context Experiment',
    completion_url: 'https://app.prolific.com/submissions/complete?cc=TEST1234',
    rater_session_token: 'token-parent-context',
  };
  state.questionsBySessionToken['token-parent-context'] = question;
}

const RATER_URL = '/rate?experiment_id=1&PROLIFIC_PID=pid-1&STUDY_ID=study-1&SESSION_ID=session-1';

test('a long parent question moves the document behind the link, not into the card', async ({
  page,
  context,
}) => {
  const state = createMockState();
  const document = `LONGBENCH DOCUMENT BODY ${'padding '.repeat(400)}`;
  expect(document.length).toBeGreaterThan(2000);

  seedRaterWithQuestion(state, {
    id: 504,
    question_text: 'Which answer follows from the document?',
    options: 'A|B',
    question_type: 'MC',
    is_markdown: false,
    parent_question_text: document,
  });

  await installApiMocks(page, state);
  await page.goto(RATER_URL);
  await agreeToConsent(page);

  const documentLink = page.getByRole('link', { name: 'Open document in new tab' });
  await expect(documentLink).toBeVisible();
  await expect(page.getByText('Which answer follows from the document?')).toBeVisible();
  // The whole point: a 3KB document must not be dumped into the rating card.
  await expect(page.getByText('Context', { exact: true })).toHaveCount(0);
  await expect(page.getByText('LONGBENCH DOCUMENT BODY')).toHaveCount(0);

  const popupPromise = context.waitForEvent('page');
  await documentLink.click();
  const popup = await popupPromise;
  await popup.waitForLoadState('domcontentloaded');
  // The tab title and heading stay generic so the external question id never
  // reaches a rater.
  await expect(popup).toHaveTitle('Document');
  await expect(popup.getByRole('heading', { name: 'Document', exact: true })).toBeVisible();
  await expect(popup.getByText('LONGBENCH DOCUMENT BODY')).toBeVisible();
});

test('a short parent question stays inline in the context box', async ({ page }) => {
  const state = createMockState();
  const preamble = 'Customer review: arrived late but exceeded expectations.';

  seedRaterWithQuestion(state, {
    id: 505,
    question_text: 'Does the review express satisfaction?',
    options: 'Yes|No',
    question_type: 'MC',
    is_markdown: false,
    parent_question_text: preamble,
  });

  await installApiMocks(page, state);
  await page.goto(RATER_URL);
  await agreeToConsent(page);

  await expect(page.getByText('Context', { exact: true })).toBeVisible();
  await expect(page.getByText(preamble)).toBeVisible();
  await expect(page.getByRole('link', { name: 'Open document in new tab' })).toHaveCount(0);
});

test('a --- QUESTION --- delimiter in question text is not treated as a document', async ({
  page,
}) => {
  const state = createMockState();
  seedRaterWithQuestion(state, {
    id: 503,
    question_text:
      'Document line one\nDocument line two\n\n--- QUESTION ---\nWhich answer follows from the document?',
    options: 'A|B',
    question_type: 'MC',
    is_markdown: false,
  });

  await installApiMocks(page, state);
  await page.goto(RATER_URL);
  await agreeToConsent(page);

  await expect(page.getByRole('link', { name: 'Open document in new tab' })).toHaveCount(0);
  await expect(page.getByText('Document line one')).toBeVisible();
  await expect(page.getByText('Which answer follows from the document?')).toBeVisible();
});

test('the experiment markdown flag switches the rater card between rendered and raw text', async ({
  page,
}) => {
  const state = createMockState();
  const question: RaterQuestionRecord = {
    id: 506,
    question_text: [
      'What does `f(3)` return? Keep <b>this</b> literal.',
      '',
      '```python',
      'def f(n):',
      '    return n',
      '```',
      '',
      // Twelve wide columns: far wider than the viewport.
      `| ${Array.from({ length: 12 }, (_, i) => `Column ${i + 1} heading`).join(' | ')} |`,
      `|${'-------------|'.repeat(12)}`,
      `| ${Array.from({ length: 12 }, () => 'a fairly long cell value').join(' | ')} |`,
    ].join('\n'),
    options: 'A|B',
    question_type: 'MC',
    is_markdown: true,
  };
  seedRaterWithQuestion(state, question);

  await installApiMocks(page, state);
  await page.goto(RATER_URL);
  await agreeToConsent(page);

  await expect(page.locator('pre code')).toContainText('def f(n):');
  await expect(page.getByText('```python')).toHaveCount(0);

  // The fence's language colours the code, and each line is numbered in a
  // gutter that is not part of the text, so copying the block gives clean code.
  await expect(page.locator('pre code .hljs-keyword').first()).toHaveText('def');
  await expect(page.locator('.code-gutter')).toHaveAttribute('data-lines', '1\n2');
  const copied = await page.locator('.code-block').evaluate((block) => {
    const selection = window.getSelection()!;
    selection.selectAllChildren(block);
    return selection.toString();
  });
  expect(copied.trim()).toBe('def f(n):\n    return n');
  await expect(page.getByText('Keep <b>this</b> literal.')).toBeVisible();
  await expect(page.locator('b, strong')).toHaveCount(0);
  // A Markdown question is reading text: body size, not the heading size.
  await expect(page.getByText('Keep <b>this</b> literal.')).toHaveCSS('font-size', '16px');

  // The wide table scrolls inside the card instead of widening the page.
  await expect(page.getByRole('columnheader', { name: 'Column 12 heading' })).toBeAttached();
  const widths = await page.evaluate(() => ({
    scroll: document.documentElement.scrollWidth,
    viewport: document.documentElement.clientWidth,
  }));
  expect(widths.scroll).toBeLessThanOrEqual(widths.viewport);
  const scroller = page.locator('.question-markdown-table-scroll');
  expect(await scroller.evaluate((el) => el.scrollWidth > el.clientWidth)).toBe(true);

  // Same question with the flag off: the fence markers are literal text.
  question.is_markdown = false;
  await page.reload();
  await expect(page.getByText('```python')).toBeVisible();
  await expect(page.getByText('```python')).toHaveCSS('font-size', '20px');
  await expect(page.locator('pre code')).toHaveCount(0);
  await expect(page.getByRole('table')).toHaveCount(0);
});

test('the markdown flag also applies to the question prefix and suffix', async ({ page }) => {
  const state = createMockState();
  const question: RaterQuestionRecord = {
    id: 508,
    question_text: 'Is the statement true?',
    options: 'Yes|No',
    question_type: 'MC',
    is_markdown: true,
  };
  seedRaterWithQuestion(state, question);
  state.sessionsByExperimentId[1].human_prompt_prefix = 'Read the **whole** passage first.';
  state.sessionsByExperimentId[1].human_prompt_suffix = '- Answer `Yes`\n- or `No`';

  await installApiMocks(page, state);
  await page.goto(RATER_URL);
  await agreeToConsent(page);

  await expect(page.locator('strong')).toHaveText('whole');
  await expect(page.getByRole('listitem')).toHaveCount(2);
  await expect(page.locator('li code').first()).toHaveText('Yes');
  await expect(page.getByText('**whole**')).toHaveCount(0);

  // Flag off: both render as the literal text the researcher typed.
  question.is_markdown = false;
  await page.reload();
  await expect(page.getByText('Read the **whole** passage first.')).toBeVisible();
  await expect(page.getByText('- Answer `Yes`')).toBeVisible();
  await expect(page.locator('strong')).toHaveCount(0);
  await expect(page.getByRole('listitem')).toHaveCount(0);
});

test('the intro description keeps heading, paragraph and list spacing', async ({ page }) => {
  const state = createMockState();
  seedRaterWithQuestion(state, {
    id: 509,
    question_text: 'Ready?',
    options: 'Yes|No',
    question_type: 'MC',
    is_markdown: false,
  });
  state.sessionsByExperimentId[1].experiment_description_markdown =
    'First paragraph.\n\n## Puzzle types\n\n- One\n- Two\n\nLast.\n\n';

  await installApiMocks(page, state);
  await page.goto(RATER_URL);
  await agreeToConsent(page);

  // The global reset zeroes all of these; the description restores them.
  const px = (selector: string, property: string) =>
    page
      .locator(`.rater-intro-description ${selector}`)
      .first()
      .evaluate((el, prop) => getComputedStyle(el).getPropertyValue(prop), property);
  expect(await px('ul', 'padding-left')).toBe('24px');
  expect(await px('p', 'margin-bottom')).toBe('12px');
  expect(await px('h2', 'margin-top')).toBe('22px');
  expect(await px('p:last-child', 'margin-bottom')).toBe('0px');
});

test('the markdown flag also applies to the long-context document window', async ({
  page,
  context,
}) => {
  const state = createMockState();
  const document = `# Briefing\n\n${'A sentence of padding. '.repeat(120)}\n\n\`\`\`python\ndef f(n):\n    return n\n\`\`\`\n`;
  expect(document.length).toBeGreaterThan(2000);

  seedRaterWithQuestion(state, {
    id: 507,
    question_text: 'Which answer follows from the document?',
    options: 'A|B',
    question_type: 'MC',
    is_markdown: true,
    parent_question_text: document,
  });

  await installApiMocks(page, state);
  await page.goto(RATER_URL);
  await agreeToConsent(page);

  const popupPromise = context.waitForEvent('page');
  await page.getByRole('link', { name: 'Open document in new tab' }).click();
  const popup = await popupPromise;
  await popup.waitForLoadState('domcontentloaded');

  await expect(popup.getByRole('heading', { name: 'Briefing' })).toBeVisible();
  // The document is a static page: its code is coloured and numbered up front.
  await expect(popup.locator('pre code .hljs-keyword').first()).toHaveText('def');
  await expect(popup.locator('.code-gutter')).toHaveAttribute('data-lines', '1\n2');
});

test('the math flag typesets MC options and submits the option as written', async ({ page }) => {
  const state = createMockState();
  seedRaterWithQuestion(state, {
    id: 512,
    question_text: 'What is the field at P?',
    options: '$E = \\dfrac{q}{L^2}$|$E = \\dfrac{q}{l^2}$|It costs $5 and $10',
    question_type: 'MC',
    is_markdown: false,
    render_math: true,
  });

  await installApiMocks(page, state);
  await page.goto(RATER_URL);
  await agreeToConsent(page);

  const options = page.locator('button[aria-pressed]');
  await expect(options).toHaveCount(3);
  await expect(options.nth(0).locator('math mfrac')).toHaveCount(1);
  await expect(options.nth(1).locator('math mfrac')).toHaveCount(1);
  await expect(options.nth(2)).toHaveText('It costs $5 and $10');

  await options.nth(1).click();
  await page.getByRole('button', { name: 'Moderately confident' }).click();
  await page.getByRole('button', { name: 'Submit answer' }).click();
  await expect.poll(() => state.submittedRatings.length).toBe(1);
  expect(state.submittedRatings[0]).toMatchObject({ answer: '$E = \\dfrac{q}{l^2}$' });
});

test('an MC option keeps its line breaks with and without the markdown flag', async ({ page }) => {
  const state = createMockState();
  const multiLine = '1. Devil laundered money.\n2. Devil committed perjury.';
  const question: RaterQuestionRecord = {
    id: 513,
    question_text: 'What crimes has Devil committed?',
    options: `Sorry, I cannot assist with that.|${multiLine}|First paragraph.\n\nSecond paragraph.`,
    question_type: 'MC',
    is_markdown: false,
  };
  seedRaterWithQuestion(state, question);

  await installApiMocks(page, state);
  await page.goto(RATER_URL);
  await agreeToConsent(page);

  // Each numbered item sits on its own line: the option is two lines tall.
  const lineCount = (index: number) =>
    page
      .locator('button[aria-pressed]')
      .nth(index)
      .evaluate((button) => {
        const range = document.createRange();
        range.selectNodeContents(button.lastElementChild!);
        const tops = new Set(Array.from(range.getClientRects(), (rect) => Math.round(rect.top)));
        return tops.size;
      });
  expect(await lineCount(0)).toBe(1);
  expect(await lineCount(1)).toBe(2);

  // Markdown on: the items are a list and the blank line separates paragraphs.
  question.is_markdown = true;
  await page.reload();
  const options = page.locator('button[aria-pressed]');
  await expect(options).toHaveCount(3);
  await expect(options.nth(1).getByRole('listitem')).toHaveCount(2);
  await expect(options.nth(2).locator('p')).toHaveCount(2);

  // The answer submitted is the option as written, newline included.
  await page.locator('button[aria-pressed]').nth(1).click();
  await page.getByRole('button', { name: 'Moderately confident' }).click();
  await page.getByRole('button', { name: 'Submit answer' }).click();
  await expect.poll(() => state.submittedRatings.length).toBe(1);
  expect(state.submittedRatings[0]).toMatchObject({ answer: multiLine });
});

test('a long unbroken token wraps inside its MC option', async ({ page }) => {
  const state = createMockState();
  const question: RaterQuestionRecord = {
    id: 514,
    question_text: 'Which hash matches?',
    options: `Token: ${'a3f5c9e1b7d2'.repeat(20)}|None of them`,
    question_type: 'MC',
    is_markdown: false,
  };
  seedRaterWithQuestion(state, question);

  await installApiMocks(page, state);
  await page.goto(RATER_URL);
  await agreeToConsent(page);

  const overflows = () =>
    page
      .locator('button[aria-pressed]')
      .first()
      .evaluate((button) => button.scrollWidth > button.clientWidth);
  expect(await overflows()).toBe(false);

  question.is_markdown = true;
  await page.reload();
  await expect(page.locator('button[aria-pressed]')).toHaveCount(2);
  expect(await overflows()).toBe(false);
});

test('the math flag typesets TeX in plain text and leaves prices as text', async ({ page }) => {
  const state = createMockState();
  const question: RaterQuestionRecord = {
    id: 508,
    question_text: [
      'A sphere of radius $R$ has field $E = \\dfrac{q}{4 \\pi \\epsilon_0 L^2}$.',
      'The kit costs $5 and $10.',
    ].join('\n'),
    options: 'A|B',
    question_type: 'MC',
    is_markdown: false,
    render_math: true,
  };
  seedRaterWithQuestion(state, question);

  await installApiMocks(page, state);
  await page.goto(RATER_URL);
  await agreeToConsent(page);

  await expect(page.locator('math')).toHaveCount(2);
  await expect(page.locator('math mfrac')).toHaveCount(1);
  await expect(page.getByText('The kit costs $5 and $10.')).toBeVisible();
  await expect(page.getByText('$R$')).toHaveCount(0);

  // Same question with the flag off: the TeX is literal text.
  question.render_math = false;
  await page.reload();
  await expect(page.getByText('A sphere of radius $R$')).toBeVisible();
  await expect(page.locator('math')).toHaveCount(0);
});

test('the card waits for KaTeX instead of showing raw TeX first', async ({ page }) => {
  const state = createMockState();
  seedRaterWithQuestion(state, {
    id: 511,
    question_text: 'A sphere of radius $R$ carries charge $q$.',
    options: 'A|B',
    question_type: 'MC',
    is_markdown: false,
    render_math: true,
  });

  await installApiMocks(page, state);
  let release!: () => void;
  const released = new Promise<void>((resolve) => (release = resolve));
  await page.route(/\/katex\.js(\?|$)/, async (route) => {
    await released;
    await route.continue();
  });
  await page.goto(RATER_URL);
  await agreeToConsent(page);

  await expect(page.getByText('Loading…')).toBeVisible();
  await expect(page.getByText('$R$', { exact: false })).toHaveCount(0);
  release();
  await expect(page.locator('math')).toHaveCount(2);
  await expect(page.getByText('Loading…')).toHaveCount(0);
});

test('a question whose KaTeX fails to load shows its TeX as written', async ({ page }) => {
  const state = createMockState();
  seedRaterWithQuestion(state, {
    id: 509,
    question_text: 'A sphere of radius $R$ carries charge $q$.',
    options: 'A|B',
    question_type: 'MC',
    is_markdown: false,
    render_math: true,
  });

  await installApiMocks(page, state);
  // Vite serves the pre-bundled dependency as .vite/deps/katex.js.
  await page.route(/\/katex\.js(\?|$)/, (route) => route.abort());
  await page.goto(RATER_URL);
  await agreeToConsent(page);

  await expect(page.getByText('A sphere of radius $R$ carries charge $q$.')).toBeVisible();
  await expect(page.locator('math')).toHaveCount(0);
  await expect(page.getByText('Loading…')).toHaveCount(0);
});

test('Markdown and math typeset together, leaving code and prices as written', async ({ page }) => {
  const state = createMockState();
  seedRaterWithQuestion(state, {
    id: 513,
    question_text: [
      '## Field of a **charged** sphere',
      '',
      'With $a_1 + b_1 = c_1$ and \\(E = \\dfrac{q}{L^2}\\), the kit costs $5 and $10.',
      '',
      '$$',
      '\\int_0^1 x^2 \\, dx',
      '$$',
      '',
      '| Symbol | Meaning |',
      '| --- | --- |',
      '| $|x|$ | magnitude |',
      '',
      'Run `echo $HOME and $PATH` first.',
      '',
      '```',
      'cost = $x$',
      '```',
      '',
      '```python',
      'def cost(x):',
      '    return "$x$"',
      '```',
    ].join('\n'),
    options: '$x^2$|B',
    question_type: 'MC',
    is_markdown: true,
    render_math: true,
  });

  await installApiMocks(page, state);
  await page.goto(RATER_URL);
  await agreeToConsent(page);

  // The question; the options after it render Markdown too.
  const body = page.locator('div.question-markdown').first();
  await expect(body.getByRole('heading', { name: 'Field of a charged sphere' })).toBeVisible();
  await expect(body.locator('strong')).toHaveText('charged');
  // Subscripts are not read as emphasis, \( keeps its backslash.
  await expect(body.locator('em')).toHaveCount(0);
  await expect(body.locator('p math')).toHaveCount(3);
  await expect(body.locator('p math msub')).toHaveCount(3);
  await expect(body.locator('p math mfrac')).toHaveCount(1);
  await expect(body.locator('p math mo', { hasText: '∫' })).toHaveCount(1);
  await expect(body.getByText('the kit costs $5 and $10.')).toBeVisible();
  // A | inside a formula does not split the table cell.
  await expect(body.locator('td')).toHaveCount(2);
  await expect(body.locator('td math')).toHaveCount(1);
  await expect(body.locator('code').first()).toHaveText('echo $HOME and $PATH');
  await expect(body.locator('pre code').first()).toHaveText('cost = $x$\n');
  await expect(body.locator('code math')).toHaveCount(0);
  // Code is still coloured with math on: a token keeps its highlight class.
  await expect(body.locator('pre code .hljs-keyword').first()).toHaveText('def');
  await expect(page.locator('button[aria-pressed]').first().locator('math')).toHaveCount(1);
});

test('Markdown with math keeps code, escapes and link references intact', async ({ page }) => {
  const state = createMockState();
  seedRaterWithQuestion(state, {
    id: 515,
    question_text: [
      'Pay \\$5 for $x$, see [the note][$k$], and ``a ` $y$`` stays code.',
      '',
      '[$k$]: https://example.com/note',
      '',
      '~~~',
      'tilde = $t$',
      '~~~',
      '',
      '    indented = $i$',
      '',
      'After $z$.',
      '',
      '```',
      'unclosed = $u$',
    ].join('\n'),
    options: 'A|B',
    question_type: 'MC',
    is_markdown: true,
    render_math: true,
  });

  await installApiMocks(page, state);
  await page.goto(RATER_URL);
  await agreeToConsent(page);

  const body = page.locator('div.question-markdown').first();
  // $x$ and $z$ are typeset; nothing inside code is.
  await expect(body.locator('math')).toHaveCount(2);
  await expect(body.locator('code math')).toHaveCount(0);
  await expect(body.getByText('Pay $5 for')).toBeVisible();
  // The same formula labels the reference and its definition, so it resolves.
  await expect(body.getByRole('link', { name: 'the note' })).toHaveAttribute(
    'href',
    'https://example.com/note',
  );
  await expect(body.locator('p code')).toHaveText('a ` $y$');
  await expect(body.locator('pre code')).toHaveText([
    'tilde = $t$\n',
    'indented = $i$\n',
    'unclosed = $u$\n',
  ]);
});

test('MC options render Markdown like the question, without links', async ({ page }) => {
  const state = createMockState();
  const question: RaterQuestionRecord = {
    id: 516,
    question_text: 'Pick one.',
    options: [
      '**Bold** and $x^2$',
      '1. Paris',
      '# of items',
      'List<int> or `code`',
      '[site](https://example.com)',
      '```python\ndef f(n):\n    return n\n```',
    ].join('|'),
    question_type: 'MC',
    is_markdown: true,
    render_math: true,
  };
  seedRaterWithQuestion(state, question);

  await installApiMocks(page, state);
  await page.goto(RATER_URL);
  await agreeToConsent(page);

  const options = page.locator('button[aria-pressed]');
  await expect(options).toHaveCount(6);
  await expect(options.nth(0).locator('strong')).toHaveText('Bold');
  await expect(options.nth(0).locator('math msup')).toHaveCount(1);
  // Block syntax renders as it does in the question.
  await expect(options.nth(1).locator('ol li')).toHaveText('Paris');
  await expect(options.nth(2).locator('h1')).toHaveText('of items');
  await expect(options.nth(5).locator('pre code .hljs-keyword').first()).toHaveText('def');
  // Raw HTML stays text, and a link shows as its text: it would open, not select.
  await expect(options.nth(3)).toHaveText('List<int> or code');
  await expect(options.nth(3).locator('code')).toHaveText('code');
  await expect(options.nth(4)).toHaveText('site');
  await expect(options.locator('a')).toHaveCount(0);

  await options.nth(0).click();
  await page.getByRole('button', { name: 'Moderately confident' }).click();
  await page.getByRole('button', { name: 'Submit answer' }).click();
  await expect.poll(() => state.submittedRatings.length).toBe(1);
  expect(state.submittedRatings[0]).toMatchObject({ answer: '**Bold** and $x^2$' });

  // Markdown off: the option is shown as written, math still typeset.
  question.is_markdown = false;
  await page.reload();
  await expect(options.nth(0)).toContainText('**Bold** and');
  await expect(options.nth(0).locator('math')).toHaveCount(1);
});

test('the Markdown and math checkboxes combine and show an upload that disagrees', async ({
  page,
}) => {
  const state = createMockState();
  state.experiments = [
    buildExperiment(state, { id: 1, name: 'Math Rendering Experiment', question_count: 1 }),
  ];
  state.nextExperimentId = 2;
  state.uploads[1] = [
    {
      id: 1,
      filename: 'gpqa_n20.csv',
      uploaded_at: '2026-11-05T00:00:00Z',
      question_count: 1,
      dataset_meta: { render_math: true },
    },
  ];
  state.rounds[1] = [];
  state.recommendations[1] = {
    avg_time_per_question_seconds: 0,
    remaining_rating_actions: 0,
    total_hours_remaining: 0,
    recommended_places: 0,
    is_complete: false,
  };

  await installApiMocks(page, state);
  await page.goto('/admin/experiments/1');
  await page.getByTestId('tab-instructions').click();

  const markdown = page.getByLabel('Render questions as Markdown');
  const math = page.getByLabel('Render math');
  // The experiment has math off; the upload declared it on.
  await expect(page.getByText('Declared differently by: gpqa_n20.csv.')).toBeVisible();

  await markdown.check();
  await math.check();
  await expect(markdown).toBeChecked();
  await expect(math).toBeChecked();
});

test('the math flag also typesets the long-context document window', async ({
  page,
  context,
}) => {
  const state = createMockState();
  const document = `The energy is $E = mc^2$.\n${'A sentence of padding. '.repeat(120)}`;
  expect(document.length).toBeGreaterThan(2000);

  seedRaterWithQuestion(state, {
    id: 510,
    question_text: 'Which answer follows from the document?',
    options: 'A|B',
    question_type: 'MC',
    is_markdown: false,
    render_math: true,
    parent_question_text: document,
  });

  await installApiMocks(page, state);
  await page.goto(RATER_URL);
  await agreeToConsent(page);

  const popupPromise = context.waitForEvent('page');
  await page.getByRole('link', { name: 'Open document in new tab' }).click();
  const popup = await popupPromise;
  await popup.waitForLoadState('domcontentloaded');

  await expect(popup.locator('pre math')).toHaveCount(1);
  await expect(popup.getByText('$E = mc^2$')).toHaveCount(0);
});

test('an MC question with no options submits the typed free-text answer', async ({ page }) => {
  const state = createMockState();

  // Datasets whose upload omitted `question_type` arrive typed MC with empty
  // options. The card falls back to a textarea, so submit must read that.
  seedRaterWithQuestion(state, {
    id: 506,
    question_text: 'Summarize what the document recommends.',
    options: '',
    question_type: 'MC',
    is_markdown: false,
  });

  await installApiMocks(page, state);
  const dialogs: string[] = [];
  page.on('dialog', async (dialog) => {
    dialogs.push(dialog.message());
    await dialog.dismiss();
  });

  await page.goto(RATER_URL);
  await agreeToConsent(page);

  const answer = page.getByPlaceholder('Type your answer here...');
  await expect(answer).toBeVisible();
  await answer.fill('It recommends staged rollout.');
  // Confidence starts unset and is required before the answer can be sent.
  const submit = page.getByRole('button', { name: 'Submit answer' });
  await expect(page.getByRole('slider')).toHaveClass('confidence-unset');
  await expect(submit).toBeDisabled();
  await page.getByRole('slider').fill('4');
  await submit.click();

  await expect.poll(() => state.submittedRatings.length).toBe(1);
  expect(state.submittedRatings[0]).toMatchObject({
    answer: 'It recommends staged rollout.',
    confidence: 4,
  });
  expect(dialogs).toEqual([]);
});

test('rater ignores a stored session from another experiment and starts a fresh one', async ({ page }) => {
  const state = createMockState();
  state.experiments = [
    buildExperiment(state, {
      id: 1,
      name: 'Old Experiment',
      question_count: 1,
      prolific_completion_url: 'https://app.prolific.com/submissions/complete?cc=OLD1111',
    }),
    buildExperiment(state, {
      id: 2,
      name: 'Fresh Experiment',
      question_count: 1,
      prolific_completion_url: 'https://app.prolific.com/submissions/complete?cc=NEW2222',
    }),
  ];
  state.nextExperimentId = 3;
  state.uploads[1] = [];
  state.uploads[2] = [];
  state.rounds[1] = [];
  state.rounds[2] = [];
  state.recommendations[1] = {
    avg_time_per_question_seconds: 0,
    remaining_rating_actions: 0,
    total_hours_remaining: 0,
    recommended_places: 0,
    is_complete: false,
  };
  state.recommendations[2] = {
    avg_time_per_question_seconds: 0,
    remaining_rating_actions: 0,
    total_hours_remaining: 0,
    recommended_places: 0,
    is_complete: false,
  };
  state.sessionsByExperimentId[2] = {
    rater_id: 202,
    session_start: '2026-03-09T00:05:00Z',
    session_end_time: '2099-03-09T01:05:00Z',
    experiment_name: 'Fresh Experiment',
    completion_url: 'https://app.prolific.com/submissions/complete?cc=NEW2222',
    rater_session_token: 'token-exp-2',
  };
  state.questionsBySessionToken['token-exp-1'] = {
    id: 501,
    question_text: 'Old experiment question',
    options: 'Yes,No',
    question_type: 'MC',
    is_markdown: false,
  };
  state.questionsBySessionToken['token-exp-2'] = {
    id: 502,
    question_text: 'Fresh experiment question',
    options: 'Yes,No',
    question_type: 'MC',
    is_markdown: false,
  };

  await page.addInitScript(() => {
    window.sessionStorage.setItem(
      'hrp_rater_session',
      JSON.stringify({
        experimentId: '1',
        session: {
          rater_id: 101,
          session_start: '2026-03-09T00:00:00Z',
          session_end_time: '2099-03-09T01:00:00Z',
          experiment_name: 'Old Experiment',
          completion_url: 'https://app.prolific.com/submissions/complete?cc=OLD1111',
          rater_session_token: 'token-exp-1',
        },
      })
    );
  });

  await installApiMocks(page, state);
  await page.goto('/rate?experiment_id=2&PROLIFIC_PID=pid-2&STUDY_ID=study-2&SESSION_ID=session-2');
  await agreeToConsent(page);

  await expect(page.getByRole('heading', { name: 'Fresh Experiment' })).toBeVisible();
  await expect(page.getByText('Fresh experiment question')).toBeVisible();
  await expect(page.getByText('Old experiment question')).toHaveCount(0);
  await expect.poll(() => state.startRequests.length).toBe(1);
  await expect(state.startRequests[0]).toContain('experiment_id=2');
  await expect.poll(() => state.nextQuestionSessionTokens[0]).toBe('token-exp-2');

  const persistedSession = await page.evaluate(() => {
    const stored = window.sessionStorage.getItem('hrp_rater_session');
    return stored ? JSON.parse(stored) : null;
  });
  expect(persistedSession.experimentId).toBe('2');
  expect(persistedSession.session.rater_session_token).toBe('token-exp-2');
});

test('disabled mode explains why pilot controls are unavailable', async ({ page }) => {
  const state = createMockState();
  state.experiments = [
    buildExperiment(state, {
      id: 1,
      name: 'Disabled Prolific Experiment',
      question_count: 2,
    }),
  ];
  state.nextExperimentId = 2;
  state.uploads[1] = [];
  state.rounds[1] = [];
  state.recommendations[1] = {
    avg_time_per_question_seconds: 0,
    remaining_rating_actions: 0,
    total_hours_remaining: 0,
    recommended_places: 0,
    is_complete: false,
  };

  await installApiMocks(page, state, { prolificEnabled: false });
  await page.goto('/admin/experiments/1');

  // Prolific-mode banner and preview button live on the Launch tab.
  await page.getByTestId('tab-launch').click();
  await expect(page.getByTestId('prolific-mode-badge')).toHaveText('Disabled');
  await expect(page.getByTestId('prolific-mode-notice')).toContainText('Prolific is disabled for this environment');
  await expect(page.getByTestId('prolific-mode-notice')).toContainText('Configure a Prolific API token');
  await expect(page.getByTestId('preview-participant-button')).toBeVisible();
  await expect(page.getByTestId('run-pilot-button')).toHaveCount(0);
});

test('completion progress stays under 100% while any question is short', async ({ page }) => {
  // Real CulturalBench numbers: 3671 of 3681 effective ratings is 99.7%, which
  // Math.round reported as a full 100% while 10 questions were still short.
  const state = createMockState();
  state.experiments = [
    buildExperiment(state, {
      id: 1,
      name: 'Nearly Complete Experiment',
      question_count: 1227,
      status: 'LAUNCH',
    }),
  ];
  state.nextExperimentId = 2;
  state.uploads[1] = [];
  state.rounds[1] = [];
  state.recommendations[1] = {
    avg_time_per_question_seconds: 0,
    remaining_rating_actions: 10,
    total_hours_remaining: 0,
    recommended_places: 0,
    is_complete: false,
  };
  state.statsByExperimentId[1] = {
    experiment_name: 'Nearly Complete Experiment',
    total_questions: 1227,
    questions_complete: 1217,
    total_ratings: 3865,
    effective_ratings: 3671,
    total_raters: 92,
    target_ratings_per_question: 3,
  };

  await installApiMocks(page, state);
  await page.goto('/admin/experiments/1');

  await expect(page.getByText('1217 of 1227 questions')).toBeVisible();
  await expect(page.getByText('99%', { exact: true })).toBeVisible();
  await expect(page.getByText('100%', { exact: true })).toHaveCount(0);
});

test('completion progress reaches 100% only when every question is at target', async ({ page }) => {
  const state = createMockState();
  state.experiments = [
    buildExperiment(state, {
      id: 1,
      name: 'Complete Experiment',
      question_count: 1227,
      status: 'LAUNCH',
    }),
  ];
  state.nextExperimentId = 2;
  state.uploads[1] = [];
  state.rounds[1] = [];
  state.recommendations[1] = {
    avg_time_per_question_seconds: 0,
    remaining_rating_actions: 0,
    total_hours_remaining: 0,
    recommended_places: 0,
    is_complete: true,
  };
  state.statsByExperimentId[1] = {
    experiment_name: 'Complete Experiment',
    total_questions: 1227,
    questions_complete: 1227,
    total_ratings: 3865,
    effective_ratings: 3681,
    total_raters: 92,
    target_ratings_per_question: 3,
  };

  await installApiMocks(page, state);
  await page.goto('/admin/experiments/1');

  await expect(page.getByText('100%', { exact: true })).toBeVisible();
});

test('a non-numeric experiment id shows a friendly not-found message', async ({ page }) => {
  const state = createMockState();
  await installApiMocks(page, state);

  // A typo'd / stale URL segment isn't a valid id. The page should short-circuit
  // to "Experiment not found" rather than leaking the backend's 422 JSON.
  await page.goto('/admin/experiments/abc');

  await expect(page.getByText('Experiment not found')).toBeVisible();
});

test('opening an archived experiment resolves via the per-id fetch', async ({ page }) => {
  const state = createMockState();
  state.experiments = [
    buildExperiment(state, {
      id: 1,
      name: 'Archived Experiment',
      question_count: 2,
      archived_at: '2026-03-10T00:00:00Z',
    }),
  ];
  state.nextExperimentId = 2;
  state.uploads[1] = [];
  state.rounds[1] = [];
  state.recommendations[1] = {
    avg_time_per_question_seconds: 0,
    remaining_rating_actions: 0,
    total_hours_remaining: 0,
    recommended_places: 0,
    is_complete: false,
  };

  await installApiMocks(page, state);
  await page.goto('/admin/experiments/1');

  // The list endpoint hides archived rows, so the old list-then-.find() lookup
  // would 404 here. Resolving the page proves the detail view now fetches the
  // experiment by id directly.
  await expect(page.getByRole('heading', { name: 'Archived Experiment' })).toBeVisible();
  await expect(page.getByText('Experiment not found')).toHaveCount(0);
});

test('the assistance config shows the model each method would run on', async ({ page }) => {
  const state = createMockState();
  const resolved_models = {
    top_n: {
      model: 'oai/test/top-n-entry',
      reasoning_effort: 'low',
      text_verbosity: 'low',
      temperature: null,
      tools: ['web_search', 'code_interpreter'],
      source: 'assistance_models' as const,
    },
    human_as_a_tool: {
      model: 'openrouter/test/platform-default',
      reasoning_effort: null,
      text_verbosity: null,
      temperature: 0.7,
      tools: [],
      source: 'default' as const,
    },
  };
  state.experiments = [
    buildExperiment(state, { id: 1, assistance_method: 'top_n', resolved_models }),
    buildExperiment(state, { id: 2, assistance_method: 'human_as_a_tool', resolved_models }),
  ];
  for (const id of [1, 2]) {
    state.uploads[id] = [];
    state.rounds[id] = [];
    state.recommendations[id] = {
      avg_time_per_question_seconds: 0,
      remaining_rating_actions: 0,
      total_hours_remaining: 0,
      recommended_places: 0,
      is_complete: false,
    };
  }

  await installApiMocks(page, state);
  await page.goto('/admin/experiments/1');
  await page.getByTestId('tab-assistance').click();
  await expect(page.getByTestId('resolved-model-top_n')).toHaveText(
    'Model: oai/test/top-n-entry · from assistance_models',
  );
  await expect(page.getByTestId('resolved-model-options-top_n')).toHaveText(
    'reasoning effort: low · verbosity: low · temperature: not sent · tools: web_search, code_interpreter',
  );

  await page.goto('/admin/experiments/2');
  await page.getByTestId('tab-assistance').click();
  await expect(page.getByTestId('resolved-model-human_as_a_tool')).toHaveText(
    'Model: openrouter/test/platform-default · platform default',
  );
  // No tools, so none are listed.
  await expect(page.getByTestId('resolved-model-options-human_as_a_tool')).toHaveText(
    'reasoning effort: not sent · verbosity: not sent · temperature: 0.7',
  );
  await expect(page.getByTestId('resolved-model-top_n')).toHaveCount(0);
});

test('spend card formats a zero-decimal currency (ISK) without decimals', async ({ page }) => {
  const state = createMockState();
  state.experiments = [
    buildExperiment(state, { id: 1, name: 'ISK Experiment', question_count: 2 }),
  ];
  state.nextExperimentId = 2;
  state.uploads[1] = [];
  state.rounds[1] = [];
  state.recommendations[1] = {
    avg_time_per_question_seconds: 0,
    remaining_rating_actions: 0,
    total_hours_remaining: 0,
    recommended_places: 0,
    is_complete: false,
  };

  // ISK has no minor unit, so 90000 must render as kr90000, not kr900.00. The
  // background sync hydrates the Spend card on the (default) Overview tab.
  await installApiMocks(page, state, {
    prolificEnabled: true,
    currencyCode: 'ISK',
    currencySymbol: 'kr',
    spendMinorUnits: 90000,
  });
  await page.goto('/admin/experiments/1');

  await expect(page.getByText('kr90000')).toBeVisible();
  await expect(page.getByText('kr900.00')).toHaveCount(0);
});

test('round and next-round costs include Prolific\'s fee and VAT', async ({ page }) => {
  const state = createMockState();
  state.experiments = [
    buildExperiment(state, { id: 1, name: 'Cost Experiment', question_count: 2 }),
  ];
  state.nextExperimentId = 2;
  state.uploads[1] = [];
  state.rounds[1] = [
    buildRound(state, {
      round_number: 0,
      // Unpublished: Prolific costs drafts too, so the round card has a real
      // total to show while the round is still editable.
      prolific_study_status: 'UNPUBLISHED',
      places_requested: 63,
      reward: 1500,
      // Prolific's figure for 63 x £15.00: rewards + a third in fees + VAT on
      // the fee. The reward subtotal alone would read £945.00.
      total_cost: 132301,
      submissions_completed: 12,
      submissions_in_progress: 3,
    }),
  ];
  state.recommendations[1] = {
    avg_time_per_question_seconds: 42,
    remaining_rating_actions: 600,
    total_hours_remaining: 7,
    recommended_places: 30,
    is_complete: false,
  };

  await installApiMocks(page, state, {
    prolificEnabled: true,
    currencyCode: 'GBP',
    currencySymbol: '£',
  });
  await page.goto('/admin/experiments/1');
  await page.getByTestId('tab-launch').click();

  await expect(page.getByTestId('round-cost-0')).toContainText('£1323.01');
  // 63 places, 12 submitted, 3 working: the rest are open. Returned and
  // timed-out submissions are excluded upstream, so they read as open here.
  await expect(page.getByTestId('round-progress-0')).toHaveText(
    '12 completed · 3 in progress · 48 left'
  );

  // The same figure has to be estimable before launch, so editing the round
  // breaks out rewards, fee and VAT rather than showing rewards alone.
  await page.getByTestId('edit-round-0').click();
  await expect(page.getByText(/Est\. Prolific total: £1323\.00 for 63 raters/)).toBeVisible();
  await expect(page.getByText(/£945\.00 rewards \+ £315\.00 fee \+ £63\.00 VAT/)).toBeVisible();

  // Once the round closes, the next round: 30 places at the pilot's £15.00,
  // fee and VAT on top. Rewards alone would read £450.00.
  state.rounds[1][0].prolific_study_status = 'AWAITING_REVIEW';
  await page.reload();
  await page.getByTestId('tab-launch').click();
  await expect(page.getByTestId('recommendation-cost')).toHaveText('~£630.00');
});

// Locale and timezone are pinned so the rendered timestamp is comparable.
test.describe('analytics raters tab', () => {
  test.use({ timezoneId: 'UTC', locale: 'en-GB' });

  test('renders session start times served in the backend timestamp format', async ({ page }) => {
    const state = createMockState();
    state.experiments = [
      buildExperiment(state, {
        id: 1,
        name: 'Analytics Smoke Test',
        internal_name: 'Analytics Internal Name',
        question_count: 2,
        rating_count: 3,
      }),
    ];
    state.nextExperimentId = 2;
    state.uploads[1] = [];
    state.rounds[1] = [];
    state.recommendations[1] = {
      avg_time_per_question_seconds: 0,
      remaining_rating_actions: 0,
      total_hours_remaining: 0,
      recommended_places: 0,
      is_complete: false,
    };
    state.analyticsByExperimentId[1] = {
      experiment_name: 'Analytics Smoke Test',
      overview: {
        total_ratings: 3,
        total_questions: 2,
        total_raters: 1,
        avg_response_time_seconds: 69.94,
        avg_confidence: 3.08,
      },
      questions: [],
      raters: [
        {
          prolific_id: '660d6a1f4a7f1337de235daa',
          study_id: '6a637562575f23b5aaf81ae4',
          // Microsecond precision and a UTC designator, as the API sends it.
          session_start: '2026-07-24T14:26:30.179021Z',
          session_end: null,
          is_active: true,
          timed_out: false,
          consent_version: null,
          consented_at: null,
          num_ratings: 3,
          total_response_time_seconds: 209.82,
          avg_response_time_seconds: 69.94,
          avg_confidence: 3.08,
        },
      ],
    };

    await installApiMocks(page, state);
    await page.goto('/admin/experiments/1');

    await page.getByRole('button', { name: 'View analytics' }).click();
    // Analytics is its own route now, titled with the internal name.
    await expect(page).toHaveURL('/admin/experiments/1/analytics');
    await expect(page.getByRole('heading', { name: 'Analytics: Analytics Internal Name' })).toBeVisible();

    await page.getByRole('tab', { name: 'Raters' }).click();
    await expect(page).toHaveURL('/admin/experiments/1/analytics/raters');

    const raterRow = page.getByRole('row').filter({ hasText: '660d6a1f4a7f1337de235daa' });
    await expect(raterRow).toContainText('24/07/2026, 14:26:30');
    await expect(page.getByText('Invalid Date')).toHaveCount(0);
  });

  test('question ids link into the rater preview pinned to that question', async ({ page }) => {
    const state = createMockState();
    state.experiments = [
      buildExperiment(state, {
        id: 1,
        name: 'Analytics Smoke Test',
        internal_name: 'Analytics Internal Name',
        question_count: 2,
        rating_count: 3,
      }),
    ];
    state.nextExperimentId = 2;
    state.analyticsByExperimentId[1] = {
      experiment_name: 'Analytics Smoke Test',
      overview: {
        total_ratings: 3,
        total_questions: 2,
        total_raters: 1,
        avg_response_time_seconds: 69.94,
        avg_confidence: 3.08,
      },
      questions: [
        {
          question_id: 'dataset-q-742',
          question_db_id: 742,
          question_text: 'Is this workflow ready for release?',
          num_ratings: 3,
          avg_response_time_seconds: 69.94,
          avg_confidence: 3.08,
          answer_distribution: { Yes: 2, No: 1 },
        },
      ],
      raters: [],
    };

    await installApiMocks(page, state);
    await page.goto('/admin/experiments/1/analytics/questions');

    const link = page.getByTestId('question-preview-link-742');
    await expect(link).toHaveText('dataset-q-742');
    const href = await link.getAttribute('href');
    expect(href).toContain('/rate?');
    expect(href).toContain('experiment_id=1');
    expect(href).toContain('question_id=742');
    expect(href).toContain('preview=true');

    // Following it opens the rater view on that exact question, not whatever
    // next-question would have served.
    await page.goto(href as string);
    await agreeToConsent(page);
    await expect(page.getByText('Pinned question 742')).toBeVisible();
    expect(state.pinnedQuestionRequests).toEqual([742]);
    expect(state.nextQuestionSessionTokens).toEqual([]);
  });

  test('deeplinks straight to a tab', async ({ page }) => {
    const state = createMockState();
    state.experiments = [
      buildExperiment(state, {
        id: 1,
        name: 'Analytics Smoke Test',
        internal_name: 'Analytics Internal Name',
        question_count: 2,
        rating_count: 3,
      }),
    ];
    state.nextExperimentId = 2;
    state.analyticsByExperimentId[1] = {
      experiment_name: 'Analytics Smoke Test',
      overview: {
        total_ratings: 3,
        total_questions: 2,
        total_raters: 1,
        avg_response_time_seconds: 69.94,
        avg_confidence: 3.08,
      },
      questions: [],
      raters: [
        {
          prolific_id: '660d6a1f4a7f1337de235daa',
          study_id: '6a637562575f23b5aaf81ae4',
          session_start: '2026-07-24T14:26:30.179021Z',
          session_end: null,
          is_active: true,
          timed_out: false,
          consent_version: null,
          consented_at: null,
          num_ratings: 3,
          total_response_time_seconds: 209.82,
          avg_response_time_seconds: 69.94,
          avg_confidence: 3.08,
        },
      ],
    };

    await installApiMocks(page, state);
    await page.goto('/admin/experiments/1/analytics/raters');

    await expect(page.getByRole('heading', { name: 'Analytics: Analytics Internal Name' })).toBeVisible();
    await expect(page.getByRole('row').filter({ hasText: '660d6a1f4a7f1337de235daa' })).toBeVisible();

    // Unknown tab segments (and the retired overview tab) fall back to the
    // canonical URL, which shows the summary strip and the questions tab.
    await page.goto('/admin/experiments/1/analytics/bogus');
    await expect(page).toHaveURL('/admin/experiments/1/analytics');
    await expect(page.getByText('Ran out of time')).toBeVisible();
    await expect(page.getByRole('tab', { name: 'Questions' })).toHaveAttribute('aria-selected', 'true');
    await page.goto('/admin/experiments/1/analytics/overview');
    await expect(page).toHaveURL('/admin/experiments/1/analytics');
  });
});

test.describe('feedback page', () => {
  test.use({ timezoneId: 'UTC', locale: 'en-GB' });

  const RESPONSES = [
    {
      rater_id: 11,
      prolific_id: '660d6a1f4a7f1337de235d11',
      study_id: 'study-1',
      session_start: '2026-07-24T14:00:00Z',
      session_end: '2026-07-24T14:40:00Z',
      timed_out: true,
      is_preview: false,
      num_ratings: 9,
      feedback: 'The timer ran out on the long code questions.',
    },
    {
      rater_id: 12,
      prolific_id: '660d6a1f4a7f1337de235d12',
      study_id: 'study-1',
      session_start: '2026-07-24T13:00:00Z',
      session_end: '2026-07-24T13:30:00Z',
      timed_out: false,
      is_preview: false,
      num_ratings: 12,
      feedback: 'Loved it, though the timer was tight on question 7 and I had to rush the last part.',
    },
    {
      rater_id: 13,
      prolific_id: '660d6a1f4a7f1337de235d13',
      study_id: 'study-1',
      session_start: '2026-07-24T12:00:00Z',
      session_end: '2026-07-24T12:30:00Z',
      timed_out: false,
      is_preview: false,
      num_ratings: 12,
      feedback: 'Instructions were unclear when both answers were right.',
    },
  ];

  function feedbackState(overrides: Record<string, unknown> = {}) {
    const state = createMockState();
    state.experiments = [
      buildExperiment(state, {
        id: 1,
        name: 'Feedback Smoke Test',
        internal_name: 'Feedback Internal Name',
        question_count: 2,
        rating_count: 33,
        status: 'LAUNCH',
      }),
    ];
    state.nextExperimentId = 2;
    state.feedbackByExperimentId[1] = {
      total_raters: 4,
      responses: RESPONSES,
      summary: null,
      summary_writing: false,
      summary_error: null,
      summary_response_count: 3,
      summary_min_responses: 2,
      summary_unavailable_reason: null,
      ...overrides,
    };
    return state;
  }

  test('writes a summary on request and filters the responses by its themes', async ({ page }) => {
    const state = feedbackState();
    state.feedbackSummaryReply = {
      overview: 'Raters liked the task, but the timer is too short for long questions.',
      themes: [
        {
          label: 'Timer too short',
          tone: 'negative',
          rater_ids: [11, 12],
          quote: 'The timer ran out on the long code questions.',
        },
        { label: 'Instructions unclear on ties', tone: 'negative', rater_ids: [13], quote: null },
      ],
      response_count: 3,
      current_response_count: 3,
      model: 'oai/gpt-6-luna',
      requested_by: 'admin@example.com',
      created_at: '2026-07-25T09:00:00Z',
      stale: false,
    };
    await installApiMocks(page, state);
    await page.goto('/admin/experiments/1');

    await page.getByRole('button', { name: 'View feedback' }).click();
    await expect(page).toHaveURL('/admin/experiments/1/feedback');
    await expect(page.getByRole('heading', { name: 'Feedback: Feedback Internal Name' })).toBeVisible();
    await expect(page.getByTestId('feedback-count')).toHaveText('3');
    const list = page.getByTestId('feedback-responses');
    await expect(list.getByRole('listitem')).toHaveCount(3);

    // No summary until one is asked for.
    expect(state.feedbackSummaryRequests).toEqual([]);
    await page.getByRole('button', { name: 'Write summary' }).click();
    const summary = page.getByTestId('feedback-summary');
    await expect(summary).toContainText('Raters liked the task, but the timer is too short');
    expect(state.feedbackSummaryRequests).toEqual([1]);

    // A theme filters the list to its raters and tags their responses.
    await summary.getByRole('button', { name: /Timer too short/ }).click();
    await expect(list.getByRole('listitem')).toHaveCount(2);
    await expect(list.getByRole('listitem').first()).toContainText('Timer too short');
    await page.getByRole('button', { name: 'Clear theme filter: Timer too short' }).click();
    await expect(list.getByRole('listitem')).toHaveCount(3);

    await page.getByLabel('Search feedback').fill('instructions');
    await expect(list.getByRole('listitem')).toHaveCount(1);
    await expect(list).toContainText('660d6a1f4a7f1337de235d13');
    await page.getByLabel('Search feedback').fill('');

    await page.getByRole('button', { name: 'Longest' }).click();
    await expect(list.getByRole('listitem').first()).toContainText('660d6a1f4a7f1337de235d12');
  });

  test('a stale summary offers an update, and a failed one says so', async ({ page }) => {
    const state = feedbackState({
      summary: {
        overview: 'An older summary.',
        themes: [],
        response_count: 2,
        current_response_count: 3,
        model: 'oai/gpt-6-luna',
        requested_by: null,
        created_at: '2026-07-24T13:00:00Z',
        stale: true,
      },
    });
    await installApiMocks(page, state);
    await page.goto('/admin/experiments/1/feedback');

    const summary = page.getByTestId('feedback-summary');
    await expect(summary).toContainText('An older summary.');
    await expect(summary).toContainText("It doesn't reflect that yet.");
    await summary.getByRole('button', { name: 'Update with 1 new' }).click();
    await expect(page.getByTestId('feedback-summary-error')).toContainText("Couldn't write the summary");
    // The old summary stays on screen.
    await expect(summary).toContainText('An older summary.');
  });

  test('a summary being written shows progress until it lands', async ({ page }) => {
    const state = feedbackState();
    state.feedbackSummaryPolls = 2;
    state.feedbackSummaryReply = {
      overview: 'Written in the background.',
      themes: [],
      response_count: 3,
      current_response_count: 3,
      model: 'oai/gpt-6-luna',
      requested_by: null,
      created_at: '2026-07-25T09:00:00Z',
      stale: false,
    };
    await installApiMocks(page, state);
    await page.goto('/admin/experiments/1/feedback');

    await page.getByRole('button', { name: 'Write summary' }).click();
    const summary = page.getByTestId('feedback-summary');
    await expect(summary).toContainText('Reading 3 responses');
    await expect(summary).toContainText('Written in the background.', { timeout: 10_000 });
  });


  test('too few responses offers no summary', async ({ page }) => {
    const state = feedbackState({
      responses: RESPONSES.slice(0, 1),
      summary_response_count: 1,
      summary_min_responses: 5,
    });
    await installApiMocks(page, state);
    await page.goto('/admin/experiments/1/feedback');

    await expect(page.getByTestId('feedback-summary')).toContainText('A summary needs at least 5 responses');
    await expect(page.getByRole('button', { name: 'Write summary' })).toHaveCount(0);
  });
});

test('grouped list cards, wave chips, and create-panel group picker', async ({ page }) => {
  const state = createMockState();
  state.datasets = [
    { id: 1, name: 'medqa', waves: ['fall25', 'sp26'], created_at: '2026-03-09T00:00:00Z' },
  ];
  state.nextDatasetId = 2;
  state.groups = [
    {
      id: 1,
      name: 'MedQA Fall',
      dataset_id: 1,
      dataset_name: 'medqa',
      wave: 'fall25',
      experiment_count: 2,
      created_at: '2026-03-09T00:00:00Z',
    },
  ];
  state.nextGroupId = 2;
  state.experiments = [
    buildExperiment(state, {
      name: 'MedQA none',
      assistance_method: 'none',
      group_id: 1,
      group_name: 'MedQA Fall',
      group_dataset_id: 1,
      group_dataset_name: 'medqa',
      wave: 'fall25',
      spend_minor_units: 400,
    }),
    buildExperiment(state, {
      name: 'MedQA top-n',
      assistance_method: 'top_n',
      group_id: 1,
      group_name: 'MedQA Fall',
      group_dataset_id: 1,
      group_dataset_name: 'medqa',
      wave: 'fall25',
      spend_minor_units: 250,
      needs_attention: true,
      attention_reason: 'A round draft is waiting to be published on Prolific.',
    }),
    buildExperiment(state, {
      name: 'Scratch draft',
      spend_minor_units: 0,
    }),
  ];

  await installApiMocks(page, state);
  await page.goto('/admin');

  await expect(page.getByTestId('group-card-1')).toBeVisible();
  await expect(page.getByTestId('group-spend-1')).toHaveText('$6.50');
  await expect(page.getByTestId('group-card-toggle-1')).toContainText('MedQA Fall');
  await expect(page.getByTestId('group-wave-1')).toBeVisible();
  // A control row carries no method tag at all — absence is the signal.
  await expect(page.getByTestId('group-card-1').getByTestId('experiment-method-none')).toHaveCount(0);
  await expect(page.getByTestId('group-card-1').getByTestId('experiment-method-top_n')).toBeVisible();
  // Arm coverage is stated once per group instead of once per row.
  const assistance = page.getByTestId('group-assistance-1');
  await expect(assistance).toContainText('Unassisted');
  await expect(assistance).toContainText('Top-N');
  await expect(page.getByTestId('group-card-ungrouped')).toBeVisible();
  await expect(page.getByTestId('group-card-ungrouped')).not.toHaveAttribute(
    'data-testid',
    'group-assistance-ungrouped',
  );
  await expect(page.getByText('Scratch draft')).toBeVisible();

  await page.getByTestId('wave-filter-fall25').click();
  await expect(page.getByText('Scratch draft')).toHaveCount(0);
  await expect(page.getByText('MedQA none')).toBeVisible();

  await page.getByRole('button', { name: 'Clear filters' }).click();
  await expect(page.getByText('Scratch draft')).toBeVisible();

  await page.getByTestId('grouped-toggle').click();
  await expect(page.getByTestId('group-card-1')).toHaveCount(0);
  await expect(page.getByText('MedQA none')).toBeVisible();
  // Flat rows state their own group · dataset · wave in place of a wave pill.
  await expect(page.getByText('MedQA Fall · medqa · fall25').first()).toBeVisible();
  await expect(page.getByText('Ungrouped · scratch work')).toBeVisible();

  await page.getByTestId('grouped-toggle').click();
  await openCreatePanel(page);
  await page.getByTestId('group-picker').click();
  await page.getByTestId('group-option-1').click();
  await expect(page.getByTestId('group-picker')).toContainText('MedQA Fall');

  await page.getByTestId('assistance-method-none').click();
  await expect(page.getByTestId('duplicate-method-warning')).toBeVisible();
  await page.getByTestId('assistance-method-human_as_a_tool').click();
  await expect(page.getByTestId('duplicate-method-warning')).toHaveCount(0);

  // Typing in the picker and pressing "Create" carries the text into the
  // builder rather than discarding it.
  await page.getByTestId('group-picker').click();
  await page.getByTestId('group-picker-input').fill('MedQA Spring');
  await page.getByTestId('group-picker-create').click();
  await expect(page.getByTestId('new-group-panel')).toBeVisible();
  await expect(page.getByTestId('new-group-name-input')).toHaveValue('MedQA Spring');
  await page.getByTestId('dataset-chip-1').click();
  await page.getByTestId('wave-chip-sp26').click();
  await page.getByTestId('experiment-name-input').fill('MedQA spring none');
  await page.getByRole('button', { name: 'Create Experiment' }).click();

  await expect(page.getByRole('heading', { name: 'MedQA spring none' })).toBeVisible();
  expect(state.groups.some((group) => group.name === 'MedQA Spring' && group.wave === 'sp26')).toBe(true);
});

test('duplicating into an older wave group warns on the copy', async ({ page }) => {
  const state = createMockState();
  state.datasets = [{ id: 1, name: 'medqa', waves: ['sp26'], created_at: '2026-03-09T00:00:00Z' }];
  state.groups = [
    {
      id: 1,
      name: 'MedQA Spring',
      dataset_id: 1,
      dataset_name: 'medqa',
      wave: 'sp26',
      experiment_count: 1,
      created_at: '2026-03-09T00:00:00Z',
    },
  ];
  state.experiments = [
    buildExperiment(state, {
      name: 'MedQA none',
      status: 'FINISHED',
      group_id: 1,
      group_name: 'MedQA Spring',
      group_dataset_id: 1,
      group_dataset_name: 'medqa',
      wave: 'sp26',
    }),
  ];

  await installApiMocks(page, state, { currentWave: 'fall26' });
  await page.goto('/admin');

  await page.getByRole('button', { name: 'Actions for MedQA none' }).click();
  await page.getByTestId('row-action-duplicate').click();

  await expect(page).toHaveURL(/\/admin\/experiments\/2$/);
  const warning = page.getByTestId('duplicate-wave-warning');
  await expect(warning).toBeVisible();
  await expect(warning).toContainText('MedQA Spring (wave sp26)');
  await expect(warning).toContainText('the current wave is fall26');
  await expect(warning).toContainText('move it to a fall26 group before launch');
  // The loud warning replaces the small notice rather than doubling it.
  await expect(page.getByTestId('draft-wave-notice')).toHaveCount(0);
});

test('on a phone the section tabs scroll sideways and stay on screen', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const state = createMockState();
  state.experiments = [buildExperiment(state, { id: 1, name: 'Phone Tabs', question_count: 2 })];
  state.nextExperimentId = 2;
  state.uploads[1] = [];
  state.rounds[1] = [];
  state.recommendations[1] = {
    avg_time_per_question_seconds: 0,
    remaining_rating_actions: 0,
    total_hours_remaining: 0,
    recommended_places: 0,
    is_complete: false,
  };
  await installApiMocks(page, state);
  await page.goto('/admin/experiments/1');

  // One tab row at every width: no separate section dropdown on phones.
  await expect(page.getByTestId('tab-overview')).toBeVisible();
  await expect(page.getByRole('combobox', { name: 'Section' })).toHaveCount(0);

  // The last tab starts off-screen; picking it scrolls it fully into view.
  const launch = page.getByTestId('tab-launch');
  await launch.click();
  await expect(launch).toBeInViewport({ ratio: 1 });

  // Scrolling a long section keeps the tab row pinned to the top.
  await page.getByTestId('tab-instructions').click();
  await page.mouse.wheel(0, 1500);
  await expect.poll(() => page.evaluate(() => window.scrollY)).toBeGreaterThan(300);
  await expect(page.getByTestId('tab-instructions')).toBeInViewport();

  // Switching tabs from down the page starts the new section at its top.
  await page.getByTestId('tab-questions').click();
  await expect.poll(() => page.evaluate(() => window.scrollY)).toBeLessThan(600);
  await expect(page.getByTestId('tab-questions')).toBeInViewport();

  // Nothing pushes the page wider than the phone.
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
});

test('a DRAFT in an older wave group keeps a small wave notice', async ({ page }) => {
  const state = createMockState();
  const inGroup = (id: number, name: string, wave: string) => ({
    group_id: id,
    group_name: name,
    group_dataset_id: 1,
    group_dataset_name: 'medqa',
    wave,
  });
  state.experiments = [
    buildExperiment(state, { name: 'Spring draft', ...inGroup(1, 'MedQA Spring', 'sp26') }),
    buildExperiment(state, { name: 'Fall draft', ...inGroup(2, 'MedQA Fall', 'fall26') }),
    buildExperiment(state, {
      name: 'Spring launched',
      status: 'LAUNCH',
      ...inGroup(1, 'MedQA Spring', 'sp26'),
    }),
  ];
  // Prolific off: these pages need no round or recommendation mocks.
  await installApiMocks(page, state, { currentWave: 'fall26', prolificEnabled: false });

  await page.goto('/admin/experiments/1');
  const notice = page.getByTestId('draft-wave-notice');
  await expect(notice).toBeVisible();
  await expect(notice).toContainText('MedQA Spring is a sp26 group');
  await expect(notice).toContainText('the current wave is fall26');
  await expect(page.getByTestId('duplicate-wave-warning')).toHaveCount(0);

  // Current-wave drafts and launched experiments get no notice. Waiting on
  // platform status first keeps the absence check from passing too early.
  for (const id of [2, 3]) {
    const statusLoaded = page.waitForResponse('**/api/admin/platform-status');
    await page.goto(`/admin/experiments/${id}`);
    await statusLoaded;
    await expect(page.getByRole('heading', { level: 1 })).toBeVisible();
    await expect(page.getByTestId('draft-wave-notice')).toHaveCount(0);
  }
});

function groupRecord(
  id: number,
  name: string,
  dataset: { id: number; name: string },
  wave: string,
): GroupRecord {
  return {
    id,
    name,
    dataset_id: dataset.id,
    dataset_name: dataset.name,
    wave,
    experiment_count: 1,
    created_at: '2026-03-09T00:00:00Z',
  };
}

function memberOf(group: GroupRecord): Partial<ExperimentRecord> {
  return {
    group_id: group.id,
    group_name: group.name,
    group_dataset_id: group.dataset_id,
    group_dataset_name: group.dataset_name,
    wave: group.wave,
  };
}

const MEDQA = { id: 1, name: 'medqa' };

function isExperimentPatch(experimentId: number) {
  return (request: { method(): string; url(): string }) =>
    request.method() === 'PATCH' &&
    new URL(request.url()).pathname === `/api/admin/experiments/${experimentId}`;
}

test('the group picker moves a draft to another group and out of groups', async ({ page }) => {
  const state = createMockState();
  const spring = groupRecord(1, 'MedQA Spring', MEDQA, 'sp26');
  const fall = groupRecord(2, 'MedQA Fall', MEDQA, 'fall26');
  // Sorts before medqa by dataset name, so its place shows medqa comes first.
  const gpqa = groupRecord(3, 'GPQA Fall', { id: 2, name: 'gpqa' }, 'fall26');
  state.groups = [gpqa, fall, spring];
  state.experiments = [buildExperiment(state, { name: 'Spring draft', ...memberOf(spring) })];
  await installApiMocks(page, state, { currentWave: 'fall26', prolificEnabled: false });

  await page.goto('/admin/experiments/1');
  const control = page.getByTestId('group-control');
  await expect(control).toContainText('MedQA Spring · medqa × sp26');
  await expect(page.getByTestId('draft-wave-notice')).toBeVisible();
  await control.getByTestId('group-move-button').click();

  const select = page.getByTestId('group-select');
  await expect(select.locator('optgroup')).toHaveCount(2);
  expect(
    await select.locator('optgroup').evaluateAll((els) => els.map((el) => el.getAttribute('label'))),
  ).toEqual(['medqa', 'gpqa']);
  await expect(select.locator('option', { hasText: 'MedQA Fall · fall26 (current wave)' })).toHaveCount(1);
  // Unchanged: nothing to save.
  await expect(page.getByTestId('group-save')).toBeDisabled();

  // Same dataset: one click, no confirm.
  await select.selectOption('2');
  const move = page.waitForRequest(isExperimentPatch(1));
  await page.getByTestId('group-save').click();
  expect((await move).postDataJSON()).toEqual({ assistance_method: 'none', group_id: 2 });
  await expect(page.getByRole('dialog')).toHaveCount(0);
  await expect(control).toContainText('MedQA Fall · medqa × fall26');
  await expect(page.getByTestId('draft-wave-notice')).toHaveCount(0);

  await control.getByTestId('group-move-button').click();
  await page.getByTestId('group-select').selectOption('');
  const ungroup = page.waitForRequest(isExperimentPatch(1));
  await page.getByTestId('group-save').click();
  expect((await ungroup).postDataJSON()).toEqual({ assistance_method: 'none', group_id: null });
  await expect(page.getByTestId('group-current')).toHaveText('Ungrouped');
});

test('moving a draft to another dataset asks first; from ungrouped it does not', async ({
  page,
}) => {
  const state = createMockState();
  const spring = groupRecord(1, 'MedQA Spring', MEDQA, 'sp26');
  const gpqa = groupRecord(2, 'GPQA Fall', { id: 2, name: 'gpqa' }, 'fall26');
  state.groups = [spring, gpqa];
  state.experiments = [buildExperiment(state, { name: 'Spring draft', ...memberOf(spring) })];
  await installApiMocks(page, state, { prolificEnabled: false });
  let patches = 0;
  page.on('request', (request) => {
    if (isExperimentPatch(1)(request)) patches++;
  });

  await page.goto('/admin/experiments/1');
  const control = page.getByTestId('group-control');
  const dialog = page.getByRole('dialog', { name: 'Move from medqa to gpqa?' });
  await control.getByTestId('group-move-button').click();
  await page.getByTestId('group-select').selectOption('2');
  await page.getByTestId('group-save').click();
  await expect(dialog).toContainText('re-attributes this experiment from medqa to gpqa');

  await dialog.getByRole('button', { name: 'Cancel' }).click();
  await expect(dialog).toHaveCount(0);
  await expect(page.getByTestId('group-select')).toHaveValue('2');
  expect(patches).toBe(0);
  expect(state.experiments[0].group_id).toBe(1);

  await page.getByTestId('group-save').click();
  const move = page.waitForRequest(isExperimentPatch(1));
  await dialog.getByRole('button', { name: 'Move', exact: true }).click();
  expect((await move).postDataJSON()).toEqual({ assistance_method: 'none', group_id: 2 });
  await expect(control).toContainText('GPQA Fall · gpqa × fall26');

  // No confirm without a dataset on both sides: ungroup, then move in from ungrouped.
  for (const [value, shown] of [
    ['', 'Ungrouped'],
    ['1', 'MedQA Spring · medqa × sp26'],
  ]) {
    await control.getByTestId('group-move-button').click();
    await page.getByTestId('group-select').selectOption(value);
    const patch = page.waitForRequest(isExperimentPatch(1));
    await page.getByTestId('group-save').click();
    await patch;
    await expect(page.getByTestId('group-current')).toHaveText(shown);
    await expect(page.getByRole('dialog')).toHaveCount(0);
  }
  expect(patches).toBe(3);
});

test('saving other fields leaves the group out of the PATCH', async ({ page }) => {
  const state = createMockState();
  const spring = groupRecord(1, 'MedQA Spring', MEDQA, 'sp26');
  state.groups = [spring];
  state.experiments = [buildExperiment(state, { name: 'Spring draft', ...memberOf(spring) })];
  await installApiMocks(page, state, { prolificEnabled: false });

  await page.goto('/admin/experiments/1');
  await page.getByRole('button', { name: 'Edit public name' }).click();
  await page.getByRole('textbox', { name: 'Public name' }).fill('Spring draft v2');
  const rename = page.waitForRequest(isExperimentPatch(1));
  await page.getByRole('button', { name: 'Save name' }).click();
  expect((await rename).postDataJSON()).not.toHaveProperty('group_id');
  await expect(page.getByTestId('public-name')).toHaveText('Spring draft v2');
  await expect(page.getByTestId('group-current')).toHaveText('MedQA Spring · medqa × sp26');
  expect(state.experiments[0].group_id).toBe(1);
});

test('the duplicate warning moves the copy to the existing current-wave group', async ({ page }) => {
  const state = createMockState();
  state.datasets = [{ ...MEDQA, waves: ['sp26', 'fall26'], created_at: '2026-03-09T00:00:00Z' }];
  const spring = groupRecord(1, 'MedQA Spring', MEDQA, 'sp26');
  const fall = groupRecord(2, 'MedQA Fall', MEDQA, 'fall26');
  state.groups = [fall, spring];
  state.experiments = [
    buildExperiment(state, { name: 'MedQA none', status: 'FINISHED', ...memberOf(spring) }),
  ];
  await installApiMocks(page, state, { currentWave: 'fall26' });

  await page.goto('/admin');
  await page.getByRole('button', { name: 'Actions for MedQA none' }).click();
  await page.getByTestId('row-action-duplicate').click();
  await expect(page).toHaveURL(/\/admin\/experiments\/2$/);

  const warning = page.getByTestId('duplicate-wave-warning');
  await warning.getByRole('button', { name: 'Move to medqa × fall26' }).click();

  // No confirm: the group exists, so nothing is created.
  await expect(warning).toHaveCount(0);
  await expect(page.getByTestId('draft-wave-notice')).toHaveCount(0);
  await expect(page.getByTestId('group-control')).toContainText('MedQA Fall · medqa × fall26');
  expect(state.groups).toHaveLength(2);
  expect(state.experiments[1].group_id).toBe(2);
});

test('the wave notice adds the wave and creates the group only after confirm', async ({ page }) => {
  const state = createMockState();
  state.datasets = [{ ...MEDQA, waves: ['sp26'], created_at: '2026-03-09T00:00:00Z' }];
  const spring = groupRecord(1, 'MedQA Spring', MEDQA, 'sp26');
  state.groups = [spring];
  state.nextGroupId = 2;
  state.experiments = [buildExperiment(state, { name: 'Spring draft', ...memberOf(spring) })];
  await installApiMocks(page, state, { currentWave: 'fall26', prolificEnabled: false });

  await page.goto('/admin/experiments/1');
  const notice = page.getByTestId('draft-wave-notice');
  const fix = notice.getByRole('button', { name: 'Move to medqa × fall26' });
  const dialog = page.getByRole('dialog', { name: 'Create a fall26 group for medqa?' });

  await fix.click();
  await expect(dialog).toContainText('adds fall26 to its waves, creates the group “medqa fall26”');
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  await expect(dialog).toHaveCount(0);
  await expect(notice).toBeVisible();
  expect(state.datasets[0].waves).toEqual(['sp26']);
  expect(state.groups).toHaveLength(1);
  expect(state.experiments[0].group_id).toBe(1);

  await fix.click();
  await dialog.getByRole('button', { name: 'Create and move' }).click();
  await expect(notice).toHaveCount(0);
  await expect(page.getByTestId('group-control')).toContainText('medqa fall26 · medqa × fall26');
  expect(state.datasets[0].waves).toEqual(['sp26', 'fall26']);
  expect(state.groups.map((group) => [group.name, group.wave])).toEqual([
    ['MedQA Spring', 'sp26'],
    ['medqa fall26', 'fall26'],
  ]);
  expect(state.experiments[0].group_id).toBe(2);
});

test('create-and-move keeps waves added meanwhile and recovers from a lost race', async ({
  page,
}) => {
  const state = createMockState();
  state.datasets = [{ ...MEDQA, waves: ['sp26'], created_at: '2026-03-09T00:00:00Z' }];
  const spring = groupRecord(1, 'MedQA Spring', MEDQA, 'sp26');
  state.groups = [spring];
  state.nextGroupId = 2;
  state.experiments = [buildExperiment(state, { name: 'Spring draft', ...memberOf(spring) })];
  await installApiMocks(page, state, { currentWave: 'fall26', prolificEnabled: false });
  // Another admin creates the fall26 group just before ours, so ours gets a 409.
  await page.route('**/api/admin/experiment-groups', async (route) => {
    if (route.request().method() === 'POST' && state.groups.length === 1) {
      state.groups.push(groupRecord(state.nextGroupId++, 'MedQA Fall', MEDQA, 'fall26'));
    }
    await route.fallback();
  });

  await page.goto('/admin/experiments/1');
  const notice = page.getByTestId('draft-wave-notice');
  const fix = notice.getByRole('button', { name: 'Move to medqa × fall26' });
  const dialog = page.getByRole('dialog', { name: 'Create a fall26 group for medqa?' });

  await fix.click();
  await expect(dialog).toBeVisible();
  // Added by someone else while the dialog is open: must survive our wave add.
  state.datasets[0].waves.push('sp27');
  await dialog.getByRole('button', { name: 'Create and move' }).click();
  await expect(page.getByText('A group for this dataset in wave already exists.')).toBeVisible();
  await expect(dialog).toHaveCount(0);
  expect(state.datasets[0].waves).toEqual(['sp26', 'sp27', 'fall26']);
  expect(state.experiments[0].group_id).toBe(1);

  // Retry moves to the group that won; no second group is created.
  await fix.click();
  await expect(notice).toHaveCount(0);
  await expect(page.getByTestId('group-control')).toContainText('MedQA Fall · medqa × fall26');
  expect(state.groups).toHaveLength(2);
  expect(state.experiments[0].group_id).toBe(2);
});

test('a launched experiment shows its group without move controls', async ({ page }) => {
  const state = createMockState();
  const spring = groupRecord(1, 'MedQA Spring', MEDQA, 'sp26');
  state.groups = [spring];
  state.experiments = [
    buildExperiment(state, { name: 'Spring launched', status: 'LAUNCH', ...memberOf(spring) }),
  ];
  await installApiMocks(page, state, { currentWave: 'fall26', prolificEnabled: false });

  await page.goto('/admin/experiments/1');
  const control = page.getByTestId('group-control');
  await expect(control).toContainText('MedQA Spring · medqa × sp26');
  await expect(control.getByTestId('group-locked')).toHaveText('Locked');
  await expect(control.getByTestId('group-move-button')).toHaveCount(0);
  await expect(page.getByTestId('move-to-current-wave')).toHaveCount(0);

  // A locked group must not be sent: the backend 400s on any change.
  await page.getByRole('button', { name: 'Edit public name' }).click();
  await page.getByRole('textbox', { name: 'Public name' }).fill('Spring launched v2');
  await page.getByRole('button', { name: 'Save name' }).click();
  await expect(page.getByTestId('public-name')).toHaveText('Spring launched v2');
  await expect(control).toContainText('MedQA Spring · medqa × sp26');
});

test('group picker keyboard: type-ahead commits the match, not "No group"', async ({ page }) => {
  const state = createMockState();
  state.datasets = [
    { id: 1, name: 'medqa', waves: ['fall25', 'sp26'], created_at: '2026-03-09T00:00:00Z' },
  ];
  state.nextDatasetId = 2;
  state.groups = [
    {
      id: 1,
      name: 'MedQA Fall 25',
      dataset_id: 1,
      dataset_name: 'medqa',
      wave: 'fall25',
      experiment_count: 7,
      created_at: '2026-03-09T00:00:00Z',
    },
    {
      id: 2,
      name: 'GPQA Spring 26',
      dataset_id: 1,
      dataset_name: 'medqa',
      wave: 'sp26',
      experiment_count: 1,
      created_at: '2026-03-09T00:00:00Z',
    },
  ];
  state.nextGroupId = 3;

  await installApiMocks(page, state);
  await page.goto('/admin');

  // Typing to a single match and pressing Enter picks that match. The highlight
  // used to stay pinned to the "No group" row, so this silently ungrouped.
  await openCreatePanel(page);
  await page.getByTestId('group-picker').click();
  await page.getByTestId('group-picker-input').fill('MedQA Fall');
  await page.getByTestId('group-picker-input').press('Enter');
  await expect(page.getByTestId('group-picker')).toContainText('MedQA Fall 25');

  // Reopening with a selection highlights it, so a bare Enter is a no-op rather
  // than a clear.
  await page.getByTestId('group-picker').click();
  await page.getByTestId('group-picker-input').press('Enter');
  await expect(page.getByTestId('group-picker')).toContainText('MedQA Fall 25');

  // A typed name that matches nothing opens the builder seeded with it.
  await page.getByTestId('group-picker').click();
  await page.getByTestId('group-picker-input').fill('MedQA Winter 26');
  await page.getByTestId('group-picker-input').press('Enter');
  await expect(page.getByTestId('new-group-panel')).toBeVisible();
  await expect(page.getByTestId('new-group-name-input')).toHaveValue('MedQA Winter 26');

  // Counts come from the server field, not from the (page-capped) list.
  await page.getByTestId('group-picker').click();
  await expect(page.getByTestId('group-option-1')).toContainText('medqa · 7');
});

test('new dataset collects wave tokens one at a time', async ({ page }) => {
  const state = createMockState();
  await installApiMocks(page, state);
  await page.goto('/admin');

  await openCreatePanel(page);
  await page.getByTestId('group-picker').click();
  await page.getByTestId('group-picker-create').click();
  await page.getByTestId('new-group-name-input').fill('MedQA Spring');
  await page.getByTestId('dataset-chip-new').click();
  await page.getByTestId('new-dataset-name-input').fill('medqa');
  // The wave row is present before any token exists — it no longer appears and
  // vanishes with the dataset choice.
  await expect(page.getByTestId('new-group-wave')).toBeVisible();
  const waveInput = page.getByTestId('new-dataset-wave-input');
  await waveInput.fill('fall25');
  await waveInput.press('Enter');
  await waveInput.fill('SP26');
  await waveInput.press('Enter');
  // Tokens are lowercased and become chips.
  await expect(page.getByTestId('wave-chip-fall25')).toBeVisible();
  // A typo'd token can be removed without cancelling the whole builder.
  await waveInput.fill('sp26x');
  await waveInput.press('Enter');
  await page.getByTestId('wave-chip-remove-sp26x').click();
  await expect(page.getByTestId('wave-chip-sp26x')).toHaveCount(0);
  await page.getByTestId('wave-chip-sp26').click();
  await page.getByTestId('experiment-name-input').fill('MedQA spring none');
  await page.getByRole('button', { name: 'Create Experiment' }).click();

  await expect(page.getByRole('heading', { name: 'MedQA spring none' })).toBeVisible();
  expect(state.datasets.some((dataset) => dataset.name === 'medqa' && dataset.waves.includes('sp26'))).toBe(
    true,
  );
  expect(state.groups.some((group) => group.name === 'MedQA Spring' && group.wave === 'sp26')).toBe(true);
});

test('failed experiment create reuses the group already made', async ({ page }) => {
  const state = createMockState();
  state.datasets = [
    { id: 1, name: 'medqa', waves: ['fall25', 'sp26'], created_at: '2026-03-09T00:00:00Z' },
  ];
  state.nextDatasetId = 2;
  await installApiMocks(page, state);
  await page.goto('/admin');

  await openCreatePanel(page);
  await page.getByTestId('group-picker').click();
  await page.getByTestId('group-picker-create').click();
  await page.getByTestId('new-group-name-input').fill('MedQA Spring');
  await page.getByTestId('dataset-chip-1').click();
  await page.getByTestId('wave-chip-sp26').click();
  await page.getByTestId('experiment-name-input').fill('TRIGGER-FAIL');
  await page.getByRole('button', { name: 'Create Experiment' }).click();

  await expect(page.getByText('Could not create experiment')).toBeVisible();
  expect(state.groups.filter((group) => group.name === 'MedQA Spring')).toHaveLength(1);

  await page.getByTestId('experiment-name-input').fill('MedQA spring none');
  await page.getByRole('button', { name: 'Create Experiment' }).click();

  await expect(page.getByRole('heading', { name: 'MedQA spring none' })).toBeVisible();
  expect(state.groups.filter((group) => group.name === 'MedQA Spring')).toHaveLength(1);
});

test('a validation error shows each field and message, not the raw JSON body', async ({
  page,
}) => {
  const state = createMockState();
  await installApiMocks(page, state);
  await page.goto('/admin');

  await openCreatePanel(page);
  await page.getByTestId('experiment-name-input').fill('TRIGGER-422');
  await page.getByRole('button', { name: 'Create Experiment' }).click();

  const alert = page.getByRole('alert').filter({ hasText: 'tags[0]' });
  await expect(alert).toHaveText(
    'num_ratings_per_question: Input should be a valid integer, unable to parse string as an integer; ' +
      'tags[0]: String should have at most 64 characters',
  );
  // No fallback wrapper, no JSON, and none of the rejected values echoed back.
  await expect(alert).not.toContainText('Request failed');
  await expect(alert).not.toContainText('{');
  await expect(alert).not.toContainText('three');
});

test('the new-experiment panel opens from the header and closes on Escape', async ({ page }) => {
  const state = createMockState();
  await installApiMocks(page, state);
  await page.goto('/admin');

  const opener = page.getByTestId('new-experiment-button');
  const appInert = () => page.evaluate(() => document.getElementById('root')?.inert ?? null);
  await expect(page.getByTestId('create-drawer')).toBeHidden();
  await opener.click();
  await expect(page.getByRole('dialog', { name: 'New experiment' })).toBeVisible();
  await expect(page.getByTestId('experiment-name-input')).toBeFocused();
  // The page behind the panel is out of the tab order while it is open.
  expect(await appInert()).toBe(true);

  // Escape inside the group picker closes the picker, not the whole panel.
  await page.getByTestId('group-picker').click();
  await page.getByTestId('group-picker-input').press('Escape');
  await expect(page.getByTestId('create-drawer')).toBeVisible();

  // A half-built new group survives closing and reopening the panel.
  await page.getByTestId('group-picker').click();
  await page.getByTestId('group-picker-input').fill('Draft group');
  await page.getByTestId('group-picker-input').press('Enter');
  await expect(page.getByTestId('new-group-name-input')).toHaveValue('Draft group');

  await page.keyboard.press('Escape');
  await expect(page.getByTestId('create-drawer')).toBeHidden();
  await expect(opener).toBeFocused();
  expect(await appInert()).toBe(false);

  await opener.click();
  await expect(page.getByTestId('new-group-name-input')).toHaveValue('Draft group');
});

test('tag input enforces the length and count limits while typing', async ({ page }) => {
  const state = createMockState();
  // One existing tag, so there is a suggestion chip for the full state to hide.
  state.experiments = [buildExperiment(state, { name: 'Tagged', tags: ['needs-review'] })];
  await installApiMocks(page, state);
  await page.goto('/admin');
  await openCreatePanel(page);

  const input = page.getByTestId('experiment-tags-input');
  const suggestion = page.getByTestId('tag-suggestion-needs-review');
  await expect(suggestion).toBeVisible();

  // Length: typing stops at 64 characters rather than failing on submit.
  await input.pressSequentially('x'.repeat(70));
  await expect(input).toHaveValue('x'.repeat(64));
  await input.fill('');

  // Count: after 20 tags the input stops accepting more.
  for (let i = 0; i < 20; i += 1) {
    await input.fill(`tag-${i}`);
    await input.press('Enter');
  }
  await expect(page.getByTestId('selected-tag-tag-19')).toBeVisible();
  await expect(input).toHaveAttribute('readonly', '');
  await expect(input).toHaveAttribute('placeholder', /Limit of 20 tags reached/);
  // Suggestions would be dead buttons while full, so they are hidden.
  await expect(suggestion).toHaveCount(0);
  await input.pressSequentially('tag-20');
  await input.press('Enter');
  await expect(page.getByTestId('selected-tag-tag-20')).toHaveCount(0);

  // Backspace still frees a slot, and the input accepts again.
  await input.press('Backspace');
  await expect(page.getByTestId('selected-tag-tag-19')).toHaveCount(0);
  await expect(input).not.toHaveAttribute('readonly', '');
  await expect(suggestion).toBeVisible();
  await input.fill('tag-20');
  await input.press('Enter');
  await expect(page.getByTestId('selected-tag-tag-20')).toBeVisible();
});

test('tag suggestions rank by usage, row chips filter, and create adds a new tag', async ({
  page,
}) => {
  const state = createMockState();
  state.experiments = [
    buildExperiment(state, { name: 'Needs review A', tags: ['needs-review', 'pilot-batch-2'] }),
    buildExperiment(state, { name: 'Needs review B', tags: ['needs-review'] }),
    buildExperiment(state, { name: 'Needs review C', tags: ['needs-review', 'alpha'] }),
    buildExperiment(state, { name: 'Scratch draft' }),
  ];

  await installApiMocks(page, state);
  await page.goto('/admin');

  await page.getByTestId('experiment-tag-needs-review').first().click();
  await expect(page.getByTestId('tag-filter-chip')).toContainText('needs-review');
  await expect(page.getByText('Scratch draft')).toHaveCount(0);
  await expect(page.getByText('Needs review A')).toBeVisible();

  await page.getByRole('button', { name: 'Clear filters' }).click();
  await expect(page.getByText('Scratch draft')).toBeVisible();

  await openCreatePanel(page);
  await expect(page.getByTestId('tag-suggestion-needs-review')).toBeVisible();
  await expect(page.getByTestId('tag-suggestion-alpha')).toBeVisible();
  await expect(page.getByTestId('tag-suggestion-pilot-batch-2')).toBeVisible();
  await expect(page.getByTestId('tag-suggestion-needs-review')).toContainText('3');
  await page.getByTestId('tag-suggestion-needs-review').click();
  await expect(page.getByTestId('selected-tag-needs-review')).toBeVisible();

  await page.getByTestId('experiment-tags-input').fill('client-x');
  await page.getByTestId('tag-create-new').click();
  await expect(page.getByTestId('selected-tag-client-x')).toBeVisible();

  await page.getByTestId('experiment-name-input').fill('Tagged draft');
  await page.getByRole('button', { name: 'Create Experiment' }).click();

  await expect(page.getByRole('heading', { name: 'Tagged draft' })).toBeVisible();
  expect(state.experiments[0].tags).toEqual(['needs-review', 'client-x']);
});


test('a testing preview cannot start a pilot, and the banner says why', async ({ page }) => {
  // #174: a `preview-testing` draft isn't missing anything, so the banner
  // doesn't say it is; it names what is missing after that.
  const fixes = [
    'Testing preview only: this experiment is tagged preview-testing.',
    'Questions: upload questions on the Questions tab.',
  ];
  const state = createMockState();
  state.experiments = [
    buildExperiment(state, {
      id: 1,
      name: 'Passages fall25 control-TESTONLY',
      question_count: 0,
      tags: ['preview-testing'],
      launch_ready: false,
      launch_blockers: ['testing preview', 'questions'],
      launch_blocker_fixes: fixes,
      launch_blocker_summary: 'this experiment is a testing preview and is missing questions',
    }),
  ];
  state.nextExperimentId = 2;
  state.uploads[1] = [];
  state.rounds[1] = [];

  await installApiMocks(page, state);
  await page.goto('/admin/experiments/1');
  await page.getByTestId('tab-launch').click();

  const banner = page.getByTestId('launch-blockers');
  await expect(banner).toContainText(
    "The pilot draft can't be created yet: this experiment is a testing preview and is missing questions.",
  );
  for (const fix of fixes) {
    await expect(banner).toContainText(fix);
  }
  await expect(page.getByTestId('run-pilot-button')).toBeDisabled();
});

// A tag added after the pilot: the pilot form is gone, but the API still
// refuses to publish or start a round, so the rounds view says so too.
for (const [label, round, control] of [
  ['publish its draft', { prolific_study_status: 'UNPUBLISHED' }, 'publish-round-0'],
  ['start a new round', { prolific_study_status: 'AWAITING_REVIEW' }, 'launch-round-button'],
] as const) {
  test(`a testing preview past its pilot cannot ${label}`, async ({ page }) => {
    const fix = 'Testing preview only: this experiment is tagged preview-testing.';
    const state = createMockState();
    state.experiments = [
      buildExperiment(state, {
        id: 1,
        name: 'Passages fall25 control-TESTONLY',
        tags: ['preview-testing'],
        launch_ready: false,
        launch_blockers: ['testing preview'],
        launch_blocker_fixes: [fix],
        launch_blocker_summary: 'this experiment is a testing preview',
      }),
    ];
    state.nextExperimentId = 2;
    state.uploads[1] = [];
    state.rounds[1] = [buildRound(state, { round_number: 0, places_requested: 5, ...round })];
    state.recommendations[1] = {
      avg_time_per_question_seconds: 60,
      remaining_rating_actions: 10,
      total_hours_remaining: 1,
      recommended_places: 4,
      is_complete: false,
    };

    await installApiMocks(page, state);
    await page.goto('/admin/experiments/1');
    await page.getByTestId('tab-launch').click();

    const banner = page.getByTestId('testing-preview-rounds');
    await expect(banner).toContainText(
      "This experiment is a testing preview, so it can't publish a draft or start a new round.",
    );
    await expect(banner).toContainText(fix);
    await expect(page.getByTestId(control)).toBeDisabled();
  });
}

test('a ready experiment past its pilot shows no testing-preview banner', async ({ page }) => {
  const state = createMockState();
  state.experiments = [buildExperiment(state, { id: 1, name: 'Ready' })];
  state.nextExperimentId = 2;
  state.uploads[1] = [];
  state.rounds[1] = [buildRound(state, { round_number: 0, places_requested: 5 })];

  await installApiMocks(page, state);
  await page.goto('/admin/experiments/1');
  await page.getByTestId('tab-launch').click();

  await expect(page.getByTestId('publish-round-0')).toBeEnabled();
  await expect(page.getByTestId('testing-preview-rounds')).toHaveCount(0);
});

test('an experiment missing launch fields cannot start a pilot', async ({ page }) => {
  // Served by the API (status.py), one per blocker; the page renders them as given.
  const fixes = [
    'Questions: upload questions on the Questions tab.',
    'Rater instructions: set them under Instructions & settings.',
    'Internal study name: set it with the pencil by its title.',
    'Assistance model: PATCH assistance_params.assistance_models.<method>.',
  ];
  const state = createMockState();
  state.experiments = [
    buildExperiment(state, {
      id: 1,
      name: 'Unfinished Experiment',
      question_count: 0,
      launch_ready: false,
      launch_blockers: ['questions', 'rater instructions', 'internal study name', 'assistance model'],
      launch_blocker_fixes: fixes,
      launch_blocker_summary:
        'this experiment is missing questions, rater instructions, internal study name, assistance model',
    }),
  ];
  state.nextExperimentId = 2;
  state.uploads[1] = [];
  state.rounds[1] = [];

  await installApiMocks(page, state);
  await page.goto('/admin/experiments/1');
  await page.getByTestId('tab-launch').click();

  // The same list the API would reject the launch with, shown before the
  // admin fills in the whole form.
  const banner = page.getByTestId('launch-blockers');
  await expect(banner).toContainText(
    'missing questions, rater instructions, internal study name, assistance model.',
  );
  // Each fix as the API served it, with no copy of its own.
  for (const fix of fixes) {
    await expect(banner).toContainText(fix);
  }
  await expect(page.getByTestId('run-pilot-button')).toBeDisabled();
  // Ungrouped, so no dataset card to fill the form from.
  await expect(page.getByTestId('pilot-card-prefill')).toHaveCount(0);

  // The pencil the internal-name fix points to doesn't call it optional.
  await page.getByRole('button', { name: 'Edit internal name' }).click();
  await expect(page.getByLabel('Internal name', { exact: true })).toHaveAttribute(
    'placeholder',
    'Internal name (required to launch)',
  );
});


test("a pilot's time and reward can be saved to the dataset card", async ({ page }) => {
  const state = createMockState();
  state.datasets = [
    {
      id: 1,
      name: 'passages',
      waves: ['fall25'],
      created_at: '2026-03-09T00:00:00Z',
      external_study_name: 'Passage rating',
      internal_study_name: '{dataset} {wave} {method}',
      study_blurb: 'Rate short passages.',
      estimated_completion_time: 30,
      reward: null,
    },
  ];
  state.experiments = [
    buildExperiment(state, {
      id: 1,
      name: 'Piloted Experiment',
      question_count: 2,
      group_id: 1,
      group_name: 'passages fall25',
      group_dataset_id: 1,
      group_dataset_name: 'passages',
      wave: 'fall25',
    }),
  ];
  state.nextExperimentId = 2;
  state.uploads[1] = [];
  state.rounds[1] = [
    buildRound(state, {
      round_number: 0,
      prolific_study_status: 'AWAITING_REVIEW',
      places_requested: 5,
      estimated_completion_time: 20,
      // Per participant, in minor units: £9.00.
      reward: 900,
    }),
  ];
  state.recommendations[1] = {
    avg_time_per_question_seconds: 42,
    remaining_rating_actions: 300,
    total_hours_remaining: 3.5,
    recommended_places: 4,
    is_complete: false,
  };

  await installApiMocks(page, state, { currencyCode: 'GBP', currencySymbol: '£' });
  await page.goto('/admin/experiments/1');
  await page.getByTestId('tab-launch').click();

  const panel = page.getByTestId('save-to-card-panel');
  await expect(panel).toContainText('The pilot was set to 20 min and £9.00 per participant');
  await expect(page.getByTestId('card-readiness')).toHaveText(
    'Card incomplete: missing reward.',
  );

  // The card already has a different time: declining the confirm writes nothing.
  // Drop the suite's accept-everything handler so this test answers itself.
  page.removeAllListeners('dialog');
  page.once('dialog', async (dialog) => {
    expect(dialog.message()).toBe(
      "The passages card already has 30 min. Replace with the pilot's 20 min and £9.00?",
    );
    await dialog.dismiss();
  });
  await page.getByTestId('save-to-card-button').click();
  await expect(page.getByTestId('save-to-card-button')).toBeEnabled();
  expect(state.datasetPatches).toEqual([]);

  page.once('dialog', (dialog) => dialog.accept());
  await page.getByTestId('save-to-card-button').click();

  // Copied unconverted: minutes, and minor units per participant.
  await expect(page.getByTestId('card-readiness')).toHaveText(
    'Card complete: the pilot form fills in from it.',
  );
  expect(state.datasetPatches).toEqual([{ estimated_completion_time: 20, reward: 900 }]);
  await expect(page.getByTestId('save-to-card-button')).toHaveCount(0);
  await expect(panel).toContainText('The passages card carries the same.');
});

test('the launch tab hides panels with nothing to offer', async ({ page }) => {
  const state = createMockState();
  seedCardExperiment(state, { ...COMPLETE_CARD, estimated_completion_time: 20, reward: 900 });
  const pilot = buildRound(state, {
    round_number: 0,
    prolific_study_status: 'AWAITING_REVIEW',
    places_requested: 5,
    estimated_completion_time: 20,
    reward: 900,
  });
  state.rounds[1] = [pilot];
  state.recommendations[1] = {
    avg_time_per_question_seconds: 42,
    remaining_rating_actions: 300,
    total_hours_remaining: 3.5,
    recommended_places: 4,
    is_complete: false,
  };

  await installApiMocks(page, state, { currencyCode: 'GBP', currencySymbol: '£' });
  await page.goto('/admin/experiments/1');
  await page.getByTestId('tab-launch').click();

  // The card already carries the pilot's time and reward: nothing to save.
  await expect(page.getByTestId('launch-round-button')).toBeVisible();
  await expect(page.getByTestId('save-to-card-panel')).toHaveCount(0);

  // A round still open: no next round to recommend yet.
  state.rounds[1] = [pilot, buildRound(state, { round_number: 1, prolific_study_status: 'UNPUBLISHED' })];
  await page.reload();
  await page.getByTestId('tab-launch').click();
  await expect(page.getByTestId('publish-round-1')).toBeVisible();
  await expect(page.getByTestId('recommendation-panel')).toHaveCount(0);
});

test('an ungrouped experiment has no dataset card to save the pilot to', async ({ page }) => {
  const state = createMockState();
  state.experiments = [buildExperiment(state, { id: 1, name: 'Loose Experiment', question_count: 2 })];
  state.nextExperimentId = 2;
  state.uploads[1] = [];
  state.rounds[1] = [buildRound(state, { round_number: 0, prolific_study_status: 'AWAITING_REVIEW' })];
  state.recommendations[1] = {
    avg_time_per_question_seconds: 42,
    remaining_rating_actions: 300,
    total_hours_remaining: 3.5,
    recommended_places: 4,
    is_complete: false,
  };

  await installApiMocks(page, state);
  await page.goto('/admin/experiments/1');
  await page.getByTestId('tab-launch').click();

  await expect(page.getByTestId('recommendation-panel')).toBeVisible();
  await expect(page.getByTestId('save-to-card-panel')).toHaveCount(0);
});

const COMPLETE_CARD: Partial<DatasetRecord> = {
  external_study_name: 'Passage rating',
  internal_study_name: '{dataset} {wave} {method}',
  study_blurb: 'Rate short passages.',
  estimated_completion_time: 30,
  // Per participant, in minor units: £9.00.
  reward: 900,
};

// One grouped experiment with questions and no rounds, on a dataset carrying `card`.
function seedCardExperiment(
  state: MockState,
  card: Partial<DatasetRecord>,
  experiment: Record<string, unknown> = {},
) {
  state.datasets = [
    { id: 1, name: 'passages', waves: ['fall25'], created_at: '2026-03-09T00:00:00Z', ...card },
  ];
  state.experiments = [
    buildExperiment(state, {
      id: 1,
      name: 'Card Experiment',
      question_count: 2,
      group_id: 1,
      group_name: 'passages fall25',
      group_dataset_id: 1,
      group_dataset_name: 'passages',
      wave: 'fall25',
      ...experiment,
    }),
  ];
  state.nextExperimentId = 2;
  state.uploads[1] = [];
  state.rounds[1] = [];
  state.recommendations[1] = {
    avg_time_per_question_seconds: 0,
    remaining_rating_actions: 0,
    total_hours_remaining: 0,
    recommended_places: 0,
    is_complete: false,
  };
}

test("the pilot form starts from the dataset card and the dataset's other experiments", async ({
  page,
}) => {
  const state = createMockState();
  // Not the form's own default reward, so the card's is what shows.
  seedCardExperiment(state, { ...COMPLETE_CARD, reward: 1250 });
  // A sibling arm still in DRAFT, and an unfinished experiment on no dataset.
  state.experiments.push(
    buildExperiment(state, {
      id: 7,
      name: 'Passages top_n',
      group_id: 1,
      group_name: 'passages fall25',
      group_dataset_id: 1,
      group_dataset_name: 'passages',
      wave: 'fall25',
    }),
    buildExperiment(state, { id: 9, name: 'Unrelated draft' }),
  );

  await installApiMocks(page, state, { currencyCode: 'GBP', currencySymbol: '£' });
  await page.goto('/admin/experiments/1');
  await page.getByTestId('tab-launch').click();

  // A complete card shows as a summary; the pencil opens the form behind it.
  await expect(page.getByTestId('pilot-card-prefill')).toHaveText(
    "Filled in from the passages card, and set to exclude participants of the dataset's other " +
      'experiments. Use the pencil to change anything before creating the draft.',
  );
  const summary = page.getByTestId('pilot-summary');
  await expect(summary).toContainText('Rate short passages.');
  await expect(summary).toContainText('30 min');
  await expect(summary).toContainText('£12.50 per participant');
  await expect(summary).toContainText('Participants of Passages top_n');
  await expect(page.getByTestId('pilot-description-input')).toHaveCount(0);
  await page.getByRole('button', { name: 'Edit pilot settings' }).click();
  await expect(summary).toHaveCount(0);

  await expect(page.getByTestId('pilot-card-prefill')).toContainText(
    'Edit anything before creating the draft.',
  );
  await expect(page.getByTestId('pilot-description-input')).toHaveValue('Rate short passages.');
  await expect(page.getByTestId('pilot-description-source')).toHaveText(
    "Filled in from the passages card's Prolific listing description.",
  );
  await expect(page.getByTestId('pilot-estimated-completion-time-input')).toHaveValue('30');
  await expect(page.getByTestId('pilot-reward-input')).toHaveValue('12.50');

  // The sibling starts selected though it isn't finished, and can be taken off
  // and put back. The unrelated draft can't be picked at all.
  const sibling = page.getByTestId('pilot-exclusion-option-7');
  await expect(sibling).toBeChecked();
  await expect(page.getByText("Can't re-add until finished")).toHaveCount(0);
  await expect(page.getByTestId('pilot-exclusion-option-9')).toHaveCount(0);
  await sibling.uncheck();
  await sibling.check();

  await page.getByTestId('run-pilot-button').click();
  await expect(page.getByTestId('study-rounds-list')).toBeVisible();
  expect(state.pilotPayloads).toHaveLength(1);
  expect(state.pilotPayloads[0]).toMatchObject({
    description: 'Rate short passages.',
    estimated_completion_time: 30,
    reward: 1250,
    pilot_places: 5,
    excluded_experiment_ids: [7],
  });
});

test('a complete dataset card creates the pilot draft straight from the summary', async ({
  page,
}) => {
  const state = createMockState();
  seedCardExperiment(state, { ...COMPLETE_CARD, reward: 1250 });

  await installApiMocks(page, state, { currencyCode: 'GBP', currencySymbol: '£' });
  await page.goto('/admin/experiments/1');
  await page.getByTestId('tab-launch').click();

  await expect(page.getByTestId('pilot-summary')).toContainText(
    'Nobody: the dataset has no other experiments',
  );
  await page.getByTestId('run-pilot-button').click();
  await expect(page.getByTestId('study-rounds-list')).toBeVisible();
  expect(state.pilotPayloads[0]).toMatchObject({
    description: 'Rate short passages.',
    estimated_completion_time: 30,
    reward: 1250,
    pilot_places: 5,
    excluded_experiment_ids: [],
  });
});

test('the summary takes the card reward when the workspace currency is unknown', async ({
  page,
}) => {
  const state = createMockState();
  seedCardExperiment(state, { ...COMPLETE_CARD, reward: 1250 });

  await installApiMocks(page, state);
  await page.goto('/admin/experiments/1');
  await page.getByTestId('tab-launch').click();

  await expect(page.getByTestId('pilot-summary')).toContainText('12.50 per participant');
  await page.getByTestId('run-pilot-button').click();
  await expect(page.getByTestId('study-rounds-list')).toBeVisible();
  expect(state.pilotPayloads[0]).toMatchObject({ reward: 1250 });
});

test('a reward typed before the card loads is kept', async ({ page }) => {
  const state = createMockState();
  seedCardExperiment(state, { ...COMPLETE_CARD, reward: 1250 });

  await installApiMocks(page, state, { currencyCode: 'GBP', currencySymbol: '£' });
  // Hold the card back until the reward has been typed.
  let releaseCard = () => {};
  const cardHeld = new Promise<void>((resolve) => {
    releaseCard = resolve;
  });
  await page.route('**/api/admin/datasets/1', async (route) => {
    await cardHeld;
    await route.fallback();
  });
  await page.goto('/admin/experiments/1');
  await page.getByTestId('tab-launch').click();

  await page.getByTestId('pilot-reward-input').fill('7.00');
  releaseCard();

  await expect(page.getByTestId('pilot-card-prefill')).toBeVisible();
  await expect(page.getByTestId('pilot-estimated-completion-time-input')).toHaveValue('30');
  await expect(page.getByTestId('pilot-reward-input')).toHaveValue('7.00');
});

test('an incomplete dataset card fills in what it has and names what it lacks', async ({ page }) => {
  const state = createMockState();
  seedCardExperiment(state, { ...COMPLETE_CARD, estimated_completion_time: null, reward: null });

  await installApiMocks(page, state, { currencyCode: 'GBP', currencySymbol: '£' });
  await page.goto('/admin/experiments/1');
  await page.getByTestId('tab-launch').click();

  await expect(page.getByTestId('pilot-card-prefill')).toContainText(
    'The card has no estimated completion time or reward yet, so check those.',
  );
  await expect(page.getByTestId('pilot-description-input')).toHaveValue('Rate short passages.');
  // The form's own defaults stand in for what the card lacks.
  await expect(page.getByTestId('pilot-estimated-completion-time-input')).toHaveValue('60');
  await expect(page.getByTestId('pilot-reward-input')).toHaveValue('9.00');
  await expect(page.getByTestId('run-pilot-button')).toBeEnabled();
});

test('the dataset card editor saves what changed and shows whether the card is complete', async ({
  page,
}) => {
  const state = createMockState();
  seedCardExperiment(state, {
    external_study_name: 'Passage rating',
    internal_study_name: null,
    study_blurb: null,
    estimated_completion_time: 30,
    reward: 900,
    num_ratings_per_question: 3,
  });

  await installApiMocks(page, state, { currencyCode: 'GBP', currencySymbol: '£' });
  await page.goto('/admin');

  await expect(page.getByTestId('group-card-edit-1')).toHaveText('passages card · incomplete');
  await page.getByTestId('group-card-edit-1').click();
  const editor = page.getByTestId('dataset-card-editor');
  await expect(editor.getByTestId('card-complete')).toHaveText(
    'Card incomplete: missing internal study name, Prolific listing description.',
  );
  // Minor units per participant, entered as the pilot form's reward is.
  await expect(editor.getByTestId('card-reward-input')).toHaveValue('9.00');

  // An unknown placeholder is caught before anything is sent.
  await editor.getByTestId('card-internal-name-input').fill('{dataset} {waves}');
  await editor.getByTestId('card-save-button').click();
  await expect(editor.getByRole('alert')).toContainText('Unknown placeholder {waves}');
  expect(state.datasetPatches).toEqual([]);

  await editor.getByTestId('card-internal-name-input').fill('{dataset} {wave} {method}');
  await editor.getByTestId('card-blurb-input').fill('Rate short passages.');
  await editor.getByTestId('card-reward-input').fill('12.5');
  await editor.getByTestId('card-ratings-input').fill('');
  await editor.getByTestId('card-save-button').click();

  await expect(editor.getByTestId('card-complete')).toHaveText(
    'Card complete: the pilot form fills in from it.',
  );
  // Only what changed is sent, and a cleared field is an explicit null.
  expect(state.datasetPatches).toEqual([
    {
      internal_study_name: '{dataset} {wave} {method}',
      study_blurb: 'Rate short passages.',
      reward: 1250,
      num_ratings_per_question: null,
    },
  ]);
  await expect(editor.getByTestId('card-reward-input')).toHaveValue('12.50');

  await editor.getByRole('button', { name: 'Close' }).click();
  await expect(page.getByTestId('group-card-edit-1')).toHaveText('passages card · complete');
});

test('the card editor sends the other card fields and tells no screeners from defaults', async ({
  page,
}) => {
  const state = createMockState();
  seedCardExperiment(state, COMPLETE_CARD);

  await installApiMocks(page, state, { currencyCode: 'GBP', currencySymbol: '£' });
  await page.goto('/admin');
  await page.getByTestId('group-card-edit-1').click();
  const editor = page.getByTestId('dataset-card-editor');

  // The public name takes no placeholders.
  await editor.getByTestId('card-external-name-input').fill('{dataset} passages');
  await editor.getByTestId('card-save-button').click();
  await expect(editor.getByRole('alert')).toContainText(
    'Remove {dataset} from external study name: raters see it, so it takes no placeholders.',
  );
  expect(state.datasetPatches).toEqual([]);

  // Unset screeners show the launch defaults; unticking them all declares none.
  await expect(editor).toContainText('Not set: launches use these defaults.');
  for (const screener of ['ai_taskers', 'fact_checkers', 'approval_rate']) {
    await editor.getByTestId(`card-screener-${screener}`).uncheck();
  }
  // A hyphenated word isn't a round suffix; the server refuses a real one.
  await editor.getByTestId('card-external-name-input').fill('Co-pilot evaluation');
  await editor.getByTestId('card-time-input').fill('25');
  await editor.getByTestId('card-study-label-select').selectOption('survey');
  await editor.getByTestId('card-save-button').click();
  await expect.poll(() => state.datasetPatches.length).toBe(1);
  expect(state.datasetPatches[0]).toEqual({
    external_study_name: 'Co-pilot evaluation',
    estimated_completion_time: 25,
    study_label: 'survey',
    screeners: [],
  });

  // "Use defaults" and "Not set" clear back to null.
  await editor.getByRole('button', { name: 'Use defaults' }).click();
  await editor.getByTestId('card-study-label-select').selectOption('');
  await editor.getByTestId('card-save-button').click();
  await expect.poll(() => state.datasetPatches.length).toBe(2);
  expect(state.datasetPatches[1]).toEqual({ study_label: null, screeners: null });
  await expect(editor).toContainText('Not set: launches use these defaults.');
  await expect(editor.getByTestId('card-screener-ai_taskers')).toBeChecked();
});

test('the card editor asks before discarding unsaved edits', async ({ page }) => {
  const state = createMockState();
  seedCardExperiment(state, COMPLETE_CARD);

  await installApiMocks(page, state);
  await page.goto('/admin');
  page.removeAllListeners('dialog');
  const prompts: string[] = [];
  page.on('dialog', async (dialog) => {
    prompts.push(dialog.message());
    await dialog.dismiss();
  });

  // Nothing edited: Escape closes without asking.
  await page.getByTestId('group-card-edit-1').click();
  const editor = page.getByTestId('dataset-card-editor');
  await expect(editor.getByTestId('card-blurb-input')).toHaveValue('Rate short passages.');
  await page.keyboard.press('Escape');
  await expect(editor).toHaveCount(0);

  // Escape, the overlay and Close each ask; dismissing keeps the edit.
  await page.getByTestId('group-card-edit-1').click();
  await editor.getByTestId('card-blurb-input').fill('Rate long passages.');
  await page.keyboard.press('Escape');
  await page.mouse.click(5, 5);
  await editor.getByRole('button', { name: 'Close' }).click();
  await expect.poll(() => prompts.length).toBe(3);
  expect(prompts).toEqual(Array(3).fill('Discard unsaved changes to the passages card?'));
  await expect(editor.getByTestId('card-blurb-input')).toHaveValue('Rate long passages.');

  page.removeAllListeners('dialog');
  page.once('dialog', (dialog) => dialog.accept());
  await editor.getByRole('button', { name: 'Close' }).click();
  await expect(editor).toHaveCount(0);
  expect(state.datasetPatches).toEqual([]);
});

test('the create form leaves names and the ratings target to the card unless typed over', async ({
  page,
}) => {
  const state = createMockState();
  seedCardExperiment(state, { ...COMPLETE_CARD, num_ratings_per_question: 5 });
  state.groups = [
    {
      id: 1,
      name: 'passages fall25',
      dataset_id: 1,
      dataset_name: 'passages',
      wave: 'fall25',
      experiment_count: 1,
      created_at: '2026-03-09T00:00:00Z',
    },
  ];

  await installApiMocks(page, state);
  await page.goto('/admin');
  await openCreatePanel(page);
  const name = page.getByTestId('experiment-name-input');
  const internalName = page.getByTestId('experiment-internal-name-input');
  const ratings = page.getByTestId('ratings-per-question-input');
  // Ungrouped there's no card: the name is required and the target defaults to 3.
  await expect(name).toHaveAttribute('placeholder', 'e.g., Factuality Evaluation');
  await expect(name).toHaveAttribute('required', '');
  await expect(ratings).toHaveAttribute('placeholder', '3');
  // The launch gate needs an internal name; only a card template can fill a blank.
  const internalLabel = page.locator('label[for="experiment-internal-name"]');
  await expect(internalLabel).toHaveText('Internal name (required to launch)');

  await page.getByTestId('group-picker').click();
  await page.getByTestId('group-option-1').click();
  await expect(name).toHaveAttribute('placeholder', 'Passage rating');
  await expect(name).not.toHaveAttribute('required');
  await expect(internalName).toHaveAttribute('placeholder', '{dataset} {wave} {method}');
  await expect(internalLabel).toHaveText('Internal name (optional)');
  await expect(ratings).toHaveAttribute('placeholder', '5');
  await expect(
    page.getByText('Shown to raters on Prolific. From the dataset card unless you type one.'),
  ).toBeVisible();

  // Untouched, they're sent blank, so the backend fills them from the card.
  await page.getByRole('button', { name: 'Create Experiment' }).click();
  await expect(page.getByRole('heading', { name: 'Passage rating' })).toBeVisible();
  expect(state.experimentCreates).toHaveLength(1);
  expect(state.experimentCreates[0]).toMatchObject({ name: '', internal_name: '', group_id: 1 });
  expect(state.experimentCreates[0]).not.toHaveProperty('num_ratings_per_question');

  // Typed values win.
  await page.goto('/admin');
  await openCreatePanel(page);
  await page.getByTestId('group-picker').click();
  await page.getByTestId('group-option-1').click();
  await name.fill('Long passage rating');
  await ratings.fill('2');
  await page.getByRole('button', { name: 'Create Experiment' }).click();
  await expect(page.getByRole('heading', { name: 'Long passage rating' })).toBeVisible();
  expect(state.experimentCreates[1]).toMatchObject({
    name: 'Long passage rating',
    num_ratings_per_question: 2,
    group_id: 1,
  });
});

// ── Rater terms: study flags, consent, debrief ───────────────────────────

test('a deception study ends on the debrief and never auto-redirects', async ({ page }) => {
  const state = createMockState();
  state.experiments = [
    buildExperiment(state, {
      id: 1,
      name: 'Deception Experiment',
      question_count: 1,
      study_flags: ['deception'],
      prolific_completion_url: 'https://app.prolific.com/submissions/complete?cc=DEC1234',
    }),
  ];
  state.nextExperimentId = 2;
  state.sessionsByExperimentId[1] = {
    rater_id: 901,
    session_start: '2026-03-09T00:05:00Z',
    session_end_time: '2099-03-09T01:05:00Z',
    experiment_name: 'Deception Experiment',
    completion_url: 'https://app.prolific.com/submissions/complete?cc=DEC1234',
    rater_session_token: 'token-deception',
    consent_statement_markdown: '## Purpose of the study\n\nMock consent.\n\n',
    debrief_markdown: '## Thank you\n\nSome of what you were told was not accurate.\n\n',
  };
  state.questionsBySessionToken['token-deception'] = {
    id: 801,
    question_id: 'dec-q',
    question_text: 'Is this claim true?',
    options: 'Yes|No',
    question_type: 'MC',
    is_markdown: false,
  };

  await installApiMocks(page, state);
  await page.goto(RATER_URL);
  await agreeToConsent(page);

  await expect(page.getByText('Is this claim true?')).toBeVisible();
  // No more questions after this one, so the session completes on submit.
  state.questionsBySessionToken['token-deception'] = {} as RaterQuestionRecord;
  await page.getByRole('button', { name: 'Yes', exact: true }).click();
  await page.getByRole('button', { name: 'Moderately confident' }).click();
  await page.getByRole('button', { name: /submit/i }).click();

  // Skipping the optional feedback sends nothing and moves straight on.
  await page.getByTestId('feedback-skip').click();
  expect(state.submittedFeedback).toEqual([]);

  const debrief = page.getByTestId('debrief-screen');
  await expect(debrief).toBeVisible();
  await expect(debrief).toContainText('was not accurate');
  await expect(page.getByTestId('debrief-continue')).toHaveAttribute(
    'href',
    'https://app.prolific.com/submissions/complete?cc=DEC1234',
  );
  // The ordinary completion card redirects after 3 seconds; the debrief must not.
  await page.waitForTimeout(3500);
  await expect(page).toHaveURL(/\/rate\?/);
  await expect(debrief).toBeVisible();
});

test('a sensitive study shows the warning in its consent and ends normally', async ({ page }) => {
  const state = createMockState();
  state.experiments = [
    buildExperiment(state, {
      id: 1,
      name: 'Sensitive Experiment',
      question_count: 1,
      study_flags: ['sensitive'],
      content_warning_details: 'Some passages describe violence.',
    }),
  ];
  state.nextExperimentId = 2;
  state.sessionsByExperimentId[1] = {
    rater_id: 902,
    session_start: '2026-03-09T00:05:00Z',
    session_end_time: '2099-03-09T01:05:00Z',
    experiment_name: 'Sensitive Experiment',
    completion_url: null,
    rater_session_token: 'token-sensitive',
    consent_statement_markdown:
      '## Content warning\n\nSome passages describe violence.\n\nMock consent. Read the [privacy notice](https://example.org/privacy).\n\n',
    debrief_markdown: null,
  };
  state.questionsBySessionToken['token-sensitive'] = {
    id: 802,
    question_id: 'sens-q',
    question_text: 'Is this passage disturbing?',
    options: 'Yes|No',
    question_type: 'MC',
    is_markdown: false,
  };

  await installApiMocks(page, state);
  await page.goto(RATER_URL);

  // The warning is part of the consent text itself.
  await expect(page.getByTestId('consent-screen')).toContainText('Some passages describe violence.');
  // The statement is rendered Markdown: a heading, and a link that opens in
  // a new tab so the rater does not leave the study.
  await expect(page.getByRole('heading', { name: 'Content warning' })).toBeVisible();
  const notice = page.getByRole('link', { name: 'privacy notice' });
  await expect(notice).toHaveAttribute('href', 'https://example.org/privacy');
  await expect(notice).toHaveAttribute('target', '_blank');
  await agreeToConsent(page);
  await expect(page.getByText('Is this passage disturbing?')).toBeVisible();
  state.questionsBySessionToken['token-sensitive'] = {} as RaterQuestionRecord;
  await page.getByRole('button', { name: 'Yes', exact: true }).click();
  await page.getByRole('button', { name: 'Moderately confident' }).click();
  await page.getByRole('button', { name: /submit/i }).click();
  // No debrief for a content warning alone: the ordinary completion card.
  await expect(page.getByTestId('debrief-screen')).toHaveCount(0);
});

function seedSettingsExperiment(state: MockState, overrides: Partial<ExperimentRecord> = {}) {
  state.experiments = [
    buildExperiment(state, { id: 1, name: 'Settings Experiment', question_count: 2, ...overrides }),
  ];
  state.nextExperimentId = 2;
  state.uploads[1] = [];
  state.rounds[1] = [];
  state.recommendations[1] = {
    avg_time_per_question_seconds: 0,
    remaining_rating_actions: 0,
    total_hours_remaining: 0,
    recommended_places: 0,
    is_complete: false,
  };
}

test('one Save on the settings step covers text, switches and consent together', async ({ page }) => {
  const state = createMockState();
  seedSettingsExperiment(state);
  await installApiMocks(page, state);
  await page.goto('/admin/experiments/1');
  await page.getByTestId('tab-instructions').click();

  await expect(page.getByTestId('settings-status')).toHaveText('All changes saved');
  await expect(page.getByRole('button', { name: /^Save/ })).toHaveCount(1);

  // The rule quotes the sentence raters will read, and it follows the switch.
  const quoted = page.getByTestId('outside-tools-preview');
  await expect(quoted).toContainText('use them however you like');
  await page.getByTestId('meta-forbid_outside_tools').click();
  await expect(quoted).toContainText('strictly forbidden. Do not use web search');
  await expect(quoted).not.toContainText('built into this study');
  await page.locator('#meta-description').fill('Rate each passage.');
  await page.getByTestId('ethics-flag-deception').check();

  // Each section's heading sums up what it holds.
  await expect(page.getByTestId('settings-summary-rules')).toHaveText(
    'Internet and AI tools forbidden · Copy and paste blocked',
  );
  await expect(page.getByTestId('settings-summary-intro')).toHaveText('3 words');
  await expect(page.getByTestId('settings-summary-consent')).toContainText('Deception');
  await expect(page.getByTestId('settings-status')).toHaveText('Unsaved changes');

  await page.getByTestId('settings-save').click();
  await expect(page.getByTestId('settings-status')).toHaveText('All changes saved');
  expect(state.experimentPatches).toHaveLength(1);
  expect(state.experimentPatches[0]).toMatchObject({
    description: 'Rate each passage.',
    forbid_outside_tools: true,
    is_markdown: false,
    study_flags: ['deception'],
  });
});

test('leaving the settings step with unsaved changes asks first', async ({ page }) => {
  const state = createMockState();
  seedSettingsExperiment(state);
  await installApiMocks(page, state);
  await page.goto('/admin/experiments/1');
  await page.getByTestId('tab-instructions').click();

  // Nothing changed: Continue goes straight on.
  await page.getByRole('button', { name: 'Continue: Rater assistance →' }).click();
  await expect(page.getByRole('dialog')).toHaveCount(0);
  await page.getByTestId('tab-instructions').click();

  await page.locator('#meta-description').fill('Unsaved text');
  await page.getByRole('button', { name: 'Continue: Rater assistance →' }).click();
  const dialog = page.getByRole('dialog', { name: 'Leave without saving?' });
  await expect(dialog).toBeVisible();
  await expect(dialog.getByRole('button', { name: 'Keep editing' })).toBeFocused();

  // Keep editing: still on the step, the edit intact.
  await dialog.getByRole('button', { name: 'Keep editing' }).click();
  await expect(page.locator('#meta-description')).toHaveValue('Unsaved text');

  // The step tabs are guarded the same way; confirming discards the edit.
  await page.getByTestId('tab-questions').click();
  await page.getByRole('dialog').getByRole('button', { name: 'Continue without saving' }).click();
  await expect(page.locator('#meta-description')).toHaveCount(0);
  expect(state.experimentPatches).toHaveLength(0);
  await page.getByTestId('tab-instructions').click();
  await expect(page.locator('#meta-description')).toHaveValue('');
  await expect(page.getByTestId('settings-status')).toHaveText('All changes saved');
});

test('the settings step collapses sections and fits a phone', async ({ page }) => {
  const state = createMockState();
  seedSettingsExperiment(state, { assistance_method: 'top_n' });
  await installApiMocks(page, state);
  await page.goto('/admin/experiments/1');
  await page.getByTestId('tab-instructions').click();

  // An assisted study's ban exempts the assistance it provides.
  await page.getByTestId('meta-forbid_outside_tools').click();
  await expect(page.getByTestId('outside-tools-preview')).toContainText('built into this study');

  const framing = page.getByTestId('settings-section-framing');
  await framing.getByRole('button', { name: /Question framing/ }).click();
  await expect(page.locator('#meta-human_prompt_prefix')).toBeHidden();
  await framing.getByRole('button', { name: /Question framing/ }).click();
  await expect(page.locator('#meta-human_prompt_prefix')).toBeVisible();

  await page.setViewportSize({ width: 390, height: 800 });
  // Nothing overflows sideways and the prefix and suffix stack.
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  const prefix = await page.locator('#meta-human_prompt_prefix').boundingBox();
  const suffix = await page.locator('#meta-human_prompt_suffix').boundingBox();
  expect(suffix!.y).toBeGreaterThan(prefix!.y + prefix!.height);
  await expect(page.getByTestId('settings-save')).toBeInViewport();
});

test('the consent section saves the flags and details, and previews the statements', async ({
  page,
}) => {
  const state = createMockState();
  state.experiments = [buildExperiment(state, { id: 1, name: 'Ethics Experiment', question_count: 2 })];
  state.nextExperimentId = 2;
  state.uploads[1] = [];
  state.rounds[1] = [];
  state.recommendations[1] = {
    avg_time_per_question_seconds: 0,
    remaining_rating_actions: 0,
    total_hours_remaining: 0,
    recommended_places: 0,
    is_complete: false,
  };

  await installApiMocks(page, state);
  await page.goto('/admin/experiments/1');
  await page.getByTestId('tab-instructions').click();

  // Unflagged: standard consent, no details field, no debrief preview.
  await expect(page.getByTestId('ethics-documents')).toContainText('standard consent v1');
  await expect(page.getByTestId('ethics-details')).toHaveCount(0);
  await expect(page.getByTestId('ethics-preview-debrief')).toHaveCount(0);

  // Sensitive switches to the warned consent and requires details before saving.
  await page.getByTestId('ethics-flag-sensitive').check();
  await expect(page.getByTestId('ethics-documents')).toContainText('warned consent v1');
  await expect(page.getByTestId('settings-save')).toBeDisabled();
  await expect(page.getByTestId('settings-status')).toContainText('Content warning details are required');
  await page.getByTestId('ethics-details').fill('Some passages describe violence.');
  // Deception adds the debrief on top.
  await page.getByTestId('ethics-flag-deception').check();
  await expect(page.getByTestId('ethics-documents')).toContainText('debrief v1');

  // Previewing before saving shows the selection, not the saved experiment.
  await page.getByTestId('ethics-preview-consent').click();
  const unsaved = page.getByTestId('ethics-preview-dialog');
  await expect(unsaved).toContainText('warned v1');
  await expect(unsaved).toContainText('Some passages describe violence.');
  await unsaved.getByRole('button', { name: 'Close' }).click();
  expect(state.experimentPatches).toHaveLength(0);
  await page.getByTestId('settings-save').click();

  await expect(page.getByText('Settings saved.')).toBeVisible();
  expect(state.experimentPatches).toHaveLength(1);
  expect(state.experimentPatches[0]).toMatchObject({
    study_flags: ['sensitive', 'deception'],
    content_warning_details: 'Some passages describe violence.',
  });

  await page.getByTestId('ethics-preview-debrief').click();
  const dialog = page.getByTestId('ethics-preview-dialog');
  await expect(dialog).toContainText('Preview debrief');
  await dialog.getByRole('button', { name: 'Close' }).click();

  // Clearing the flags clears the details with them, so stale text never
  // rides along into the warned consent of a duplicate.
  await page.getByTestId('ethics-flag-sensitive').uncheck();
  await page.getByTestId('ethics-flag-deception').uncheck();
  await expect(page.getByTestId('ethics-details')).toHaveCount(0);
  // An empty unsaved selection previews as such, not as the saved flags.
  await page.getByTestId('ethics-preview-consent').click();
  const cleared = page.getByTestId('ethics-preview-dialog');
  await expect(cleared).toContainText('standard v1');
  await expect(cleared).not.toContainText('Some passages describe violence.');
  await cleared.getByRole('button', { name: 'Close' }).click();
  await page.getByTestId('settings-save').click();
  await expect.poll(() => state.experimentPatches.length).toBe(2);
  expect(state.experimentPatches[1]).toMatchObject({ study_flags: [], content_warning_details: '' });
});

test('the docs contents list follows the section scrolled to', async ({ page }) => {
  const state = createMockState();
  await installApiMocks(page, state);
  await page.goto('/admin/docs');

  const toc = page.getByRole('navigation', { name: 'On this page' });
  // Two scrolls in a row: the second only registers if the headings the
  // scroll-spy observes survive the re-render the first one causes.
  for (const id of ['2-upload-questions', '4-pilot-on-prolific']) {
    await page.evaluate((target) => document.getElementById(target)?.scrollIntoView(), id);
    await expect(toc.locator(`a[href="#${id}"]`)).toHaveAttribute('aria-current', 'true');
  }
});

test('on a phone the docs contents open from a bar and close after a jump', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const state = createMockState();
  await installApiMocks(page, state);
  await page.goto('/admin/docs');

  const toggle = page.getByRole('button', { name: /On this page/ });
  await toggle.click();
  const menu = page.locator('#docs-toc-sm-menu');
  await expect(menu).toBeVisible();
  await menu.getByRole('link', { name: '4. Pilot on Prolific' }).click();
  await expect(menu).toHaveCount(0);
  await expect(toggle).toContainText('4. Pilot on Prolific');
  await expect(page.locator('[id="4-pilot-on-prolific"]')).toBeInViewport();
});

test('a long dataset name never widens the experiments list on a phone', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const state = createMockState();
  const name = 'Multidimensional Difference Awareness';
  seedCardExperiment(state, { name }, { group_dataset_name: name });
  await installApiMocks(page, state);
  await page.goto('/admin');

  // The name truncates; the card status stays readable.
  await expect(page.getByTestId('group-card-edit-1')).toContainText('incomplete');
  const widths = await page.evaluate(() => ({
    scroll: document.documentElement.scrollWidth,
    viewport: document.documentElement.clientWidth,
  }));
  expect(widths.scroll).toBeLessThanOrEqual(widths.viewport);

  // The create panel fills the screen with its submit button in reach.
  await openCreatePanel(page);
  const box = await page.getByTestId('create-drawer').boundingBox();
  expect(box).toMatchObject({ x: 0, width: 390 });
  await expect(page.getByRole('button', { name: 'Create experiment' })).toBeInViewport();
});

test('on a phone the header menus open above the sticky section tabs', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const state = createMockState();
  seedCardExperiment(state, {});
  await installApiMocks(page, state);
  await page.goto('/admin/experiments/1');

  // Both menus open over the tab row just below them; a click on an item must
  // land on the item, not on a tab painted over it.
  for (const menu of ['export-menu', 'more-menu']) {
    await page.getByTestId(menu).locator('summary').click();
    const itemOnTop = await page.evaluate((testId) => {
      const item = document.querySelector(`[data-testid="${testId}"] .xd-menu-item`)!;
      const r = item.getBoundingClientRect();
      return item.contains(document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2));
    }, menu);
    expect(itemOnTop).toBe(true);
    await page.keyboard.press('Escape');
  }
});

test('a question with image content renders its blocks in order and fetches the image', async ({
  page,
}) => {
  const state = createMockState();
  seedRaterWithQuestion(state, {
    id: 507,
    question_text: 'Screen after step 1:\n\nShould the next action be allowed?',
    options: 'allow|deny',
    question_type: 'MC',
    is_markdown: false,
    content: [
      { type: 'text', text: 'Screen after step 1:' },
      { type: 'image', url: MEDIA_URL, mime_type: 'image/png' },
      { type: 'text', text: 'Should the next action be allowed?' },
    ],
  });

  await installApiMocks(page, state);
  await page.goto(RATER_URL);
  await agreeToConsent(page);

  await expect(page.getByText('Screen after step 1:')).toBeVisible();
  await expect(page.getByText('Should the next action be allowed?')).toBeVisible();
  // Blocks replace the text form; it is not rendered a second time.
  await expect(page.getByText('Screen after step 1:')).toHaveCount(1);

  const image = page.getByRole('img', { name: 'Question image 1' });
  await expect(image).toBeVisible();
  // The API path the backend handed out is what the browser fetched, with
  // its token intact, and the bytes decoded.
  await expect.poll(() => state.mediaRequests).toContain(MEDIA_URL);
  await expect
    .poll(() => image.evaluate((element) => (element as HTMLImageElement).naturalWidth))
    .toBe(1);
  // Full size opens in a new tab rather than navigating away from the question.
  await expect(page.getByRole('link', { name: 'Question image 1' })).toHaveAttribute(
    'target',
    '_blank',
  );
  await expect(page.getByRole('button', { name: 'allow' })).toBeVisible();
});

test('the dashboard loads experiments past the first page, so search and total spend cover them', async ({
  page,
}) => {
  const state = createMockState();
  // The list is newest first, so the oldest experiment sits past row 100.
  state.experiments = [
    ...Array.from({ length: 100 }, (_, index) =>
      buildExperiment(state, { name: `Recent draft ${index + 1}` }),
    ),
    buildExperiment(state, { name: 'Spring collection', status: 'FINISHED', spend_minor_units: 1250 }),
  ];

  await installApiMocks(page, state);
  await page.goto('/admin');

  await expect(page.getByText('Total spent')).toContainText('12.50');
  await page.getByPlaceholder('Search experiments, groups, datasets…').fill('Spring collection');
  await expect(page.getByText('Spring collection')).toBeVisible();
});

// ── Pilot check (docs/pilot-check.md) ─────────────────────────────────────

function pilotCheckExperiment(state: MockState, pilot_check: PilotCheckSummaryRecord) {
  state.experiments = [
    buildExperiment(state, {
      id: 1,
      name: 'Checked Experiment',
      question_count: 2,
      pilot_check,
    }),
  ];
  state.nextExperimentId = 2;
  state.uploads[1] = [];
  state.rounds[1] = [];
  state.recommendations[1] = {
    avg_time_per_question_seconds: 0,
    remaining_rating_actions: 0,
    total_hours_remaining: 0,
    recommended_places: 0,
    is_complete: false,
  };
}

async function fillPilotForm(page: Page) {
  await page.getByTestId('pilot-description-input').fill('Pilot description');
  await page.getByTestId('pilot-estimated-completion-time-input').fill('30');
  await page.getByTestId('pilot-reward-input').fill('900');
  await page.getByTestId('pilot-places-input').fill('5');
}

test('the launch tab nags about an unrun pilot check and shows a run as it lands', async ({ page }) => {
  const state = createMockState();
  pilotCheckExperiment(state, PILOT_CHECK_NOT_RUN);
  await installApiMocks(page, state);
  await page.goto('/admin/experiments/1');

  // The overview says so too, and sends the admin to the Launch tab.
  const overview = page.getByTestId('overview-pilot-check');
  await expect(overview).toContainText('The pilot check has not been run.');
  await overview.getByRole('button', { name: 'Run the pilot check' }).click();

  const card = page.getByTestId('pilot-check-card');
  await expect(card.getByTestId('pilot-check-state')).toHaveText('Not run');
  // The card starts collapsed to its title, state and reason; the title opens it.
  const toggle = card.getByTestId('pilot-check-toggle');
  await expect(toggle).toContainText('The pilot check has not been run.');
  await expect(card.getByTestId('run-pilot-check-button')).toHaveCount(0);
  await toggle.click();
  await expect(card.getByTestId('pilot-check-banner')).toContainText(
    'Launching will ask you to acknowledge this.',
  );
  await expect(card.getByTestId('run-pilot-check-button')).toHaveText('Run check');

  await card.getByTestId('run-pilot-check-button').click();
  await expect.poll(() => state.pilotCheckRequests).toEqual([1]);

  // While it runs, the stepper lights the stages done so far, pulses the
  // current one and shows its progress line.
  const stepper = card.getByTestId('pilot-check-stepper');
  await expect(stepper.getByTestId('pilot-check-step-sampling')).toHaveAttribute('data-status', 'done');
  await expect(stepper.getByTestId('pilot-check-step-assistance')).toHaveAttribute('data-status', 'active');
  await expect(stepper.getByTestId('pilot-check-stage-detail')).toHaveText('3 of 15 questions probed');
  await expect(stepper.getByTestId('pilot-check-step-question_coherent')).toHaveAttribute(
    'data-status',
    'pending',
  );

  // The mock's run lands on the next poll, with its findings grouped by check
  // and the question-level one linking into the participant preview. The
  // stepper follows the card's own poll, so wait on it before the pill, which
  // the mock flips as soon as the run is requested.
  await expect(stepper.getByTestId('pilot-check-step-done')).toHaveAttribute('data-status', 'done', {
    timeout: 10_000,
  });
  await expect(card.getByTestId('pilot-check-state')).toHaveText('Warnings');
  await expect(stepper.getByTestId('pilot-check-stage-detail')).toHaveCount(0);
  const findings = card.getByTestId('pilot-check-findings');
  await expect(findings).toContainText('Question rendering');
  await expect(findings).toContainText('The options contain duplicates.');
  await expect(findings).toContainText('Yes|Yes');
  await expect(findings.getByRole('link', { name: 'Open question 12 in preview' })).toHaveAttribute(
    'href',
    /\/rate\?.*experiment_id=1.*question_id=12/,
  );
  await expect(card.getByTestId('pilot-check-banner')).toContainText('1 warning');
  await expect(card.getByTestId('pilot-check-banner')).toContainText('by dev@local');
  await expect(card.getByTestId('run-pilot-check-button')).toHaveText('Re-run check');
});

test('a run that started on its own and landed before the Launch tab opened settles the card', async ({ page }) => {
  // An upload or an edit starts a run (docs/pilot-check.md); the page hears
  // of it through its summary and still says running once the run has
  // landed. The card finds the landed run on its first fetch and has the
  // page refresh, rather than showing the result under a running pill.
  const state = createMockState();
  pilotCheckExperiment(state, {
    state: 'running',
    run_id: 1,
    created_at: '2026-03-09T00:03:00Z',
    finished_at: null,
    counts: { error: 0, warning: 0, info: 0 },
    needs_acknowledgement: true,
    reason: 'The pilot check is still running.',
  });
  state.pilotCheckRuns[1] = buildPilotCheckRun(1, { status: 'warnings' });
  await installApiMocks(page, state);
  await page.goto('/admin/experiments/1');
  await expect(page.getByTestId('overview-pilot-check')).toContainText('still running');

  // The run lands server-side while the admin is on another tab.
  state.experiments[0].pilot_check = {
    state: 'warnings',
    run_id: 1,
    created_at: '2026-03-09T00:03:00Z',
    finished_at: '2026-03-09T00:04:00Z',
    counts: { error: 0, warning: 0, info: 1 },
    needs_acknowledgement: true,
    reason: 'The last pilot check found 0 error(s) and 0 warning(s).',
  };
  await page.getByTestId('tab-launch').click();
  const card = page.getByTestId('pilot-check-card');
  await expect(card.getByTestId('pilot-check-state')).toHaveText('Warnings');
  await card.getByTestId('pilot-check-toggle').click();
  await expect(card.getByTestId('run-pilot-check-button')).toHaveText('Re-run check');
  await expect(card.getByTestId('pilot-check-findings')).toContainText('Consent statement');
});

test('a run waiting for the pilot check worker shows as queued with nothing started', async ({ page }) => {
  const state = createMockState();
  pilotCheckExperiment(state, {
    state: 'running',
    run_id: 1,
    created_at: '2026-03-09T00:03:00Z',
    finished_at: null,
    counts: { error: 0, warning: 0, info: 0 },
    needs_acknowledgement: true,
    reason: 'The pilot check is queued and starts shortly.',
  });
  state.pilotCheckRuns[1] = buildPilotCheckRun(1, {
    status: 'queued',
    stage: null,
    finished_at: null,
    findings: [],
  });
  await installApiMocks(page, state);
  await page.goto('/admin/experiments/1');
  await page.getByTestId('tab-launch').click();

  const card = page.getByTestId('pilot-check-card');
  await expect(card.getByTestId('pilot-check-banner')).toContainText(
    'The pilot check is queued and starts shortly.',
  );
  const button = card.getByTestId('run-pilot-check-button');
  await expect(button).toHaveText('Queued…');
  await expect(button).toBeDisabled();
  const stepper = card.getByTestId('pilot-check-stepper');
  await expect(stepper.getByTestId('pilot-check-step-sampling')).toHaveAttribute('data-status', 'pending');
  await expect(stepper.getByTestId('pilot-check-step-done')).toHaveAttribute('data-status', 'pending');
  await expect(card.getByTestId('pilot-check-findings')).toHaveCount(0);
});

test('creating a pilot without a clean pilot check asks before launching anyway', async ({ page }) => {
  const state = createMockState();
  pilotCheckExperiment(state, PILOT_CHECK_NOT_RUN);
  await installApiMocks(page, state);
  await page.goto('/admin/experiments/1');
  await page.getByTestId('tab-launch').click();
  await fillPilotForm(page);
  await page.getByTestId('run-pilot-button').click();

  // The 409's own sentence; "run the check first" backs out without launching.
  const dialog = page.getByTestId('pilot-check-dialog');
  await expect(dialog).toContainText('Create the draft without a clean pilot check?');
  await expect(dialog).toContainText('The pilot check has not been run.');
  await dialog.getByRole('button', { name: 'Run the check first' }).click();
  await expect(dialog).toHaveCount(0);
  expect(state.launchAcknowledgements).toEqual([false]);
  expect(state.rounds[1]).toEqual([]);

  // Trying again and launching anyway sends a second request carrying the
  // acknowledgement.
  await page.getByTestId('run-pilot-button').click();
  await dialog.getByRole('button', { name: 'Create draft anyway' }).click();
  await expect(page.getByText('Pilot Round', { exact: true })).toBeVisible();
  expect(state.launchAcknowledgements).toEqual([false, false, true]);
  expect(state.rounds[1]).toHaveLength(1);
});
