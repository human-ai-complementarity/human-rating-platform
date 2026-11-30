"""Pilot study and experiment round management."""

from __future__ import annotations

import asyncio
import json
import logging
import math
from urllib.parse import parse_qs, urlparse

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from config import get_settings
from models import (
    ROUND_TERMINAL_STATUSES,
    Experiment,
    ExperimentRound,
    ExperimentStatus,
    ProlificStudyStatus,
    Question,
)
from schemas import (
    ExperimentRoundCreate,
    ExperimentRoundResponse,
    ExperimentRoundUpdate,
    PilotStudyCreate,
    RecommendationResponse,
)

from .prolific import (
    ProlificAPIError,
    ProlificPricing,
    build_completion_url,
    build_content_warning_fields,
    build_exclusion_filters,
    build_external_study_url,
    build_screener_filters,
    build_study_url,
    create_study,
    delete_study,
    generate_completion_code,
    get_cached_pricing,
    get_study,
    get_study_submission_counts,
    publish_study,
    stop_study,
    update_study,
)
from services.participant_groups import ensure_participant_group_and_commit
from services.pilot_check.gate import gate_for
from services.prolific_markdown import to_prolific_html
from services.queries import parent_question_ids_subquery
from services.terms import PendingPin, apply_terms_pin, prepare_terms_pin, study_requirements
from session_policy import SessionPolicy, resolve_session_policy

from .queries import (
    fetch_experiment_or_404,
    fetch_ratings_for_experiment,
    fetch_total_questions_for_experiment,
)
from .status import (
    assert_launch_ready,
    assert_not_preview_testing,
    is_locked,
    validate_new_exclusion_targets,
)

logger = logging.getLogger(__name__)

_PROLIFIC_BODY_TRUNCATE = 500


def _prolific_error_detail(generic: str, exc: ProlificAPIError) -> str:
    body = (exc.body or "").strip()
    if not body:
        return generic
    parsed = _extract_prolific_message(body)
    if parsed:
        return f"{generic} Prolific said: {parsed}"
    if len(body) > _PROLIFIC_BODY_TRUNCATE:
        body = body[:_PROLIFIC_BODY_TRUNCATE] + "…"
    return f"{generic} Prolific said: {body}"


def _extract_prolific_message(body: str) -> str | None:
    """Pull the most useful human-readable string from a Prolific error body.

    Prolific's documented shape is ``{"error": {"detail": ..., "title": ...}}``,
    but we also accept a top-level ``detail`` and fall back to ``None`` so the
    caller can surface the raw body if the shape ever changes.
    """
    try:
        payload = json.loads(body)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    if isinstance(error, dict):
        for key in ("detail", "title"):
            value = error.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    value = payload.get("detail")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


# COMPLETED is the only status Prolific never moves a study out of, so it is
# the only one worth skipping on refresh. Expressed as an exclusion rather than
# an allow-list on purpose: an allow-list silently pins any status missing from
# it, which is how rounds got stuck at AWAITING_REVIEW. A status we do not know
# about yet now keeps being refreshed instead.
#
# Deliberately not ROUND_TERMINAL_STATUSES, which answers a different question.
# That set means "finished collecting" and gates round creation and experiment
# status; AWAITING_REVIEW belongs there and still needs polling.
ROUND_SYNC_SKIP_STATUSES = frozenset({ProlificStudyStatus.COMPLETED})


def format_session_length(minutes: int) -> str:
    """ "45 minutes" / "1 hour" / "2 hours 30 minutes" / "1 hour 1 minute".

    Reads predicatively — "you will have ..." — so both halves are pluralised.
    """
    if minutes < 60:
        return _plural(minutes, "minute")
    hours, rest = divmod(minutes, 60)
    hour_part = _plural(hours, "hour")
    return hour_part if rest == 0 else f"{hour_part} {_plural(rest, 'minute')}"


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def build_session_note(policy: SessionPolicy) -> str:
    """The time commitment, as markdown, for the study description.

    Prolific's listing shows the estimated completion time, but not that the
    session is a live clock with a hard stop. That is what a rater needs
    before accepting — and not knowing it is what makes them return the study
    once they find out (issue #102 decision 5).
    """
    note = (
        f"**Time limit:** you will have {format_session_length(policy.duration_minutes)} "
        "from the moment you start. Rate as many questions as you can in that time — "
        "you can finish early, and everything you submit is kept."
    )
    if policy.grace_minutes:
        minutes = policy.grace_minutes
        unit = "minute" if minutes == 1 else "minutes"
        note += (
            f" When the time is up you get {minutes} more {unit} to send the question you are on."
        )
    return note


def with_session_note(description: str, policy: SessionPolicy) -> str:
    """Append the time commitment to a researcher-authored description.

    Only applied on the way to Prolific. The raw markdown stays in our DB so
    editors see what they typed, and the rater intro screen states the same
    thing in its own block rather than rendering it twice.
    """
    body = (description or "").rstrip()
    note = build_session_note(policy)
    return f"{body}\n\n{note}" if body else note


def with_content_warning(description: str, experiment: Experiment) -> str:
    """Prepend the content warning Prolific requires in the description of a
    study with sensitive or explicit content. No-op for ordinary studies, so
    their payload is unchanged."""
    needs = study_requirements(experiment)
    if needs.content_warning is None:
        return description
    details = (experiment.content_warning_details or "").strip()
    warning = (
        f"**Content warning:** {details}"
        if details
        else f"**Content warning:** this study contains {needs.content_warning} content."
    )
    body = (description or "").lstrip()
    return f"{warning}\n\n{body}" if body else warning


def build_prolific_description(experiment: Experiment, description: str) -> str:
    """The HTML Prolific receives: the content warning first (if any), the
    researcher's text, then the time-limit note."""
    return to_prolific_html(
        with_content_warning(
            with_session_note(description, resolve_session_policy(experiment)), experiment
        )
    )


def effective_screeners(experiment: Experiment, screeners: list[str]) -> list[str]:
    """The prescreeners the study's flags require are always carried, whatever
    the admin ticked (services/terms/flags.py says which)."""
    forced = study_requirements(experiment).prescreeners
    return list(screeners) + [key for key in forced if key not in screeners]


def _build_round_response(round_: ExperimentRound) -> ExperimentRoundResponse:
    return ExperimentRoundResponse(
        id=round_.id,
        round_number=round_.round_number,
        prolific_study_id=round_.prolific_study_id,
        prolific_study_status=round_.prolific_study_status,
        places_requested=round_.places_requested,
        description=round_.description,
        estimated_completion_time=round_.estimated_completion_time,
        reward=round_.reward,
        device_compatibility=_parse_device_compatibility(round_.device_compatibility),
        study_label=round_.study_label,
        screeners=_parse_screeners(round_.screeners),
        excluded_experiment_ids=_parse_excluded_experiment_ids(round_.excluded_experiment_ids),
        created_at=round_.created_at,
        prolific_study_url=build_study_url(study_id=round_.prolific_study_id),
        total_cost=round_.total_cost,
        submissions_completed=round_.submissions_completed,
        submissions_in_progress=round_.submissions_in_progress,
        pilot_check_run_id=round_.pilot_check_run_id,
        pilot_check_acknowledged_by=round_.pilot_check_acknowledged_by,
    )


def _ensure_completion_code(experiment: Experiment) -> str:
    if experiment.prolific_completion_url:
        parsed = urlparse(experiment.prolific_completion_url)
        completion_code = parse_qs(parsed.query).get("cc", [None])[0]
        if completion_code:
            return completion_code

    completion_code = generate_completion_code()
    experiment.prolific_completion_url = build_completion_url(completion_code)
    return completion_code


def _parse_device_compatibility(device_compatibility: str) -> list[str]:
    return json.loads(device_compatibility)


def _parse_screeners(screeners: str | None) -> list[str]:
    if not screeners:
        return []
    return json.loads(screeners)


def _parse_excluded_experiment_ids(raw: str | None) -> list[int]:
    if not raw:
        return []
    return json.loads(raw)


async def _build_round_blocklist_group_ids(
    experiment: Experiment,
    excluded_experiment_ids: list[int],
    db: AsyncSession,
) -> list[str]:
    """Full participant-group blocklist for a round of `experiment`.

    Combines the experiment's own group with the resolved groups of any
    explicitly excluded prior experiments. Blocking the own group keeps raters
    from one round of the experiment out of every other round of the same
    experiment — Prolific groups are dynamic, so a group that's still empty at
    launch time (e.g. the pilot) starts filtering as soon as any rater joins.
    """
    own_group_id = await ensure_participant_group_and_commit(experiment, db)
    others = await _resolve_exclusion_group_ids(excluded_experiment_ids, db)
    # Dedupe while preserving order: if the admin somehow ends up with the
    # current experiment in its own exclusion list, we still send Prolific a
    # single blocklist entry per group.
    result: list[str] = []
    if own_group_id:
        result.append(own_group_id)
    result.extend(others)
    return list(dict.fromkeys(result))


async def _filter_to_existing_experiment_ids(ids: list[int], db: AsyncSession) -> list[int]:
    """Drop IDs whose experiment no longer exists (was deleted), preserving
    order and duplicates of the survivors."""
    if not ids:
        return []
    existing = set(
        (await db.execute(select(Experiment.id).where(Experiment.id.in_(ids)))).scalars()
    )
    return [exp_id for exp_id in ids if exp_id in existing]


async def _resolve_exclusion_group_ids(
    excluded_experiment_ids: list[int],
    db: AsyncSession,
) -> list[str]:
    """For each experiment ID in the exclusion list, return its participant
    group ID, creating the group lazily if the experiment doesn't have one yet.

    Lazy creation is important: even if experiment A has never had a rater, we
    still want to attach A's (empty) group to A*'s blocklist so future entrants
    to A are automatically excluded from A*.

    An ID with no matching experiment is dropped (and logged): the target was
    deleted after it was picked, so there's no group left to block — and no way
    for the admin to unselect a picker row that no longer renders. Raising here
    would wedge the round in an unsaveable state. Genuinely-bogus *new* IDs are
    still rejected upstream by `validate_new_exclusion_targets`; by the time we
    reach this resolver every ID is either already-persisted or already-validated,
    so skipping a missing one is the safe, non-blocking choice.
    """
    if not excluded_experiment_ids:
        return []

    experiments_by_id = {
        exp.id: exp
        for exp in (
            await db.execute(select(Experiment).where(Experiment.id.in_(excluded_experiment_ids)))
        ).scalars()
    }

    group_ids: list[str] = []
    for exp_id in excluded_experiment_ids:
        experiment = experiments_by_id.get(exp_id)
        if experiment is None:
            logger.warning(
                "Excluded experiment not found; skipping",
                extra={"attributes": {"excluded_experiment_id": exp_id}},
            )
            continue
        group_id = await ensure_participant_group_and_commit(experiment, db)
        if group_id:
            group_ids.append(group_id)
    return group_ids


def _is_round_closed(round_: ExperimentRound) -> bool:
    return round_.prolific_study_status in ROUND_TERMINAL_STATUSES


def _build_round_study_name(experiment_name: str, round_number: int) -> str:
    suffix = "Pilot" if round_number == 0 else f"Round {round_number}"
    return f"{experiment_name} - {suffix}"


def _build_round_internal_name(
    experiment_internal_name: str | None, round_number: int
) -> str | None:
    """Per-round Prolific internal_name: includes the round suffix so the
    researcher can disambiguate rounds of the same experiment in Prolific's
    study list. Returns None when no internal name was set on the experiment
    so we don't send an empty field.
    """
    if not experiment_internal_name or not experiment_internal_name.strip():
        return None
    suffix = "Pilot" if round_number == 0 else f"Round {round_number}"
    return f"{experiment_internal_name.strip()} - {suffix}"


async def get_prolific_pricing(db: AsyncSession) -> ProlificPricing | None:
    """Resolve the workspace's fee/VAT rates for pre-launch cost estimates.

    Prolific only exposes the rates on a study, so the most recently created
    round's study acts as the reference (see `get_cached_pricing`). Returns None
    when Prolific is disabled or the rates can't be fetched.
    """
    settings = get_settings()
    if not settings.prolific.enabled:
        return None
    reference_study_id = (
        await db.execute(
            select(ExperimentRound.prolific_study_id).order_by(ExperimentRound.id.desc()).limit(1)
        )
    ).scalar_one_or_none()
    return await get_cached_pricing(
        settings.prolific,
        reference_study_id=reference_study_id,
    )


async def _refresh_round_statuses(rounds: list[ExperimentRound], db: AsyncSession) -> None:
    settings = get_settings()
    if not settings.prolific.enabled:
        return

    changed = False
    for round_ in rounds:
        # A rater still working when the study completed keeps the round
        # refreshing until their submission settles, or the count sticks.
        if (
            round_.prolific_study_status in ROUND_SYNC_SKIP_STATUSES
            and not round_.submissions_in_progress
        ):
            continue
        try:
            prolific_study = await get_study(
                settings=settings.prolific,
                study_id=round_.prolific_study_id,
            )
            status = prolific_study.get("status")
            if not status:
                continue
            updated_status = ProlificStudyStatus(status)
        except Exception:
            logger.warning(
                "Failed to refresh Prolific status for round; using cached status",
                exc_info=True,
                extra={
                    "attributes": {
                        "round_id": round_.id,
                        "study_id": round_.prolific_study_id,
                    }
                },
            )
            continue

        if round_.prolific_study_status != updated_status:
            round_.prolific_study_status = updated_status
            changed = True

        # Capture Prolific's authoritative study cost while we have the study.
        # Refreshes through AWAITING_REVIEW as well, so approving, rejecting or
        # returning submissions during review is reflected; the value settles
        # once the study reaches COMPLETED and polling stops.
        total_cost = prolific_study.get("total_cost")
        if isinstance(total_cost, int) and round_.total_cost != total_cost:
            round_.total_cost = total_cost
            changed = True

        # Submission counts need a second call, so they ride along with the same
        # sync rather than getting their own endpoint: a failure here leaves the
        # last-known counts in place and never blocks the status refresh.
        try:
            counts = await get_study_submission_counts(
                settings=settings.prolific,
                study_id=round_.prolific_study_id,
            )
        except Exception:
            logger.warning(
                "Failed to refresh Prolific submission counts for round; keeping cached counts",
                exc_info=True,
                extra={
                    "attributes": {
                        "round_id": round_.id,
                        "study_id": round_.prolific_study_id,
                    }
                },
            )
            continue

        if (round_.submissions_completed, round_.submissions_in_progress) != (
            counts.completed,
            counts.in_progress,
        ):
            round_.submissions_completed = counts.completed
            round_.submissions_in_progress = counts.in_progress
            changed = True

    if changed:
        await db.commit()


async def refresh_experiment_spend(experiment_id: int, db: AsyncSession) -> int:
    """Fetch every round's Prolific `total_cost` concurrently, store it, and
    return the experiment's total spend in minor units.

    Unlike the status sync, this refreshes terminal rounds too, so already-closed
    rounds get their cost hydrated (the status sync skips them). A round whose
    study can't be fetched keeps its last-known cost. `total_cost` is the study's
    full charge (rewards + Prolific's fee + VAT on that fee), matching the total
    on Prolific's study page; it excludes bonuses paid separately.
    """
    await fetch_experiment_or_404(experiment_id, db)
    settings = get_settings()
    rounds = (
        (
            await db.execute(
                select(ExperimentRound).where(ExperimentRound.experiment_id == experiment_id)
            )
        )
        .scalars()
        .all()
    )

    if settings.prolific.enabled and rounds:

        async def _fetch_cost(round_: ExperimentRound) -> tuple[ExperimentRound, int | None]:
            try:
                study = await get_study(
                    settings=settings.prolific, study_id=round_.prolific_study_id
                )
                total_cost = study.get("total_cost")
                return round_, total_cost if isinstance(total_cost, int) else None
            except Exception:
                logger.warning(
                    "Failed to fetch Prolific cost for round; keeping cached value",
                    exc_info=True,
                    extra={
                        "attributes": {
                            "round_id": round_.id,
                            "study_id": round_.prolific_study_id,
                        }
                    },
                )
                return round_, None

        changed = False
        for round_, total_cost in await asyncio.gather(*(_fetch_cost(r) for r in rounds)):
            if total_cost is not None and round_.total_cost != total_cost:
                round_.total_cost = total_cost
                changed = True
        if changed:
            await db.commit()

    return sum(round_.total_cost or 0 for round_ in rounds)


async def _cleanup_orphaned_study(study_id: str) -> None:
    settings = get_settings()
    if not settings.prolific.enabled:
        return

    try:
        await delete_study(
            settings=settings.prolific,
            study_id=study_id,
        )
    except Exception:
        logger.error(
            "Failed to clean up orphaned Prolific study after local DB failure",
            exc_info=True,
            extra={"attributes": {"study_id": study_id}},
        )


async def _commit_round_creation(
    db: AsyncSession,
    round_: ExperimentRound,
    *,
    conflict_detail: str,
    generic_detail: str,
) -> None:
    db.add(round_)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        await _cleanup_orphaned_study(round_.prolific_study_id)
        raise HTTPException(status_code=409, detail=conflict_detail) from exc
    except Exception as exc:
        await db.rollback()
        await _cleanup_orphaned_study(round_.prolific_study_id)
        logger.error(
            "Failed to save local round record after creating Prolific study",
            exc_info=True,
            extra={"attributes": {"study_id": round_.prolific_study_id}},
        )
        raise HTTPException(status_code=500, detail=generic_detail) from exc


async def _fetch_round_or_404(
    experiment_id: int,
    round_id: int,
    db: AsyncSession,
) -> ExperimentRound:
    round_ = (
        await db.execute(
            select(ExperimentRound).where(
                ExperimentRound.id == round_id,
                ExperimentRound.experiment_id == experiment_id,
            )
        )
    ).scalar_one_or_none()
    if round_ is None:
        raise HTTPException(status_code=404, detail="Experiment round not found")
    return round_


async def _list_round_models(
    experiment_id: int,
    db: AsyncSession,
) -> list[ExperimentRound]:
    return (
        (
            await db.execute(
                select(ExperimentRound)
                .where(ExperimentRound.experiment_id == experiment_id)
                .order_by(ExperimentRound.round_number)
            )
        )
        .scalars()
        .all()
    )


async def _create_prolific_study_for_round(
    experiment: Experiment,
    *,
    round_number: int,
    description: str,
    estimated_completion_time: int,
    reward: int,
    places: int,
    device_compatibility: list[str],
    study_label: str | None,
    screeners: list[str],
    excluded_participant_group_ids: list[str],
) -> dict[str, str]:
    settings = get_settings()
    completion_code = _ensure_completion_code(experiment)
    external_study_url = build_external_study_url(
        site_url=settings.app.site_url,
        experiment_id=experiment.id,
    )

    return await create_study(
        settings=settings.prolific,
        name=_build_round_study_name(experiment.name, round_number),
        internal_name=_build_round_internal_name(experiment.internal_name, round_number),
        description=build_prolific_description(experiment, description),
        external_study_url=external_study_url,
        estimated_completion_time=estimated_completion_time,
        reward=reward,
        total_available_places=places,
        completion_code=completion_code,
        device_compatibility=device_compatibility,
        study_label=study_label,
        screeners=effective_screeners(experiment, screeners),
        excluded_participant_group_ids=excluded_participant_group_ids,
        content_warning=study_requirements(experiment).content_warning,
        content_warning_details=experiment.content_warning_details,
    )


async def calculate_recommendation(
    experiment_id: int,
    db: AsyncSession,
    *,
    include_preview: bool = False,
) -> RecommendationResponse:
    experiment = await fetch_experiment_or_404(experiment_id, db)
    ratings = await fetch_ratings_for_experiment(
        experiment_id,
        db,
        include_preview=include_preview,
    )

    if not ratings:
        return RecommendationResponse(
            avg_time_per_question_seconds=0.0,
            remaining_rating_actions=0,
            total_hours_remaining=0.0,
            recommended_places=0,
            is_complete=False,
        )

    times = [
        (rating.time_submitted - rating.time_started).total_seconds() for rating, _, _ in ratings
    ]
    avg_time = sum(times) / len(times)

    rating_counts: dict[int, int] = {}
    for rating, question, _ in ratings:
        rating_counts[question.id] = rating_counts.get(question.id, 0) + 1

    all_questions = (
        await db.execute(
            select(Question.id, Question.exclusion_key)
            .where(Question.experiment_id == experiment_id)
            .where(Question.id.notin_(parent_question_ids_subquery()))
        )
    ).all()

    target = experiment.num_ratings_per_question
    deficits = [max(0, target - rating_counts.get(qid, 0)) for qid, _ in all_questions]
    remaining_actions = sum(deficits)

    is_complete = remaining_actions == 0
    session_seconds = resolve_session_policy(experiment).duration_seconds
    total_hours = (remaining_actions * avg_time) / session_seconds

    if is_complete:
        recommended_places = 0
    else:
        # A place's useful output is capped twice: by session time, and by
        # the number of distinct units still needing ratings (a rater can
        # rate each question at most once, and at most one question per
        # exclusion_key, so a key's questions count as one unit). And
        # however fast raters are, a unit needing K more ratings needs K
        # distinct raters, so the max per-unit deficit is a hard floor.
        unit_deficits: dict[int | str, int] = {}
        for (qid, key), deficit in zip(all_questions, deficits):
            unit = qid if key is None else key
            unit_deficits[unit] = unit_deficits.get(unit, 0) + deficit
        units_needing_ratings = sum(1 for d in unit_deficits.values() if d > 0)
        max_deficit = max(unit_deficits.values())
        per_place_capacity = float(units_needing_ratings)
        if avg_time > 0:
            per_place_capacity = min(per_place_capacity, session_seconds / avg_time)
        recommended_places = max(
            math.ceil(remaining_actions / per_place_capacity),
            max_deficit,
        )

    return RecommendationResponse(
        avg_time_per_question_seconds=round(avg_time, 2),
        remaining_rating_actions=remaining_actions,
        total_hours_remaining=round(total_hours, 2),
        recommended_places=recommended_places,
        is_complete=is_complete,
    )


async def run_pilot_study(
    experiment_id: int,
    payload: PilotStudyCreate,
    db: AsyncSession,
    *,
    requested_by: str | None = None,
) -> ExperimentRoundResponse:
    settings = get_settings()
    if not settings.prolific.enabled:
        raise HTTPException(status_code=400, detail="Prolific integration is not enabled")

    experiment = await fetch_experiment_or_404(experiment_id, db)
    existing_rounds = await _list_round_models(experiment_id, db)
    if existing_rounds:
        raise HTTPException(
            status_code=400,
            detail="A pilot study has already been run for this experiment",
        )
    question_count = await assert_launch_ready(experiment, db)
    # The soft gate after the hard one (docs/pilot-check.md).
    gate = await gate_for(
        experiment,
        db,
        acknowledged=payload.acknowledge_pilot_check,
        admin_email=requested_by,
        question_count=question_count,
    )

    excluded_experiment_ids = list(payload.excluded_experiment_ids)
    # Pilot creation is the first write for this experiment's exclusion list —
    # every listed target is "new", so all must be FINISHED or on this
    # experiment's dataset. Grandfathering only kicks in on subsequent edits
    # when IDs were already present.
    await validate_new_exclusion_targets(
        experiment,
        excluded_experiment_ids,
        previously_allowed_ids=[],
        db=db,
    )

    try:
        # Inside the try: building the blocklist lazily creates participant
        # groups on Prolific (this experiment's own, and any excluded sibling's
        # that has none yet, which the card prefill makes common), so a failure
        # there is a Prolific failure too, reported the same way.
        blocklist_group_ids = await _build_round_blocklist_group_ids(
            experiment, excluded_experiment_ids, db
        )
        result = await _create_prolific_study_for_round(
            experiment,
            round_number=0,
            description=payload.description,
            estimated_completion_time=payload.estimated_completion_time,
            reward=payload.reward,
            places=payload.pilot_places,
            device_compatibility=payload.device_compatibility,
            study_label=payload.study_label,
            screeners=list(payload.screeners),
            excluded_participant_group_ids=blocklist_group_ids,
        )
    except HTTPException:
        raise
    except ProlificAPIError as exc:
        logger.error(
            "Failed to create pilot Prolific study",
            extra={
                "attributes": {
                    "experiment_id": experiment_id,
                    "prolific_status": exc.status_code,
                    "prolific_body": exc.body,
                }
            },
        )
        raise HTTPException(
            status_code=502,
            detail=_prolific_error_detail("Failed to create study on Prolific.", exc),
        )
    except Exception:
        logger.error(
            "Failed to create pilot Prolific study",
            exc_info=True,
            extra={"attributes": {"experiment_id": experiment_id}},
        )
        raise HTTPException(
            status_code=502,
            detail="Failed to create study on Prolific. Please check your API token and try again.",
        )

    round_ = ExperimentRound(
        experiment_id=experiment_id,
        round_number=0,
        prolific_study_id=result["id"],
        prolific_study_status=ProlificStudyStatus(result.get("status", "UNPUBLISHED")),
        description=payload.description,
        estimated_completion_time=payload.estimated_completion_time,
        reward=payload.reward,
        device_compatibility=json.dumps(payload.device_compatibility),
        study_label=payload.study_label,
        screeners=json.dumps(list(payload.screeners)),
        excluded_experiment_ids=json.dumps(excluded_experiment_ids),
        places_requested=payload.pilot_places,
        pilot_check_run_id=gate.run_id,
        pilot_check_acknowledged_by=gate.acknowledged_by,
    )
    await _commit_round_creation(
        db,
        round_,
        conflict_detail="A pilot study has already been run for this experiment",
        generic_detail="Failed to save pilot study after creating it on Prolific. Please try again.",
    )
    await db.refresh(round_)

    logger.info(
        "Prolific pilot study created",
        extra={
            "attributes": {
                "experiment_id": experiment_id,
                "round_id": round_.id,
                "study_id": round_.prolific_study_id,
            }
        },
    )
    return _build_round_response(round_)


async def run_experiment_round(
    experiment_id: int,
    payload: ExperimentRoundCreate,
    db: AsyncSession,
    *,
    requested_by: str | None = None,
) -> ExperimentRoundResponse:
    settings = get_settings()
    if not settings.prolific.enabled:
        raise HTTPException(status_code=400, detail="Prolific integration is not enabled")

    experiment = await fetch_experiment_or_404(experiment_id, db)
    await assert_not_preview_testing(experiment, db, "launch a new round")
    if experiment.status == ExperimentStatus.FINISHED:
        raise HTTPException(
            status_code=400,
            detail="Cannot launch new rounds: experiment is finished.",
        )
    rounds = await _list_round_models(experiment_id, db)
    if not rounds:
        raise HTTPException(
            status_code=400,
            detail="Run a pilot study first before launching a main round",
        )

    pilot_round = rounds[0]
    latest_round = rounds[-1]
    if not _is_round_closed(latest_round):
        raise HTTPException(
            status_code=400,
            detail="Close the previous round before launching a new round",
        )

    next_round_number = latest_round.round_number + 1
    # Config is frozen after the first main round, so a run made before the
    # pilot stays valid here; the gate still catches a never-run or stale one.
    gate = await gate_for(
        experiment,
        db,
        acknowledged=payload.acknowledge_pilot_check,
        admin_email=requested_by,
        question_count=await fetch_total_questions_for_experiment(experiment.id, db),
    )
    device_compatibility = _parse_device_compatibility(pilot_round.device_compatibility)
    screeners = _parse_screeners(pilot_round.screeners)
    excluded_experiment_ids = _parse_excluded_experiment_ids(pilot_round.excluded_experiment_ids)

    try:
        # Inside the try, as in run_pilot_study: the blocklist may create
        # participant groups on Prolific.
        blocklist_group_ids = await _build_round_blocklist_group_ids(
            experiment, excluded_experiment_ids, db
        )
        result = await _create_prolific_study_for_round(
            experiment,
            round_number=next_round_number,
            description=pilot_round.description,
            estimated_completion_time=pilot_round.estimated_completion_time,
            reward=pilot_round.reward,
            places=payload.places,
            device_compatibility=device_compatibility,
            study_label=pilot_round.study_label,
            screeners=screeners,
            excluded_participant_group_ids=blocklist_group_ids,
        )
    except HTTPException:
        raise
    except ProlificAPIError as exc:
        logger.error(
            "Failed to create experiment round Prolific study",
            extra={
                "attributes": {
                    "experiment_id": experiment_id,
                    "round_number": next_round_number,
                    "prolific_status": exc.status_code,
                    "prolific_body": exc.body,
                }
            },
        )
        raise HTTPException(
            status_code=502,
            detail=_prolific_error_detail("Failed to create round on Prolific.", exc),
        )
    except Exception:
        logger.error(
            "Failed to create experiment round Prolific study",
            exc_info=True,
            extra={
                "attributes": {
                    "experiment_id": experiment_id,
                    "round_number": next_round_number,
                }
            },
        )
        raise HTTPException(
            status_code=502,
            detail="Failed to create study on Prolific. Please check your API token and try again.",
        )

    round_ = ExperimentRound(
        experiment_id=experiment_id,
        round_number=next_round_number,
        prolific_study_id=result["id"],
        prolific_study_status=ProlificStudyStatus(result.get("status", "UNPUBLISHED")),
        description=pilot_round.description,
        estimated_completion_time=pilot_round.estimated_completion_time,
        reward=pilot_round.reward,
        device_compatibility=pilot_round.device_compatibility,
        study_label=pilot_round.study_label,
        screeners=pilot_round.screeners,
        excluded_experiment_ids=pilot_round.excluded_experiment_ids,
        places_requested=payload.places,
        pilot_check_run_id=gate.run_id,
        pilot_check_acknowledged_by=gate.acknowledged_by,
    )
    await _commit_round_creation(
        db,
        round_,
        conflict_detail="A round with this number already exists for this experiment",
        generic_detail="Failed to save round after creating it on Prolific. Please try again.",
    )
    await db.refresh(round_)

    logger.info(
        "Prolific experiment round created",
        extra={
            "attributes": {
                "experiment_id": experiment_id,
                "round_number": next_round_number,
                "round_id": round_.id,
                "study_id": round_.prolific_study_id,
            }
        },
    )
    return _build_round_response(round_)


async def _refresh_study_description(
    *,
    settings,
    experiment: Experiment,
    round_: ExperimentRound,
    experiment_id: int,
    round_id: int,
    db: AsyncSession,
) -> None:
    """Resend the listing fields that derive from experiment config, so they
    match what the experiment says at the moment it goes live: the
    description's time-limit note and content warning, Prolific's warning
    fields, and the filters (which carry the forced prescreener).

    Fatal on failure, deliberately: publishing a listing that promises raters a
    different amount of time than they will get is worse than not publishing.
    The admin can retry once Prolific is reachable.
    """
    # Warning fields and filters are resent unconditionally: a study created
    # with a warning and downgraded to none before publish must lose the
    # warning and the forced prescreener on Prolific too.
    fields: dict = {
        "description": build_prolific_description(experiment, round_.description),
        **build_content_warning_fields(
            study_requirements(experiment).content_warning,
            experiment.content_warning_details,
            clear_when_none=True,
        ),
    }
    try:
        # Inside the try: the blocklist may create participant groups on
        # Prolific, and a failure there is a 502 like any other Prolific error.
        blocklist_group_ids = await _build_round_blocklist_group_ids(
            experiment,
            _parse_excluded_experiment_ids(round_.excluded_experiment_ids),
            db,
        )
        fields["filters"] = build_screener_filters(
            effective_screeners(experiment, _parse_screeners(round_.screeners))
        ) + build_exclusion_filters(blocklist_group_ids)
        await update_study(
            settings=settings.prolific,
            study_id=round_.prolific_study_id,
            fields=fields,
        )
    except Exception as exc:
        logger.error(
            "Failed to refresh study description before publishing",
            exc_info=True,
            extra={
                "attributes": {
                    "experiment_id": experiment_id,
                    "round_id": round_id,
                    "study_id": round_.prolific_study_id,
                }
            },
        )
        raise HTTPException(
            status_code=502,
            detail=_prolific_error_detail(
                "Failed to refresh the study description before publishing.", exc
            )
            if isinstance(exc, ProlificAPIError)
            else "Failed to refresh the study description before publishing. Please try again.",
        ) from exc


async def publish_experiment_round(
    experiment_id: int,
    round_id: int,
    db: AsyncSession,
) -> dict[str, str]:
    settings = get_settings()
    if not settings.prolific.enabled:
        raise HTTPException(status_code=400, detail="Prolific integration is not enabled")

    experiment = await fetch_experiment_or_404(experiment_id, db)
    round_ = await _fetch_round_or_404(experiment_id, round_id, db)
    if round_.prolific_study_status != ProlificStudyStatus.UNPUBLISHED:
        raise HTTPException(
            status_code=400,
            detail="Only unpublished rounds can be published",
        )
    # A draft made before the tag went on still never goes live.
    await assert_not_preview_testing(experiment, db, "publish")

    # The time-limit note was generated when the round was created, and the
    # session length stays editable until the first publish flips the
    # experiment out of DRAFT. So between those two moments the description
    # sitting on Prolific can describe a session length that no longer applies.
    # Regenerate it here: publishing is the moment the listing becomes visible,
    # and after it the experiment is locked, so this is the last point drift is
    # possible.
    #
    # Only while the experiment is still unlocked. Once it is not, the length
    # cannot have changed and a round's own description edits already went out
    # with the note applied, so the resend would be byte-identical — and every
    # extra Prolific call is another way for a publish to fail.
    pending_pin: PendingPin | None = None
    if not is_locked(experiment):
        # Read and check the consent (and debrief) versions this publish will
        # pin, so an unreadable source refuses the publish before anything
        # goes out to Prolific. The pin itself is written only once the study
        # is live, with the status flip below.
        pending_pin = await prepare_terms_pin(experiment, db)
        await _refresh_study_description(
            settings=settings,
            experiment=experiment,
            round_=round_,
            experiment_id=experiment_id,
            round_id=round_id,
            db=db,
        )

    try:
        result = await publish_study(
            settings=settings.prolific,
            study_id=round_.prolific_study_id,
        )
    except ProlificAPIError as exc:
        logger.error(
            "Failed to publish Prolific study",
            extra={
                "attributes": {
                    "experiment_id": experiment_id,
                    "round_id": round_id,
                    "study_id": round_.prolific_study_id,
                    "prolific_status": exc.status_code,
                    "prolific_body": exc.body,
                }
            },
        )
        raise HTTPException(
            status_code=502,
            detail=_prolific_error_detail("Failed to publish study on Prolific.", exc),
        )
    except Exception:
        logger.error(
            "Failed to publish Prolific study",
            exc_info=True,
            extra={
                "attributes": {
                    "experiment_id": experiment_id,
                    "round_id": round_id,
                    "study_id": round_.prolific_study_id,
                }
            },
        )
        raise HTTPException(
            status_code=502,
            detail="Failed to publish study on Prolific. Please try again.",
        )

    round_.prolific_study_status = ProlificStudyStatus(
        result.get("status", ProlificStudyStatus.ACTIVE.value)
    )
    # First published round transitions the experiment out of DRAFT and freezes
    # its config — participants may start rating any moment. Applies uniformly
    # to pilot and main rounds; the pilot IS the first "we're live" study.
    # Idempotent: LAUNCH stays LAUNCH on subsequent publishes. The terms pin
    # lands in the same transaction so every rater of this experiment sees
    # the versions it went live with.
    await apply_terms_pin(experiment, pending_pin, db)
    if experiment.status == ExperimentStatus.DRAFT:
        experiment.status = ExperimentStatus.LAUNCH
    await db.commit()

    logger.info(
        "Prolific study published",
        extra={
            "attributes": {
                "experiment_id": experiment_id,
                "round_id": round_id,
                "study_id": round_.prolific_study_id,
            }
        },
    )
    return {"message": "Study published on Prolific", "status": round_.prolific_study_status}


async def discard_experiment_round(
    experiment_id: int,
    round_id: int,
    db: AsyncSession,
) -> dict[str, str]:
    """Delete an UNPUBLISHED round + its Prolific draft study.

    Guards to UNPUBLISHED only — published/active/closed rounds have
    participant data or history and shouldn't be silently removed. If the
    researcher wants those gone they can delete the whole experiment.
    """
    settings = get_settings()
    if not settings.prolific.enabled:
        raise HTTPException(status_code=400, detail="Prolific integration is not enabled")

    await fetch_experiment_or_404(experiment_id, db)
    round_ = await _fetch_round_or_404(experiment_id, round_id, db)
    if round_.prolific_study_status != ProlificStudyStatus.UNPUBLISHED:
        raise HTTPException(
            status_code=400,
            detail="Only unpublished rounds can be discarded",
        )

    study_id = round_.prolific_study_id
    await db.delete(round_)
    await db.commit()

    # Best-effort: remove the orphan draft study from Prolific too. Local
    # delete already committed, so a Prolific failure is only a manual cleanup
    # in the researcher's dashboard.
    try:
        await delete_study(settings=settings.prolific, study_id=study_id)
        logger.info(
            "Prolific draft study deleted",
            extra={"attributes": {"study_id": study_id}},
        )
    except Exception:
        logger.warning(
            "Failed to delete Prolific draft study after discard",
            exc_info=True,
            extra={"attributes": {"study_id": study_id}},
        )

    return {"message": "Round discarded"}


_PROLIFIC_FIELD_MAP = {
    "estimated_completion_time": "estimated_completion_time",
    "reward": "reward",
    "places": "total_available_places",
}


async def update_experiment_round(
    experiment_id: int,
    round_id: int,
    payload: ExperimentRoundUpdate,
    db: AsyncSession,
) -> ExperimentRoundResponse:
    settings = get_settings()
    if not settings.prolific.enabled:
        raise HTTPException(status_code=400, detail="Prolific integration is not enabled")

    if not payload.has_any():
        raise HTTPException(
            status_code=400,
            detail="Provide at least one field to update.",
        )

    experiment = await fetch_experiment_or_404(experiment_id, db)
    round_ = await _fetch_round_or_404(experiment_id, round_id, db)
    if round_.prolific_study_status != ProlificStudyStatus.UNPUBLISHED:
        raise HTTPException(
            status_code=400,
            detail="Only unpublished rounds can be edited",
        )

    prolific_fields: dict = {}
    for src, dst in _PROLIFIC_FIELD_MAP.items():
        value = getattr(payload, src)
        if value is not None:
            prolific_fields[dst] = value
    if payload.device_compatibility is not None:
        prolific_fields["device_compatibility"] = payload.device_compatibility
    if payload.description is not None:
        # Convert markdown to Prolific's HTML subset on the wire, but keep
        # the raw markdown in our DB so editors see what they typed.
        prolific_fields["description"] = build_prolific_description(experiment, payload.description)
    if payload.study_label is not None:
        prolific_fields["study_labels"] = [payload.study_label]
    # `filters` on Prolific is a full replacement, so we always rebuild the
    # combined screener + exclusion filter list when either side changes.
    rebuild_filters = payload.screeners is not None or payload.excluded_experiment_ids is not None
    if rebuild_filters:
        screeners = (
            list(payload.screeners)
            if payload.screeners is not None
            else _parse_screeners(round_.screeners)
        )
        previously_allowed_ids = _parse_excluded_experiment_ids(round_.excluded_experiment_ids)
        excluded_ids = (
            list(payload.excluded_experiment_ids)
            if payload.excluded_experiment_ids is not None
            else previously_allowed_ids
        )
        # New targets on this write must be FINISHED or on this experiment's
        # dataset. IDs already present on this round are grandfathered: they
        # were legal when set and the target experiment's later state change
        # shouldn't retroactively invalidate them.
        if payload.excluded_experiment_ids is not None:
            await validate_new_exclusion_targets(
                experiment,
                excluded_ids,
                previously_allowed_ids=previously_allowed_ids,
                db=db,
            )
        # Drop targets whose experiment has since been deleted. The picker can't
        # render an unselectable ghost, so without this a stale ID would wedge
        # the round in an unsaveable state. Filtering here also self-heals the
        # persisted list below so the ghost is gone for good after one save.
        excluded_ids = await _filter_to_existing_experiment_ids(excluded_ids, db)

    try:
        if rebuild_filters:
            # Inside the try, as in run_pilot_study: the blocklist may create
            # participant groups on Prolific.
            exclusion_filters = build_exclusion_filters(
                await _build_round_blocklist_group_ids(experiment, excluded_ids, db)
            )
            prolific_fields["filters"] = (
                build_screener_filters(effective_screeners(experiment, screeners))
                + exclusion_filters
            )
        await update_study(
            settings=settings.prolific,
            study_id=round_.prolific_study_id,
            fields=prolific_fields,
        )
    except HTTPException:
        raise
    except ProlificAPIError as exc:
        logger.error(
            "Failed to update Prolific study",
            extra={
                "attributes": {
                    "experiment_id": experiment_id,
                    "round_id": round_id,
                    "study_id": round_.prolific_study_id,
                    "fields_updated": sorted(prolific_fields.keys()),
                    "prolific_status": exc.status_code,
                    "prolific_body": exc.body,
                }
            },
        )
        raise HTTPException(
            status_code=502,
            detail=_prolific_error_detail("Failed to update study on Prolific.", exc),
        )
    except Exception:
        logger.error(
            "Failed to update Prolific study",
            exc_info=True,
            extra={
                "attributes": {
                    "experiment_id": experiment_id,
                    "round_id": round_id,
                    "study_id": round_.prolific_study_id,
                    "fields_updated": sorted(prolific_fields.keys()),
                }
            },
        )
        raise HTTPException(
            status_code=502,
            detail="Failed to update study on Prolific. Please try again.",
        )

    if payload.description is not None:
        round_.description = payload.description
    if payload.estimated_completion_time is not None:
        round_.estimated_completion_time = payload.estimated_completion_time
    if payload.reward is not None:
        round_.reward = payload.reward
    if payload.places is not None:
        round_.places_requested = payload.places
    if payload.device_compatibility is not None:
        round_.device_compatibility = json.dumps(payload.device_compatibility)
    if payload.study_label is not None:
        round_.study_label = payload.study_label
    if payload.screeners is not None:
        round_.screeners = json.dumps(list(payload.screeners))
    if payload.excluded_experiment_ids is not None:
        # `excluded_ids` was filtered to existing experiments above, so any
        # deleted target is stripped from what we store.
        round_.excluded_experiment_ids = json.dumps(excluded_ids)
    await db.commit()
    await db.refresh(round_)

    logger.info(
        "Prolific study updated",
        extra={
            "attributes": {
                "experiment_id": experiment_id,
                "round_id": round_id,
                "study_id": round_.prolific_study_id,
                "fields_updated": sorted(prolific_fields.keys()),
            }
        },
    )
    return _build_round_response(round_)


async def close_experiment_round(
    experiment_id: int,
    round_id: int,
    db: AsyncSession,
) -> dict[str, str]:
    settings = get_settings()
    if not settings.prolific.enabled:
        raise HTTPException(status_code=400, detail="Prolific integration is not enabled")

    await fetch_experiment_or_404(experiment_id, db)
    round_ = await _fetch_round_or_404(experiment_id, round_id, db)
    if _is_round_closed(round_):
        raise HTTPException(status_code=400, detail="This round is already closed")

    try:
        result = await stop_study(
            settings=settings.prolific,
            study_id=round_.prolific_study_id,
        )
    except ProlificAPIError as exc:
        logger.error(
            "Failed to close Prolific study",
            extra={
                "attributes": {
                    "experiment_id": experiment_id,
                    "round_id": round_id,
                    "study_id": round_.prolific_study_id,
                    "prolific_status": exc.status_code,
                    "prolific_body": exc.body,
                }
            },
        )
        raise HTTPException(
            status_code=502,
            detail=_prolific_error_detail("Failed to close study on Prolific.", exc),
        )
    except Exception:
        logger.error(
            "Failed to close Prolific study",
            exc_info=True,
            extra={
                "attributes": {
                    "experiment_id": experiment_id,
                    "round_id": round_id,
                    "study_id": round_.prolific_study_id,
                }
            },
        )
        raise HTTPException(
            status_code=502,
            detail="Failed to close study on Prolific. Please try again.",
        )

    status = result.get("status")
    if not status:
        raise HTTPException(
            status_code=502,
            detail="Unexpected response from Prolific when closing the study.",
        )

    round_.prolific_study_status = ProlificStudyStatus(status)
    await db.commit()

    logger.info(
        "Prolific round closed",
        extra={
            "attributes": {
                "experiment_id": experiment_id,
                "round_id": round_id,
                "study_id": round_.prolific_study_id,
            }
        },
    )
    return {"message": "Round closed on Prolific", "status": round_.prolific_study_status}


async def list_experiment_rounds(
    experiment_id: int,
    db: AsyncSession,
) -> list[ExperimentRoundResponse]:
    await fetch_experiment_or_404(experiment_id, db)
    rounds = await _list_round_models(experiment_id, db)
    await _refresh_round_statuses(rounds, db)
    return [_build_round_response(round_) for round_ in rounds]
