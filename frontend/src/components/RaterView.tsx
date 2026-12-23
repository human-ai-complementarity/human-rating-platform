import { useState, useEffect, useCallback, useMemo, useRef } from 'react';
import { useSearchParams } from 'react-router-dom';
import { api } from '../api';
import Timer from './Timer';
import QuestionTimer, { clearQuestionTimer, QUESTION_TIME_LIMIT_MINUTES } from './QuestionTimer';
import TimerChip from './TimerChip';
import RaterStatusPanel from './RaterStatusPanel';
import QuestionCard from './QuestionCard';
import AssistancePanel from './AssistancePanel';
import RaterIntro from './RaterIntro';
import StudyInstructionsDialog from './StudyInstructionsDialog';
import RaterConsent from './RaterConsent';
import RaterDebrief from './RaterDebrief';
import RaterFeedback from './RaterFeedback';
import type { Session } from '../types';
import { useRaterQueue } from '../hooks/useRaterQueue';
import { minutesBetween } from '../time';

const STORAGE_KEY = 'hrp_rater_session';

type SessionPayload = Omit<Session, 'rater_session_token'> & {
  rater_session_token?: string;
};

type StoredSession = {
  experimentId?: string;
  session: Session;
  token: string;
  introAcknowledged: boolean;
};

type ProlificSessionParams = {
  experimentId: string;
  prolificId: string;
  studyId: string;
  sessionId: string;
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null;
}

function isSessionPayload(value: unknown): value is SessionPayload {
  return (
    isRecord(value) &&
    typeof value.rater_id === 'number' &&
    typeof value.session_start === 'string' &&
    typeof value.session_end_time === 'string' &&
    typeof value.experiment_name === 'string' &&
    (value.experiment_description_markdown === null ||
      value.experiment_description_markdown === undefined ||
      typeof value.experiment_description_markdown === 'string') &&
    (value.completion_url === null || typeof value.completion_url === 'string') &&
    (value.rater_session_token === undefined || typeof value.rater_session_token === 'string') &&
    (value.assistance_instructions === null ||
      value.assistance_instructions === undefined ||
      typeof value.assistance_instructions === 'string') &&
    // Required, not optional: a session stored before the consent step has
    // no statement to show, so it is re-fetched via /start (which resumes the
    // same rater) rather than restored.
    typeof value.consent_statement_markdown === 'string' &&
    (value.consented_at === null || typeof value.consented_at === 'string') &&
    (value.debrief_markdown === null ||
      value.debrief_markdown === undefined ||
      typeof value.debrief_markdown === 'string')
  );
}

function parseStoredSession(raw: string): StoredSession | null {
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!isRecord(parsed) || !isSessionPayload(parsed.session)) {
      return null;
    }

    const token =
      parsed.session.rater_session_token ??
      (typeof parsed.token === 'string' ? parsed.token : null);
    if (!token) {
      return null;
    }

    const sessionPayload = parsed.session;
    const session: Session = {
      ...sessionPayload,
      rater_session_token: token,
      experiment_description_markdown: sessionPayload.experiment_description_markdown ?? null,
      assistance_instructions: sessionPayload.assistance_instructions ?? null,
      debrief_markdown: sessionPayload.debrief_markdown ?? null,
    };

    return {
      experimentId: typeof parsed.experimentId === 'string' ? parsed.experimentId : undefined,
      session,
      token,
      introAcknowledged: parsed.introAcknowledged === true,
    };
  } catch {
    return null;
  }
}

function canResumeStoredSession(
  storedSession: StoredSession,
  currentExperimentId: string | null
): boolean {
  if (!currentExperimentId) {
    return true;
  }

  return storedSession.experimentId === currentExperimentId;
}

function getProlificSessionParams(params: {
  experimentId: string | null;
  prolificId: string | null;
  studyId: string | null;
  sessionId: string | null;
}): ProlificSessionParams | null {
  const { experimentId, prolificId, studyId, sessionId } = params;
  if (!experimentId || !prolificId || !studyId || !sessionId) {
    return null;
  }

  return {
    experimentId,
    prolificId,
    studyId,
    sessionId,
  };
}

// What happens to preview ratings (issue #112): the ratings export, analytics
// and /api/v1 leave them out unless asked to include preview data, and
// /raters/start resets a preview rater, so reopening the same link deletes
// what it submitted. Each "Preview as Participant" click opens a fresh link.
const PREVIEW_BANNER_TEXT =
  'Preview mode — your ratings here are left out of exports and analytics unless ' +
  '"Include preview data" is on. Opening this same link again starts the preview ' +
  'over and deletes them.';

const blockClipboard = (event: { preventDefault: () => void }) => event.preventDefault();
const NO_COPY_PROPS = {
  className: 'rater-no-copy',
  onCopy: blockClipboard,
  onCut: blockClipboard,
  onPaste: blockClipboard,
  onDragStart: blockClipboard,
  onDrop: blockClipboard,
};

function hasIntroContent(session: Session): boolean {
  return Boolean(
    session.experiment_description_markdown ||
      session.assistance_instructions ||
      session.forbid_outside_tools,
  );
}

function RaterView() {
  const [searchParams] = useSearchParams();
  const [session, setSession] = useState<Session | null>(null);
  const [sessionToken, setSessionToken] = useState<string | null>(null);
  const queue = useRaterQueue();
  const { configure, clear, load, skip } = queue;
  const question = queue.question;
  const assistanceStep = queue.step;
  const assistanceSessionId = assistanceStep?.session_id ?? null;
  const [questionsCompleted, setQuestionsCompleted] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [sessionExpired, setSessionExpired] = useState(false);
  // The clock ran out but the grace window has not: no new questions, but the
  // one already on screen can still be finished and submitted.
  const [deadlinePassed, setDeadlinePassed] = useState(false);
  const [allDone, setAllDone] = useState(false);
  // Advisory only: past the per-question limit the rater is told to move on,
  // never made to.
  const [questionOverLimit, setQuestionOverLimit] = useState(false);
  const [showIntro, setShowIntro] = useState(false);
  // The intro's instructions, reopened on demand from the rating screen.
  const [instructionsOpen, setInstructionsOpen] = useState(false);
  const openInstructions = useCallback(() => setInstructionsOpen(true), []);
  const closeInstructions = useCallback(() => setInstructionsOpen(false), []);
  // Consent comes before everything else, the intro included. Driven by
  // `session.consented_at`; the backend refuses questions until it is set.
  const [showConsent, setShowConsent] = useState(false);
  const [consentSubmitting, setConsentSubmitting] = useState(false);
  const [consentError, setConsentError] = useState<string | null>(null);
  // The optional feedback screen sits between the last question and the
  // completion card; true once the rater has sent something or skipped.
  const [feedbackDone, setFeedbackDone] = useState(false);
  const [feedbackSubmitting, setFeedbackSubmitting] = useState(false);
  // Set when a reload lands on a session the server has already closed, so
  // end-session is not sent again (it would restamp session_end).
  const endedBeforeReloadRef = useRef(false);

  const experimentId = searchParams.get('experiment_id');
  const prolificId = searchParams.get('PROLIFIC_PID');
  const studyId = searchParams.get('STUDY_ID');
  const sessionId = searchParams.get('SESSION_ID');
  const isPreview = searchParams.get('preview') === 'true';
  // Deep-link from the admin analytics question table: open this exact
  // question instead of whatever selection would serve next. Preview only —
  // the backend rejects it for real raters, and honoring it there would hand
  // out rating slots outside the assignment lock.
  const pinnedQuestionId = useMemo(() => {
    if (!isPreview) return null;
    const raw = searchParams.get('question_id');
    if (!raw) return null;
    const parsed = Number(raw);
    return Number.isInteger(parsed) && parsed > 0 ? parsed : null;
  }, [isPreview, searchParams]);
  // The pin applies to the first question served only; once the admin rates
  // it, the session continues through normal selection.
  const pinnedConsumedRef = useRef(false);
  const prolificSessionParams = useMemo(
    () => getProlificSessionParams({ experimentId, prolificId, studyId, sessionId }),
    [experimentId, prolificId, studyId, sessionId]
  );

  const clearStoredSession = useCallback(() => {
    try {
      sessionStorage.removeItem(STORAGE_KEY);
    } catch {
      // Ignore storage failures (private mode, quota, etc.)
    }
    clearQuestionTimer();
  }, []);

  const persistSession = useCallback((nextSession: Session, introAcknowledged: boolean) => {
    try {
      sessionStorage.setItem(
        STORAGE_KEY,
        JSON.stringify({ session: nextSession, experimentId, introAcknowledged })
      );
    } catch {
      // Ignore storage failures (private mode, quota, etc.)
    }
  }, [experimentId]);

  const markIntroAcknowledged = useCallback(() => {
    try {
      const stored = sessionStorage.getItem(STORAGE_KEY);
      if (!stored) return;
      const parsed = JSON.parse(stored);
      sessionStorage.setItem(
        STORAGE_KEY,
        JSON.stringify({ ...parsed, introAcknowledged: true })
      );
    } catch {
      // Ignore storage failures (private mode, quota, etc.)
    }
  }, []);

  const fetchNextQuestion = useCallback(async (token: string) => {
    try {
      // Marked consumed before the await, not after: a failed pinned fetch
      // surfaces its error once rather than re-firing on every reload.
      const pinToLoad = pinnedConsumedRef.current ? null : pinnedQuestionId;
      if (pinToLoad !== null) {
        pinnedConsumedRef.current = true;
      }
      const q = await load(token, pinToLoad);
      if (q === undefined) return;
      if (q === null || (typeof q === 'object' && Object.keys(q).length === 0)) {
        setAllDone(true);
        clear();
      } else {
        setAllDone(false);
        try {
          const stored = sessionStorage.getItem(STORAGE_KEY);
          if (stored) {
            const parsed = JSON.parse(stored);
            sessionStorage.setItem(STORAGE_KEY, JSON.stringify({ ...parsed, question: q }));
          }
        } catch { /* ignore */ }
      }
    } catch (err) {
      if (err instanceof Error && err.message === 'Session changed') return;
      if (err instanceof Error && err.message === 'Session expired') {
        setSessionExpired(true);
      } else {
        setError(err instanceof Error ? err.message : 'Unknown error');
      }
    }
  }, [pinnedQuestionId, load, clear]);

  const loadNextQuestion = useCallback(async (token: string) => {
    setLoading(true);
    try {
      await fetchNextQuestion(token);
    } finally {
      setLoading(false);
    }
  }, [fetchNextQuestion]);

  const restoreStoredSession = useCallback(async (storedSession: StoredSession) => {
    configure(storedSession.session);
    setSession(storedSession.session);
    setSessionToken(storedSession.token);

    // Reloaded on the consent screen: pick up there. Fetching a question now
    // would only be refused.
    if (!storedSession.session.consented_at) {
      setShowConsent(true);
      setLoading(false);
      return;
    }

    setLoading(true);

    try {
      const status = await api.getSessionStatus(storedSession.token).catch(() => null);
      if (status) setQuestionsCompleted(status.questions_completed);
      // Reloaded on the feedback screen: the stored session is kept until
      // that screen is done precisely so this lands back on it, with the
      // completion link intact, instead of on an error.
      if (status && !status.is_active) {
        endedBeforeReloadRef.current = true;
        setSessionExpired(true);
        return;
      }
      const needsIntro = !storedSession.introAcknowledged &&
        (status?.questions_completed ?? 0) === 0 && hasIntroContent(storedSession.session);
      if (needsIntro) setShowIntro(true);
      else await fetchNextQuestion(storedSession.token);
    } finally {
      setLoading(false);
    }
  }, [fetchNextQuestion, configure]);

  const startRaterSession = useCallback(async (params: ProlificSessionParams) => {
    try {
      const nextSession = await api.startSession(
        params.experimentId,
        params.prolificId,
        params.studyId,
        params.sessionId,
        isPreview
      );
      configure(nextSession);
      setSession(nextSession);
      setSessionToken(nextSession.rater_session_token);
      const needsIntro = hasIntroContent(nextSession);
      persistSession(nextSession, !needsIntro);
      if (!nextSession.consented_at) {
        setShowConsent(true);
        setLoading(false);
      } else if (needsIntro) {
        setShowIntro(true);
        setLoading(false);
      } else {
        await loadNextQuestion(nextSession.rater_session_token);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Unknown error');
      setLoading(false);
    }
  }, [isPreview, persistSession, loadNextQuestion, configure]);

  const handleConsentAgree = useCallback(async () => {
    if (!session || !sessionToken) return;
    setConsentError(null);
    setConsentSubmitting(true);
    try {
      const consent = await api.recordConsent(sessionToken);
      // The clock started just now: take the moved deadline and the reissued
      // token, which the old one no longer matches.
      const consented: Session = {
        ...session,
        consented_at: consent.consented_at,
        session_start: consent.session_start,
        session_end_time: consent.session_end_time,
        session_grace_seconds: consent.session_grace_seconds,
        rater_session_token: consent.rater_session_token,
      };
      const needsIntro = hasIntroContent(consented);
      configure(consented);
      setSession(consented);
      setSessionToken(consent.rater_session_token);
      persistSession(consented, !needsIntro);
      setShowConsent(false);
      if (needsIntro) {
        setShowIntro(true);
      } else {
        await loadNextQuestion(consent.rater_session_token);
      }
    } catch (err) {
      setConsentError(err instanceof Error ? err.message : 'Could not record your consent.');
    } finally {
      setConsentSubmitting(false);
    }
  }, [session, sessionToken, persistSession, loadNextQuestion, configure]);

  const handleIntroContinue = useCallback(() => {
    if (!sessionToken) return;
    markIntroAcknowledged();
    setShowIntro(false);
    // On fresh start we skipped the question fetch; on restore it's already
    // loaded. Only fetch when we don't yet have one.
    if (!question) {
      void loadNextQuestion(sessionToken);
    }
  }, [sessionToken, markIntroAcknowledged, loadNextQuestion, question]);

  const startedRef = useRef(false);

  useEffect(() => {
    if (startedRef.current) {
      return;
    }

    const rawStoredSession = sessionStorage.getItem(STORAGE_KEY);
    if (rawStoredSession) {
      const storedSession = parseStoredSession(rawStoredSession);
      if (!storedSession) {
        clearStoredSession();
      } else if (canResumeStoredSession(storedSession, experimentId)) {
        startedRef.current = true;
        void restoreStoredSession(storedSession);
        return;
      }
    }

    if (!prolificSessionParams) {
      setError('Please access this study from Prolific.');
      setLoading(false);
      return;
    }

    // Prevent React StrictMode double-mount from firing two concurrent
    // startSession requests, which causes a unique constraint violation.
    startedRef.current = true;
    void startRaterSession(prolificSessionParams);
  }, [
    experimentId,
    prolificSessionParams,
    startRaterSession,
    restoreStoredSession,
    clearStoredSession,
  ]);

  const sessionOver = sessionExpired || allDone;
  const awaitingFeedback = sessionOver && !feedbackDone && Boolean(sessionToken);

  useEffect(() => {
    if (!sessionOver) return;
    clear();
    if (sessionToken && !endedBeforeReloadRef.current) {
      void api.endSession(sessionToken).catch(() => {});
    }
  }, [sessionOver, sessionToken, clear]);

  useEffect(() => {
    // Nothing below runs while the feedback screen is up: the stored session
    // survives a reload there, and the redirect waits for the rater.
    if (!sessionOver || awaitingFeedback) return;
    const completionUrl = session?.completion_url;

    // Clear persisted session once we're done or expired (always)
    clearStoredSession();

    if (!completionUrl) return;
    // A study with a debrief (deception) must not bounce the rater past
    // it: Prolific requires the debrief before the completion code. The
    // debrief screen carries the link instead.
    if (session?.debrief_markdown) return;

    const timer = setTimeout(() => {
      window.location.href = completionUrl;
    }, 3000);
    return () => clearTimeout(timer);
  }, [sessionOver, awaitingFeedback, session?.completion_url, session?.debrief_markdown, clearStoredSession]);

  const handleFeedbackSubmit = useCallback(async (feedback: string) => {
    if (sessionToken && feedback.trim()) {
      setFeedbackSubmitting(true);
      // Feedback is a courtesy. A failed save (the token dies shortly after
      // a timed-out session) must not keep the rater from the completion code.
      await api.submitFeedback(sessionToken, feedback).catch(() => {});
      setFeedbackSubmitting(false);
    }
    setFeedbackDone(true);
  }, [sessionToken]);

  const handleFeedbackSkip = useCallback(() => setFeedbackDone(true), []);

  const afterSubmitted = async () => {
    setQuestionsCompleted(prev => prev + 1);
    clearQuestionTimer();
    if (deadlinePassed) {
      clear();
      setSessionExpired(true);
    } else if (sessionToken) {
      await loadNextQuestion(sessionToken);
    }
  };

  const handleSubmit = async (answer: string, confidence: number, timeStarted: string) => {
    if (!session || !question || !sessionToken) return;
    try {
      await queue.submit({
        question_id: question.id, answer, confidence, time_started: timeStarted,
        ...(assistanceSessionId !== null ? { assistance_session_id: assistanceSessionId } : {}),
      });
      await afterSubmitted();
    } catch (err) {
      if (err instanceof Error && err.message === 'Session changed') return;
      if (err instanceof Error && err.message === 'Session expired') setSessionExpired(true);
      // The queue preserves the answer and exposes a retry for uncertain saves.
    }
  };

  const retrySubmission = async () => {
    try {
      await queue.retrySubmission();
      await afterSubmitted();
    } catch { /* The queue retains the frozen submission and its explanation. */ }
  };

  const handleSessionExpired = useCallback(() => {
    setSessionExpired(true);
  }, []);

  // Deliberately does not load another question or end the session: the rater
  // keeps whatever is on screen, and the backend accepts that one submission
  // for the length of the grace window.
  const handleDeadlineReached = useCallback(() => {
    setDeadlinePassed(true);
  }, []);

  useEffect(() => {
    if (deadlinePassed && !question) {
      setSessionExpired(true);
    }
  }, [deadlinePassed, question]);

  // Queue skips are explicit server mutations; legacy sessions can answer without assistance.
  useEffect(() => {
    if (assistanceStep?.type === 'skip' && sessionToken && question?.assignment_id != null) {
      void skip(sessionToken).then(() => loadNextQuestion(sessionToken)).catch(err => setError(err instanceof Error ? err.message : 'Could not skip question'));
    }
  }, [assistanceStep?.type, sessionToken, question?.assignment_id, skip, loadNextQuestion]);

  const hasAssistance = session?.assistance_method && session.assistance_method !== 'none';
  const assistanceBlocksRating = Boolean(
    hasAssistance &&
      question !== null &&
      (assistanceStep === null || assistanceStep.type === 'ask_input')
  );
  // Collapse to single column when assistance returned 'none' (LLM decided no help needed)

  const styles = {
    container: {
      maxWidth: hasAssistance ? '1200px' : 'var(--rater-measure)',
      margin: '0 auto',
      padding: '32px var(--rater-gutter)',
      minHeight: '100vh',
    },
    header: {
      background: 'var(--surface)',
      borderRadius: 'var(--radius)',
      border: '1px solid var(--faint)',
      boxShadow: 'var(--shadow)',
      padding: '18px 24px',
      marginBottom: 20,
      display: 'flex',
      justifyContent: 'space-between',
      alignItems: 'center',
    },
    experimentName: {
      fontFamily: 'var(--font-head)',
      fontSize: 'var(--text-heading)',
      fontWeight: 600,
      color: 'var(--ink)',
      letterSpacing: '-0.005em',
      margin: 0,
    },
    completionCard: {
      background: 'var(--surface)',
      borderRadius: 'var(--radius)',
      border: '1px solid var(--faint)',
      boxShadow: 'var(--shadow)',
      padding: '64px var(--rater-card-pad)',
      textAlign: 'center' as const,
    },
    completionTitle: {
      fontFamily: 'var(--font-head)',
      fontSize: 'var(--text-title)',
      fontWeight: 600,
      color: 'var(--accent-soft-ink)',
      letterSpacing: '-0.01em',
      marginBottom: 14,
    },
    completionText: {
      fontSize: 'var(--text-body)',
      color: 'var(--muted)',
      marginBottom: 26,
      lineHeight: 'var(--leading-body)',
    },
    completionStats: {
      fontSize: 'var(--text-body)',
      color: 'var(--ink)',
      marginBottom: 32,
    },
    completionCount: {
      fontFamily: 'var(--font-head)',
      fontSize: '3.25rem',
      fontWeight: 600,
      color: 'var(--accent)',
      display: 'block',
      marginBottom: 6,
      letterSpacing: '-0.02em',
    },
    redirectText: {
      fontSize: 'var(--text-secondary)',
      color: 'var(--muted)',
      lineHeight: 1.6,
    },
    redirectLink: {
      color: 'var(--accent-soft-ink)',
      textDecoration: 'underline',
      fontWeight: 600,
    },
    errorCard: {
      background: 'var(--surface)',
      borderRadius: 'var(--radius)',
      border: '1px solid var(--danger-soft)',
      boxShadow: 'var(--shadow)',
      padding: 40,
      textAlign: 'center' as const,
    },
    errorText: {
      color: 'var(--danger)',
      fontSize: 'var(--text-body)',
      lineHeight: 'var(--leading-body)',
    },
    loadingCard: {
      background: 'var(--surface)',
      borderRadius: 'var(--radius)',
      border: '1px solid var(--faint)',
      boxShadow: 'var(--shadow)',
      padding: '64px var(--rater-card-pad)',
      textAlign: 'center' as const,
      color: 'var(--muted)',
      fontSize: 'var(--text-body)',
    },
  };

  const graceBannerStyle = {
    background: 'var(--danger-soft, var(--warn-soft))',
    border: '1px solid var(--danger)',
    borderRadius: 'var(--radius-sm)',
    padding: '11px 16px',
    marginBottom: 16,
    fontSize: 'var(--text-secondary)',
    color: 'var(--danger)',
    lineHeight: 1.5,
  };

  const previewBannerStyle = {
    background: 'var(--warn-soft)',
    border: '1px solid var(--warn)',
    borderRadius: 'var(--radius-sm)',
    padding: '11px 16px',
    marginBottom: 16,
    fontSize: 'var(--text-secondary)',
    color: 'var(--warn)',
    lineHeight: 1.5,
  };

  if (error) {
    return (
      <div style={styles.container}>
        <div style={styles.errorCard}>
          <p style={styles.errorText}>{error}</p>
          {sessionToken && <button type="button" onClick={() => { setError(null); void loadNextQuestion(sessionToken); }}>Retry</button>}
        </div>
      </div>
    );
  }

  if (awaitingFeedback) {
    return (
      <div style={{ ...styles.container, maxWidth: 'var(--rater-measure)' }}>
        <RaterFeedback
          submitting={feedbackSubmitting}
          returnsToProlific={Boolean(session?.completion_url)}
          onSubmit={(feedback) => void handleFeedbackSubmit(feedback)}
          onSkip={handleFeedbackSkip}
        />
      </div>
    );
  }

  if (sessionOver) {
    const completionUrl = session?.completion_url;

    if (session?.debrief_markdown) {
      return (
        <div style={{ ...styles.container, maxWidth: 'var(--rater-measure)' }}>
          <RaterDebrief
            statementMarkdown={session.debrief_markdown}
            completionUrl={completionUrl ?? null}
            questionsCompleted={questionsCompleted}
          />
        </div>
      );
    }

    return (
      <div style={styles.container}>
        <div style={styles.completionCard}>
          <h1 style={styles.completionTitle}>
            {allDone ? 'All Done!' : 'Session Complete'}
          </h1>
          <p style={styles.completionText}>
            {allDone
              ? 'You have completed all available questions.'
              : 'Your session has ended.'}
          </p>
          <div style={styles.completionStats}>
            <span style={styles.completionCount}>{questionsCompleted}</span>
            questions completed
          </div>
          {completionUrl ? (
            <p style={styles.redirectText}>
              Redirecting you back to Prolific in 3 seconds...
              <br />
              <a href={completionUrl} style={styles.redirectLink}>
                Click here if not redirected
              </a>
            </p>
          ) : (
            <p style={styles.redirectText}>
              Thank you for your participation! You may now close this window.
            </p>
          )}
        </div>
      </div>
    );
  }

  if (loading || !session) {
    return (
      <div style={styles.container}>
        <div style={styles.loadingCard}>
          Loading...
        </div>
      </div>
    );
  }

  if (showConsent) {
    return (
      <div style={{ ...styles.container, maxWidth: 'var(--rater-measure)' }}>
        {isPreview && (
          <div style={previewBannerStyle}>
            {PREVIEW_BANNER_TEXT}
          </div>
        )}
        <RaterConsent
          experimentName={session.experiment_name}
          statementMarkdown={session.consent_statement_markdown}
          submitting={consentSubmitting}
          error={consentError}
          onAgree={() => void handleConsentAgree()}
        />
      </div>
    );
  }

  if (showIntro) {
    return (
      <div style={{ ...styles.container, maxWidth: 'var(--rater-measure)' }}>
        {isPreview && (
          <div style={previewBannerStyle}>
            {PREVIEW_BANNER_TEXT}
          </div>
        )}
        <RaterIntro
          experimentName={session.experiment_name}
          descriptionMarkdown={session.experiment_description_markdown}
          assistanceInstructions={session.assistance_instructions}
          forbidOutsideTools={session.forbid_outside_tools === true}
          studyProvidesAi={Boolean(hasAssistance)}
          sessionMinutes={minutesBetween(session.session_start, session.session_end_time)}
          graceMinutes={Math.round(session.session_grace_seconds / 60)}
          onContinue={handleIntroContinue}
        />
      </div>
    );
  }

  return (
    <div style={styles.container} {...(session.forbid_outside_tools ? NO_COPY_PROPS : {})}>
      {isPreview && (
        <div style={previewBannerStyle}>
          {PREVIEW_BANNER_TEXT}
        </div>
      )}
      {/* One floating readout for everything the rater tracks. The count lives
          here rather than in the header so the panel never sits on top of it. */}
      <RaterStatusPanel
        graceMinutes={Math.round(session.session_grace_seconds / 60)}
        // Only studies that had an intro screen have instructions to reopen.
        onOpenInstructions={hasIntroContent(session) ? openInstructions : undefined}
      >
        <Timer
          sessionEndTime={session.session_end_time}
          graceSeconds={session.session_grace_seconds}
          onDeadline={handleDeadlineReached}
          onExpire={handleSessionExpired}
        />
        {/* Once the session clock is out the only message is "finish this
            one", so the per-question nudge steps aside. */}
        {question && !deadlinePassed && (
          <QuestionTimer
            key={question.id}
            questionId={question.id}
            onOverLimitChange={setQuestionOverLimit}
          />
        )}
        <TimerChip
          label="Completed"
          time={String(questionsCompleted)}
          testId="completed-count"
          hideAtRest
        />
      </RaterStatusPanel>

      <div style={styles.header}>
        <h2 style={styles.experimentName}>{session.experiment_name}</h2>
      </div>

      {instructionsOpen && (
        <StudyInstructionsDialog
          experimentName={session.experiment_name}
          descriptionMarkdown={session.experiment_description_markdown}
          assistanceInstructions={session.assistance_instructions}
          forbidOutsideTools={session.forbid_outside_tools === true}
          studyProvidesAi={Boolean(hasAssistance)}
          sessionMinutes={minutesBetween(session.session_start, session.session_end_time)}
          graceMinutes={Math.round(session.session_grace_seconds / 60)}
          onClose={closeInstructions}
        />
      )}

      {queue.submissionError && (
        <div role="alert" style={graceBannerStyle}>
          {queue.submissionError}
          {queue.submissionConflict && <button type="button" onClick={() => { if (sessionToken) void loadNextQuestion(sessionToken); }}>Continue from saved progress</button>}
          {queue.submissionPending && <button type="button" onClick={() => void retrySubmission()}>Retry saving answer</button>}
        </div>
      )}

      {deadlinePassed && question && (
        <div style={graceBannerStyle} data-testid="grace-banner">
          Your time is up. Submit this last answer and we&rsquo;ll wrap up — anything you have
          already submitted is saved.
        </div>
      )}

      {questionOverLimit && question && !deadlinePassed && (
        <div role="alert" style={graceBannerStyle} data-testid="question-time-banner">
          You have spent more than {QUESTION_TIME_LIMIT_MINUTES} minutes on this question. Please
          give your best answer and move on to the next one.
        </div>
      )}

      {hasAssistance && question && sessionToken ? (
        <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '24px', alignItems: 'start' }}>
          <div>
            <fieldset disabled={queue.submissionPending} style={{ border: 0, padding: 0, margin: 0, minWidth: 0 }}>
            <QuestionCard
              question={question}
              onSubmit={handleSubmit}
              assistanceActive={assistanceBlocksRating}
              assistanceAnswer={assistanceStep?.payload.synthesis?.answer ?? null}
              humanPromptPrefix={session?.human_prompt_prefix ?? null}
              humanPromptSuffix={session?.human_prompt_suffix ?? null}
              blockCopy={session.forbid_outside_tools === true}
            />
            </fieldset>
          </div>
          <AssistancePanel key={question.id} resource={queue.assistance} />
        </div>
      ) : (
        <>
          {question && (
            <fieldset disabled={queue.submissionPending} style={{ border: 0, padding: 0, margin: 0, minWidth: 0 }}>
            <QuestionCard
              question={question}
              onSubmit={handleSubmit}
              humanPromptPrefix={session?.human_prompt_prefix ?? null}
              humanPromptSuffix={session?.human_prompt_suffix ?? null}
              blockCopy={session.forbid_outside_tools === true}
            />
            </fieldset>
          )}
        </>
      )}
    </div>
  );
}

export default RaterView;
