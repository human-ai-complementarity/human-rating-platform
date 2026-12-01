import { useEffect, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { api } from '../api';
import Feedback from './Feedback';
import { Banner, BackLink } from './experiment-detail/ui';
import type { Experiment } from '../types';

// Resolves the experiment for the header, as AnalyticsPage does; Feedback
// loads the responses and the summary itself.
function FeedbackPage() {
  const { experimentId } = useParams<{ experimentId: string }>();
  const navigate = useNavigate();
  const [experiment, setExperiment] = useState<Experiment | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    setExperiment(null);
    setError(null);
    const id = Number(experimentId);
    if (!experimentId || !Number.isInteger(id)) {
      setError('Experiment not found');
      return;
    }
    let cancelled = false;
    api
      .getExperiment(id)
      .then((exp) => {
        if (!cancelled) setExperiment(exp);
      })
      .catch((err) => {
        if (!cancelled) setError(err instanceof Error ? err.message : 'Unknown error');
      });
    return () => {
      cancelled = true;
    };
  }, [experimentId]);

  if (error) {
    return (
      <div className="admin-page">
        <BackLink label="Experiments" onClick={() => navigate('/admin')} />
        <Banner tone="danger">{error}</Banner>
      </div>
    );
  }

  if (!experiment) {
    return (
      <div className="admin-page">
        <div className="an-empty">Loading…</div>
      </div>
    );
  }

  return (
    <Feedback
      experimentId={experiment.id}
      experimentName={experiment.internal_name || experiment.name}
      experimentStatus={experiment.status}
      onBack={() => navigate(`/admin/experiments/${experiment.id}`)}
    />
  );
}

export default FeedbackPage;
