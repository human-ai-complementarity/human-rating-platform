import { useCallback, useEffect, useMemo, useState, type ReactNode } from 'react';
import { api } from '../api';
import type {
  ExperimentFeedback,
  ExperimentStatus,
  FeedbackResponse,
  FeedbackSummary,
  FeedbackTone,
} from '../types';
import StatusLabel from './StatusLabel';
import {
  BackLink,
  Banner,
  StatCell,
  ToggleSwitch,
  primaryButton,
  secondaryButton,
} from './experiment-detail/ui';


interface FeedbackProps {
  experimentId: number;
  experimentName: string;
  experimentStatus: ExperimentStatus;
  onBack: () => void;
}

type Sort = 'newest' | 'longest';

const PAGE_SIZE = 50;
const POLL_MS = 3000;

const TONE_COLOR: Record<FeedbackTone, string> = {
  negative: 'var(--warn)',
  positive: 'var(--accent)',
  neutral: 'var(--muted)',
};

const formatDate = (iso: string | null): string => (iso ? new Date(iso).toLocaleString() : '-');

const wordCount = (text: string): number => text.trim().split(/\s+/).filter(Boolean).length;

function median(values: number[]): number | null {
  if (values.length === 0) return null;
  const sorted = [...values].sort((a, b) => a - b);
  const mid = Math.floor(sorted.length / 2);
  return sorted.length % 2 ? sorted[mid] : Math.round((sorted[mid - 1] + sorted[mid]) / 2);
}

function SparkleIcon({ size = 17 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9z" />
      <path d="M19 16l.8 2.2L22 19l-2.2.8L19 22l-.8-2.2L16 19l2.2-.8z" />
    </svg>
  );
}

function RefreshIcon() {
  return (
    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M20 11a8 8 0 1 0-2.3 5.7M20 4v7h-7" />
    </svg>
  );
}

function TimedOutPill() {
  return <span className="fb-pill fb-pill-warn">Timed out</span>;
}

function Feedback({ experimentId, experimentName, experimentStatus, onBack }: FeedbackProps) {
  const [data, setData] = useState<ExperimentFeedback | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [includePreview, setIncludePreview] = useState(false);
  const [generating, setGenerating] = useState(false);
  const [summaryError, setSummaryError] = useState<string | null>(null);
  const [theme, setTheme] = useState<string | null>(null);
  const [query, setQuery] = useState('');
  const [sort, setSort] = useState<Sort>('newest');
  const [shown, setShown] = useState(PAGE_SIZE);

  const load = useCallback(async () => {
    try {
      setLoading(true);
      setError(null);
      setData(await api.getExperimentFeedback(experimentId, { includePreview }));
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Unknown error');
    } finally {
      setLoading(false);
    }
  }, [experimentId, includePreview]);

  useEffect(() => {
    load();
  }, [load]);

  const writing = data?.summary_writing ?? false;

  useEffect(() => {
    if (!writing) return;
    const timer = setInterval(async () => {
      try {
        setData(await api.getExperimentFeedback(experimentId, { includePreview }));
      } catch {
        return;
      }
    }, POLL_MS);
    return () => clearInterval(timer);
  }, [writing, experimentId, includePreview]);

  const generate = async () => {
    setGenerating(true);
    setSummaryError(null);
    try {
      await api.generateFeedbackSummary(experimentId);
      setTheme(null);
      setData(await api.getExperimentFeedback(experimentId, { includePreview }));
    } catch (err) {
      setSummaryError(err instanceof Error ? err.message : 'Unknown error');
    } finally {
      setGenerating(false);
    }
  };

  const summary = data?.summary ?? null;
  const responses = useMemo(() => data?.responses ?? [], [data]);

  const themesByRater = useMemo(() => {
    const map = new Map<number, { label: string; tone: FeedbackTone }[]>();
    for (const t of summary?.themes ?? []) {
      for (const id of t.rater_ids) {
        map.set(id, [...(map.get(id) ?? []), { label: t.label, tone: t.tone }]);
      }
    }
    return map;
  }, [summary]);

  const activeTheme = useMemo(
    () => summary?.themes.find((t) => t.label === theme) ?? null,
    [summary, theme]
  );

  const visible = useMemo(() => {
    const activeIds = activeTheme ? new Set(activeTheme.rater_ids) : null;
    const needle = query.trim().toLowerCase();
    const filtered = responses.filter(
      (r) =>
        (!activeIds || activeIds.has(r.rater_id)) &&
        (!needle ||
          r.feedback.toLowerCase().includes(needle) ||
          r.prolific_id.toLowerCase().includes(needle))
    );
    return sort === 'longest'
      ? [...filtered].sort((a, b) => b.feedback.length - a.feedback.length)
      : filtered;
  }, [responses, activeTheme, query, sort]);

  const backLink = <BackLink label="Experiment" onClick={onBack} />;

  if (loading && !data) {
    return (
      <div className="admin-page">
        {backLink}
        <div className="an-empty">Loading feedback…</div>
      </div>
    );
  }

  if (error && !data) {
    return (
      <div className="admin-page">
        {backLink}
        <Banner tone="danger">{error}</Banner>
        <button type="button" onClick={load} style={{ ...secondaryButton, marginTop: 14 }}>
          Try again
        </button>
      </div>
    );
  }

  if (!data) {
    return null;
  }

  const share = data.total_raters > 0 ? Math.round((responses.length / data.total_raters) * 100) : 0;
  const medianWords = median(responses.map((r) => wordCount(r.feedback)));
  const timedOut = responses.filter((r) => r.timed_out).length;

  return (
    <div className="admin-page">
      {backLink}
      <div className="an-head">
        <div style={{ minWidth: 0 }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
            <span className="an-eyebrow">Feedback</span>
            <StatusLabel status={experimentStatus} size="sm" />
          </div>
          <h1 className="xd-h1 an-title">
            <span className="visually-hidden">Feedback: </span>
            {experimentName}
          </h1>
        </div>
        <div className="an-actions">
          <span id="include-preview-feedback" style={{ fontSize: 13.5, color: 'var(--muted)' }}>
            Include preview data
          </span>
          <ToggleSwitch
            checked={includePreview}
            onChange={() => setIncludePreview((v) => !v)}
            ariaLabelledBy="include-preview-feedback"
          />
          <button
            type="button"
            onClick={load}
            disabled={loading}
            style={{ ...secondaryButton, display: 'inline-flex', alignItems: 'center', gap: 8 }}
          >
            <RefreshIcon />
            {loading ? 'Refreshing…' : 'Refresh'}
          </button>
        </div>
      </div>

      {error && (
        <div style={{ marginBottom: 16 }}>
          <Banner tone="danger">Couldn't refresh: {error}</Banner>
        </div>
      )}

      <div className="stat-strip fb-stats">
        <StatCell label="Responses" value={responses.length} testId="feedback-count" />
        <StatCell
          label="Left feedback"
          value={
            <>
              {share}%
              <span className="fb-unit"> of {data.total_raters} raters</span>
            </>
          }
        />
        <StatCell
          label="Median length"
          value={
            medianWords === null ? (
              '-'
            ) : (
              <>
                {medianWords}
                <span className="fb-unit"> words</span>
              </>
            )
          }
        />
        <StatCell
          label="From raters who ran out of time"
          value={timedOut}
          tone={timedOut > 0 ? 'warn' : undefined}
        />
      </div>

      <SummaryCard
        data={data}
        summary={summary}
        generating={generating || writing}
        error={summaryError ?? data.summary_error}
        activeTheme={activeTheme?.label ?? null}
        onPickTheme={(label) => {
          setTheme((current) => (current === label ? null : label));
          setShown(PAGE_SIZE);
        }}
        onGenerate={generate}
      />

      <div className="fb-list-head">
        <div style={{ display: 'flex', alignItems: 'center', gap: 12, flexWrap: 'wrap' }}>
          <h2 className="fb-h2">Responses</h2>
          <span className="an-count">
            {activeTheme || query.trim() ? `${visible.length} of ${responses.length}` : `${responses.length} total`}
          </span>
          {activeTheme && (
            <button
              type="button"
              className="fb-filter-chip"
              onClick={() => setTheme(null)}
              aria-label={`Clear theme filter: ${activeTheme.label}`}
            >
              {activeTheme.label}
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" aria-hidden="true">
                <path d="M6 6l12 12M18 6L6 18" />
              </svg>
            </button>
          )}
        </div>
        <div className="fb-list-tools">
          <label htmlFor="feedback-search" className="visually-hidden">
            Search feedback
          </label>
          <div className="fb-search">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true">
              <circle cx="11" cy="11" r="7" />
              <path d="M20 20l-3.5-3.5" />
            </svg>
            <input
              id="feedback-search"
              type="search"
              placeholder="Search feedback or Prolific ID"
              value={query}
              onChange={(e) => {
                setQuery(e.target.value);
                setShown(PAGE_SIZE);
              }}
            />
          </div>
          <div className="fb-segmented" role="group" aria-label="Sort">
            {(['newest', 'longest'] as const).map((s) => (
              <button key={s} type="button" aria-pressed={sort === s} onClick={() => setSort(s)}>
                {s === 'newest' ? 'Newest' : 'Longest'}
              </button>
            ))}
          </div>
        </div>
      </div>

      {/* Shows Prolific IDs and rater free text: PostHog must not capture it. */}
      <section className="an-card ph-no-capture" aria-label="Rater feedback" data-testid="feedback-responses">
        {responses.length === 0 ? (
          <div className="an-empty">No feedback yet. Raters can leave it after their last question.</div>
        ) : visible.length === 0 ? (
          <div className="an-empty">No feedback matches. Try another search or clear the theme filter.</div>
        ) : (
          <ul className="an-cards">
            {visible.slice(0, shown).map((r) => (
              <ResponseItem key={r.rater_id} response={r} themes={themesByRater.get(r.rater_id) ?? []} />
            ))}
          </ul>
        )}
        {visible.length > shown && (
          <div style={{ display: 'flex', justifyContent: 'center', padding: '14px 24px', borderTop: '1px solid var(--line)' }}>
            <button type="button" onClick={() => setShown((n) => n + PAGE_SIZE)} style={secondaryButton}>
              Show {Math.min(PAGE_SIZE, visible.length - shown)} more
            </button>
          </div>
        )}
      </section>
    </div>
  );
}

function ResponseItem({
  response: r,
  themes,
}: {
  response: FeedbackResponse;
  themes: { label: string; tone: FeedbackTone }[];
}) {
  return (
    <li className="fb-item">
      <div className="fb-item-meta">
        <span className="an-mono">{r.prolific_id}</span>
        {r.timed_out && <TimedOutPill />}
        {r.is_preview && <span className="fb-pill">Preview</span>}
        <span className="an-card-meta" style={{ marginTop: 0 }}>
          {formatDate(r.session_end ?? r.session_start)} · {r.num_ratings} {r.num_ratings === 1 ? 'rating' : 'ratings'}
        </span>
        <span style={{ flex: '1 1 auto' }} />
        {themes.map((t) => (
          <span key={t.label} className="an-chip fb-tag">
            <span className="fb-dot" style={{ background: TONE_COLOR[t.tone] }} />
            {t.label}
          </span>
        ))}
      </div>
      <p className="fb-text">{r.feedback}</p>
    </li>
  );
}

function SummaryCard({
  data,
  summary,
  generating,
  error,
  activeTheme,
  onPickTheme,
  onGenerate,
}: {
  data: ExperimentFeedback;
  summary: FeedbackSummary | null;
  generating: boolean;
  error: string | null;
  activeTheme: string | null;
  onPickTheme: (label: string) => void;
  onGenerate: () => void;
}) {
  const count = data.summary_response_count;
  const enough = count >= data.summary_min_responses;
  const unavailable = data.summary_unavailable_reason;
  const canGenerate = enough && !unavailable && !generating;

  if (!summary && !enough) {
    return (
      <section className="an-card fb-summary fb-summary-quiet" aria-label="AI summary" data-testid="feedback-summary">
        <span className="fb-summary-icon fb-summary-icon-muted">
          <SparkleIcon size={19} />
        </span>
        <div>
          <h2 className="fb-h3">A summary needs at least {data.summary_min_responses} responses</h2>
          <p className="fb-muted">
            {count === 0
              ? 'No raters have left feedback yet.'
              : `${count} ${count === 1 ? 'rater has' : 'raters have'} left feedback so far.`}{' '}
            The summary can be written once there are enough to find themes in.
          </p>
        </div>
      </section>
    );
  }

  const header = (subtitle: ReactNode, action: ReactNode) => (
    <div className="fb-summary-head">
      <div style={{ display: 'flex', alignItems: 'center', gap: 12, minWidth: 0 }}>
        <span className="fb-summary-icon">
          <SparkleIcon />
        </span>
        <div style={{ minWidth: 0 }}>
          <h2 className="fb-h3">AI summary</h2>
          <div className="fb-muted" style={{ fontSize: 12.5 }}>
            {subtitle}
          </div>
        </div>
      </div>
      {action}
    </div>
  );

  const notes = (
    <>
      {unavailable && (
        <div className="fb-summary-banner">
          <Banner tone="warn">Can't write a summary: {unavailable}.</Banner>
        </div>
      )}
      {error && (
        <div className="fb-summary-banner" data-testid="feedback-summary-error">
          <Banner tone="danger">{error}</Banner>
        </div>
      )}
    </>
  );

  if (generating) {
    return (
      <section className="an-card fb-summary" aria-label="AI summary" aria-busy="true" data-testid="feedback-summary">
        {header(`Reading ${count} responses…`, null)}
        <div className="fb-skeleton">
          <div style={{ width: '92%' }} />
          <div style={{ width: '84%' }} />
          <div style={{ width: '58%' }} />
        </div>
      </section>
    );
  }

  if (!summary) {
    return (
      <section className="an-card fb-summary" aria-label="AI summary" data-testid="feedback-summary">
        {header(
          `${count} responses to read. Preview sessions are left out.`,
          <button
            type="button"
            onClick={onGenerate}
            disabled={!canGenerate}
            style={{ ...primaryButton, gap: 8, minHeight: 40, padding: '0 16px' }}
          >
            <SparkleIcon size={15} />
            Write summary
          </button>
        )}
        {notes}
        <p className="fb-muted" style={{ padding: '0 24px 22px', margin: 0 }}>
          An AI model reads every response and writes a short overview with the themes raters
          raised. It is saved here for everyone on the team.
        </p>
      </section>
    );
  }

  const newCount = Math.max(0, summary.current_response_count - summary.response_count);

  return (
    <section className="an-card fb-summary ph-no-capture" aria-label="AI summary" data-testid="feedback-summary">
      {header(
        <>
          From {summary.response_count} responses · written {formatDate(summary.created_at)}
          {summary.requested_by ? ` by ${summary.requested_by}` : ''}
        </>,
        <button
          type="button"
          onClick={onGenerate}
          disabled={!canGenerate}
          style={
            summary.stale
              ? { ...primaryButton, gap: 8, minHeight: 40, padding: '0 16px' }
              : { ...secondaryButton, gap: 8, minHeight: 40, padding: '0 14px' }
          }
        >
          <RefreshIcon />
          {summary.stale ? (newCount > 0 ? `Update with ${newCount} new` : 'Update') : 'Rewrite'}
        </button>
      )}
      {summary.stale && (
        <div className="fb-summary-banner">
          <Banner tone="warn">
            Feedback has come in or changed since this summary was written. It doesn't reflect that
            yet.
          </Banner>
        </div>
      )}
      {notes}
      <p className="fb-overview">{summary.overview}</p>

      {summary.themes.length > 0 && (
        <>
          <div className="fb-themes-head">
            <h3 className="an-eyebrow" style={{ margin: 0 }}>
              Themes
            </h3>
            <span className="fb-muted" style={{ fontSize: 12.5 }}>
              Pick a theme to filter the responses below
            </span>
          </div>
          <div className="fb-themes">
            {summary.themes.map((t) => (
              <button
                key={t.label}
                type="button"
                className="fb-theme"
                aria-pressed={activeTheme === t.label}
                onClick={() => onPickTheme(t.label)}
              >
                <span className="fb-theme-top">
                  <span className="fb-dot" style={{ background: TONE_COLOR[t.tone] }} />
                  <span className="fb-theme-label">{t.label}</span>
                  <span className="fb-theme-count">
                    {t.rater_ids.length} of {summary.response_count}
                  </span>
                </span>
                <span className="fb-bar">
                  <span
                    style={{
                      width: `${Math.min(100, (t.rater_ids.length / Math.max(1, summary.response_count)) * 100)}%`,
                      background: TONE_COLOR[t.tone],
                    }}
                  />
                </span>
                {t.quote && <span className="fb-quote">“{t.quote}”</span>}
              </button>
            ))}
          </div>
        </>
      )}

      <div className="fb-summary-foot">
        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
          <circle cx="12" cy="12" r="9" />
          <path d="M12 8v5M12 16h.01" />
        </svg>
        Written by AI from the raters' own words; quotes are checked against them. Read the responses
        before acting on it.
      </div>
    </section>
  );
}

export default Feedback;
