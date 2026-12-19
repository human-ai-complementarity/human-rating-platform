from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import islice
from typing import Any

from sqlalchemy import ColumnElement, Select, and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from config import get_settings
from models import (
    StudyFlag,
    Dataset,
    Experiment,
    ExperimentGroup,
    ExperimentRound,
    ExperimentStatus,
    ExperimentTag,
    Question,
    Rating,
    Rater,
    Tag,
    Upload,
)
from schemas import (
    EXPERIMENT_PAGE_DEFAULT_LIMIT,
    ArchivedScope,
    ExperimentCreate,
    ExperimentDuplicateResponse,
    ExperimentListCounts,
    ExperimentPage,
    ExperimentResponse,
    ExperimentSort,
    ExperimentUpdate,
    WaveWarning,
)
from .dataset_card import card_values_from_row
from .mappers import build_experiment_response
from fastapi import HTTPException
from .groups import (
    GroupSnapshot,
    fetch_group_or_404,
    fetch_group_snapshot,
    fetch_group_snapshots,
)
from .tags import (
    fetch_tag_names_by_experiment,
    fetch_tag_names_for_experiment,
    set_experiment_tags,
)
from .prolific import delete_study
from .question_inserts import insert_questions_in_batches
from services.pilot_check.summary import summaries_for, summary_for

from .status import (
    assert_can_finish,
    compute_attention_reason,
    is_locked,
    needs_attention_clause,
)
from services.assistance.methods.human_as_a_tool.method import MAX_NUM_SAMPLES
from services.assistance.model_resolution import (
    ASSISTANCE_MODELS_KEY,
    RELOAD_HINT,
    instrument_model_keys,
    validate_model_entry,
    reject_removed_model_key,
    reject_role_models_key,
    same_entry,
    validate_model_id,
)
from services.assistance.registry import assisted_methods, get_method
from services.queries import parent_question_ids_subquery
from services.terms import fetch_terms_refs, parse_flags, validate_terms_config
from .study_names import (
    EXTERNAL_PLACEHOLDERS,
    numbered_variants,
    render_study_name,
)
from .waves import CURRENT_WAVE, normalize_wave_token
from .queries import (
    fetch_experiment_or_404,
    fetch_total_questions_for_experiment,
    fetch_total_ratings_for_experiment,
)

logger = logging.getLogger(__name__)


# --- Dataset card inheritance (#96) ---------------------------------------
# The card is a template, not a live binding: what it supplies — the study
# name templates and the ratings target — is copied onto the row here, at
# create, and the config lock freezes it at launch.
#
# What the card does not supply is the dataset's own presentation (rater
# instructions, prompt prefix/suffix, system prompt, Prolific pool) or the
# wave's assistance models. The pipeline stamps those into the export and the
# upload applies them, which only works because nothing writes them first:
# `_apply_meta_to_experiment` never overwrites a populated value, so anything
# inherited at create — always strictly before any upload — would have turned
# the authoritative one into a discarded `meta_conflict`. Precedence is
# payload > card > upload meta over what remains, with PATCH the deliberate
# override while DRAFT.


@dataclass(frozen=True)
class _GroupCard:
    """A group's dataset card, plus what its name templates can interpolate."""

    values: dict[str, Any]
    context: dict[str, str]


async def fetch_card_for_group(group_id: int | None, db: AsyncSession) -> _GroupCard | None:
    """Card values for a group's dataset, or None when ungrouped."""
    if group_id is None:
        return None
    group = await fetch_group_or_404(group_id, db)
    dataset = await db.get(Dataset, group.dataset_id)
    if dataset is None:
        return None
    return _GroupCard(
        values=card_values_from_row(dataset),
        context={"dataset": dataset.name, "wave": group.wave},
    )


# Candidate internal names checked per query; one batch almost always settles it.
_NAME_BATCH = 20


async def _unused_internal_name(name: str, db: AsyncSession) -> str:
    """`name`, or its first " (N)" variant no experiment's internal_name uses.

    Only those candidates are queried, a batch at a time.
    """
    variants = numbered_variants(name)
    while True:
        batch = list(islice(variants, _NAME_BATCH))
        result = await db.execute(
            select(Experiment.internal_name).where(Experiment.internal_name.in_(batch))
        )
        taken = set(result.scalars().all())
        for candidate in batch:
            if candidate not in taken:
                return candidate


async def _resolve_names(
    payload: ExperimentCreate,
    card: _GroupCard | None,
    db: AsyncSession,
) -> tuple[str, str | None]:
    """Experiment name / internal name, from the payload or the card templates.

    An explicit payload value always wins; the card only fills a blank. The
    public name is the card's fixed text, shared by every arm; a rendered
    internal name is numbered when another experiment already has it.
    """
    name = (payload.name or "").strip()
    internal_name = (payload.internal_name or "").strip() or None
    context = dict(card.context) if card else {}
    context["method"] = payload.assistance_method

    if not name and card and card.values.get("external_study_name"):
        name = render_study_name(
            card.values["external_study_name"],
            context=context,
            field="external_study_name",
            allowed=EXTERNAL_PLACEHOLDERS,
        )
    if not name:
        raise HTTPException(
            status_code=400,
            detail=(
                "Experiment name is required: none was supplied and the dataset card "
                "for this group does not declare an external_study_name template."
            ),
        )

    if internal_name is None and card and card.values.get("internal_study_name"):
        rendered = render_study_name(
            card.values["internal_study_name"],
            context=context,
            field="internal_study_name",
        )
        internal_name = await _unused_internal_name(rendered, db)
    return name, internal_name


async def create_experiment(
    payload: ExperimentCreate,
    db: AsyncSession,
) -> ExperimentResponse:
    try:
        get_method(payload.assistance_method)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    group_id = payload.group_id
    card = await fetch_card_for_group(group_id, db)
    name, internal_name = await _resolve_names(payload, card, db)

    ratings_target = payload.num_ratings_per_question
    if "num_ratings_per_question" not in payload.model_fields_set and card:
        ratings_target = card.values.get("num_ratings_per_question") or ratings_target

    # The models are not inherited here. They are the wave's, and the wave's
    # copy lives in the pipeline — it reaches us stamped into the export's
    # `dataset_meta` and is pinned by the upload. Only an explicit payload
    # `assistance_models` pins one at create; it is validated because a bad id
    # degrades to silent no-assistance rather than to an error.
    assistance_params = dict(payload.assistance_params or {}) or None
    if assistance_params:
        reject_removed_model_key(assistance_params, where="assistance_params", hint=RELOAD_HINT)
        reject_role_models_key(assistance_params, where="assistance_params")
        _validate_changed_models({}, assistance_params)
        _validate_changed_num_samples({}, assistance_params)

    db_experiment = Experiment(
        name=name,
        internal_name=internal_name,
        num_ratings_per_question=ratings_target,
        session_duration_minutes=payload.session_duration_minutes,
        prolific_completion_url=payload.prolific_completion_url,
        assistance_method=payload.assistance_method,
        assistance_params=json.dumps(assistance_params) if assistance_params else None,
        group_id=group_id,
        study_flags=_flag_values(payload.study_flags),
        content_warning_details=(payload.content_warning_details or "").strip() or None,
        forbid_outside_tools=payload.forbid_outside_tools,
    )
    validate_terms_config(db_experiment)
    db.add(db_experiment)
    await db.flush()
    tag_names = await set_experiment_tags(db_experiment.id, payload.tags, db)
    await db.commit()
    await db.refresh(db_experiment)

    logger.info(
        "Experiment created",
        extra={
            "attributes": {
                "experiment_id": db_experiment.id,
                "experiment_name": db_experiment.name,
            }
        },
    )
    return build_experiment_response(
        db_experiment,
        question_count=0,
        rating_count=0,
        group=await fetch_group_snapshot(db_experiment.group_id, db),
        tags=tag_names,
        pilot_check=await summary_for(db_experiment, question_count=0, db=db),
    )


def _experiment_rows_select() -> tuple[Select, ColumnElement[int]]:
    """`(Experiment, question_count, rating_count)` rows, unfiltered, plus the
    rating-count column for ordering by it.

    `question_count` skips parent rows (header-only, never served);
    `rating_count` counts every rating, preview ones included, as the list
    has always shown it.
    """
    question_counts = (
        select(
            Question.experiment_id,
            func.count(Question.id).label("question_count"),
        )
        .where(Question.id.notin_(parent_question_ids_subquery()))
        .group_by(Question.experiment_id)
        .subquery()
    )

    rating_counts = (
        select(
            Question.experiment_id,
            func.count(Rating.id).label("rating_count"),
        )
        .join(Rating, Rating.question_id == Question.id)
        .group_by(Question.experiment_id)
        .subquery()
    )

    rating_count = func.coalesce(rating_counts.c.rating_count, 0)
    stmt = (
        select(
            Experiment,
            func.coalesce(question_counts.c.question_count, 0).label("question_count"),
            rating_count.label("rating_count"),
        )
        .outerjoin(question_counts, Experiment.id == question_counts.c.experiment_id)
        .outerjoin(rating_counts, Experiment.id == rating_counts.c.experiment_id)
    )
    return stmt, rating_count


def _like_pattern(search: str) -> str:
    """Case-insensitive substring pattern for `ilike(..., escape="\\")`.

    `%`/`_` are escaped so a literal search term can't act as a wildcard.
    """
    term = search.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{term}%"


async def list_experiments(
    skip: int,
    limit: int,
    db: AsyncSession,
    archived: bool = False,
    include_archived: bool = False,
    status: ExperimentStatus | None = None,
    search: str | None = None,
    ids: list[int] | None = None,
    group_id: int | None = None,
    dataset_id: int | None = None,
    wave: str | None = None,
    tag: str | None = None,
) -> list[ExperimentResponse]:
    stmt, _ = _experiment_rows_select()

    # An explicit id set is a targeted batch fetch: return exactly those rows
    # regardless of archived state (the caller already knows what it wants).
    if ids is not None:
        stmt = stmt.where(Experiment.id.in_(ids))

    # `include_archived` (used by the client-side-filtered dashboard) returns
    # both active and archived rows; otherwise the `archived` flag selects one.
    # Skipped for id-batch fetches so an archived id in the set still resolves.
    if ids is None and not include_archived:
        stmt = stmt.where(
            Experiment.archived_at.is_not(None) if archived else Experiment.archived_at.is_(None)
        )

    if status is not None:
        stmt = stmt.where(Experiment.status == status)

    if group_id is not None:
        stmt = stmt.where(Experiment.group_id == group_id)
    if dataset_id is not None or wave is not None:
        stmt = stmt.join(ExperimentGroup, Experiment.group_id == ExperimentGroup.id)
        if dataset_id is not None:
            stmt = stmt.where(ExperimentGroup.dataset_id == dataset_id)
        if wave is not None:
            stmt = stmt.where(ExperimentGroup.wave == normalize_wave_token(wave))

    if tag and tag.strip():
        stmt = stmt.where(
            Experiment.id.in_(
                select(ExperimentTag.experiment_id)
                .join(Tag, Tag.id == ExperimentTag.tag_id)
                .where(func.lower(Tag.name) == tag.strip().lower())
            )
        )

    # Case-insensitive substring match against either the public or internal name.
    if search and search.strip():
        pattern = _like_pattern(search)
        stmt = stmt.where(
            or_(
                Experiment.name.ilike(pattern, escape="\\"),
                Experiment.internal_name.ilike(pattern, escape="\\"),
            )
        )

    # `id` breaks created_at ties so skip/limit pages never overlap or skip rows.
    stmt = stmt.order_by(Experiment.created_at.desc(), Experiment.id.desc())
    # An explicit id batch is already bounded by the caller's id list, so return
    # exactly those rows (per the endpoint contract) instead of paginating and
    # silently truncating a batch larger than `limit`.
    if ids is None:
        stmt = stmt.offset(skip).limit(limit)
    rows = (await db.execute(stmt)).all()

    return await _build_experiment_responses(list(rows), db)


# --- Paged list (GET /admin/experiments/page) ---------------------------
# Filters split in two. The scope filters (group, wave, dataset, tag, method,
# search) narrow every number the endpoint returns. The selection filters
# (status, archived, needs_attention) are what a list's tabs pick between, so
# they narrow `items` and `total` but not `counts`: each tab can show what
# picking it would return. Everything, needs_attention included, is SQL, so
# `total` and `counts` are exact without loading any row beyond the page.


def _page_scope_filters(
    *,
    group_id: int | None,
    ungrouped: bool,
    wave: str | None,
    dataset_id: int | None,
    tag: str | None,
    assistance_method: str | None,
    search: str | None,
) -> list[ColumnElement[bool]]:
    filters: list[ColumnElement[bool]] = []
    if group_id is not None:
        filters.append(Experiment.group_id == group_id)
    if ungrouped:
        filters.append(Experiment.group_id.is_(None))

    group_filters = []
    if dataset_id is not None:
        group_filters.append(ExperimentGroup.dataset_id == dataset_id)
    if wave and wave.strip():
        group_filters.append(ExperimentGroup.wave == normalize_wave_token(wave))
    if group_filters:
        filters.append(Experiment.group_id.in_(select(ExperimentGroup.id).where(*group_filters)))

    if tag and tag.strip():
        filters.append(
            Experiment.id.in_(
                select(ExperimentTag.experiment_id)
                .join(Tag, Tag.id == ExperimentTag.tag_id)
                .where(func.lower(Tag.name) == tag.strip().lower())
            )
        )
    if assistance_method and assistance_method.strip():
        filters.append(Experiment.assistance_method == assistance_method.strip())

    # Everything the dashboard's own search box matches: both names, the
    # group's name, its dataset's name and any tag, each a case-insensitive
    # substring.
    if search and search.strip():
        pattern = _like_pattern(search)
        matching_groups = (
            select(ExperimentGroup.id)
            .join(Dataset, Dataset.id == ExperimentGroup.dataset_id)
            .where(
                or_(
                    ExperimentGroup.name.ilike(pattern, escape="\\"),
                    Dataset.name.ilike(pattern, escape="\\"),
                )
            )
        )
        matching_tags = (
            select(ExperimentTag.experiment_id)
            .join(Tag, Tag.id == ExperimentTag.tag_id)
            .where(Tag.name.ilike(pattern, escape="\\"))
        )
        filters.append(
            or_(
                Experiment.name.ilike(pattern, escape="\\"),
                Experiment.internal_name.ilike(pattern, escape="\\"),
                Experiment.group_id.in_(matching_groups),
                Experiment.id.in_(matching_tags),
            )
        )
    return filters


def _page_selection_filters(
    *,
    status: ExperimentStatus | None,
    archived: ArchivedScope,
    needs_attention: bool | None,
) -> list[ColumnElement[bool]]:
    filters: list[ColumnElement[bool]] = []
    if archived == ArchivedScope.EXCLUDE:
        filters.append(Experiment.archived_at.is_(None))
    elif archived == ArchivedScope.ONLY:
        filters.append(Experiment.archived_at.is_not(None))
    if status is not None:
        filters.append(Experiment.status == status.value)
    if needs_attention is not None:
        attention = needs_attention_clause()
        filters.append(attention if needs_attention else ~attention)
    return filters


def _page_order(sort: ExperimentSort, rating_count: ColumnElement[int]) -> list:
    """ORDER BY for `sort`, always ending on `id` so pages never overlap or skip."""
    if sort == ExperimentSort.OLDEST:
        return [Experiment.created_at.asc(), Experiment.id.asc()]
    if sort == ExperimentSort.NAME:
        # The dashboard labels a row by its internal name when it has one.
        label = func.coalesce(func.nullif(Experiment.internal_name, ""), Experiment.name)
        return [func.lower(label).asc(), Experiment.id.asc()]
    if sort == ExperimentSort.SPEND:
        # The same sum `spend_minor_units` reports: NULL (unsynced) costs add nothing.
        spend = (
            select(func.coalesce(func.sum(ExperimentRound.total_cost), 0))
            .where(ExperimentRound.experiment_id == Experiment.id)
            .correlate(Experiment)
            .scalar_subquery()
        )
        return [spend.desc(), Experiment.id.desc()]
    if sort == ExperimentSort.RATINGS:
        return [rating_count.desc(), Experiment.id.desc()]
    return [Experiment.created_at.desc(), Experiment.id.desc()]


async def list_experiments_page(
    *,
    db: AsyncSession,
    skip: int = 0,
    limit: int = EXPERIMENT_PAGE_DEFAULT_LIMIT,
    status: ExperimentStatus | None = None,
    archived: ArchivedScope = ArchivedScope.EXCLUDE,
    needs_attention: bool | None = None,
    group_id: int | None = None,
    ungrouped: bool = False,
    wave: str | None = None,
    dataset_id: int | None = None,
    tag: str | None = None,
    assistance_method: str | None = None,
    search: str | None = None,
    sort: ExperimentSort = ExperimentSort.NEWEST,
) -> ExperimentPage:
    """One page of experiments, the count matching every filter, and per-tab
    counts over the scope filters alone: one aggregate query, one page query,
    then the page's enrichment (`_build_experiment_responses`), whatever the
    table's size."""
    if group_id is not None and ungrouped:
        raise HTTPException(
            status_code=400,
            detail=(
                "group_id and ungrouped=true cannot both be set: "
                "an ungrouped experiment has no group."
            ),
        )
    scope = _page_scope_filters(
        group_id=group_id,
        ungrouped=ungrouped,
        wave=wave,
        dataset_id=dataset_id,
        tag=tag,
        assistance_method=assistance_method,
        search=search,
    )
    selection = _page_selection_filters(
        status=status, archived=archived, needs_attention=needs_attention
    )

    active = Experiment.archived_at.is_(None)
    attention = needs_attention_clause()
    counts_row = (
        await db.execute(
            select(
                func.count().filter(and_(*selection)) if selection else func.count(),
                *(
                    func.count().filter(and_(active, Experiment.status == state.value))
                    for state in ExperimentStatus
                ),
                func.count().filter(Experiment.archived_at.is_not(None)),
                func.count().filter(and_(active, attention)),
            )
            .select_from(Experiment)
            .where(*scope)
        )
    ).one()
    total, *by_status, archived_count, attention_count = counts_row

    stmt, rating_count = _experiment_rows_select()
    stmt = (
        stmt.where(*scope, *selection)
        .order_by(*_page_order(sort, rating_count))
        .offset(skip)
        .limit(limit)
    )
    rows = (await db.execute(stmt)).all()

    return ExperimentPage(
        items=await _build_experiment_responses(list(rows), db),
        total=int(total),
        skip=skip,
        limit=limit,
        counts=ExperimentListCounts(
            **{state.value: int(n) for state, n in zip(ExperimentStatus, by_status)},
            archived=int(archived_count),
            needs_attention=int(attention_count),
        ),
    )


async def _build_experiment_responses(
    rows: list[tuple[Experiment, int, int]],
    db: AsyncSession,
) -> list[ExperimentResponse]:
    """Enrich (experiment, question_count, rating_count) rows with dataset
    filenames, spend, and the attention flag.

    The per-experiment queries are keyed on the batch of ids rather than
    joined into the caller's select, so the fan-out stays bounded. Shared by
    ``list_experiments`` and ``get_experiment`` so a single experiment and a
    listed one return the same shape.
    """
    experiment_ids = [experiment.id for experiment, _, _ in rows]
    filenames_by_experiment: dict[int, list[str]] = {eid: [] for eid in experiment_ids}
    # Per-experiment shortfall against the rating target and the set of round
    # statuses — both feed the "needs attention" flag below.
    remaining_by_experiment: dict[int, int] = {}
    round_statuses_by_experiment: dict[int, list[str]] = {eid: [] for eid in experiment_ids}
    # Experiment spend = Σ over rounds of Prolific's own `total_cost` (minor
    # units), captured on sync. Rounds never synced contribute nothing.
    spend_by_experiment: dict[int, int] = {}
    if experiment_ids:
        upload_rows = (
            await db.execute(
                select(Upload.experiment_id, Upload.filename)
                .where(Upload.experiment_id.in_(experiment_ids))
                .order_by(Upload.uploaded_at)
            )
        ).all()
        for exp_id, filename in upload_rows:
            filenames_by_experiment.setdefault(exp_id, []).append(filename)

        # remaining = Σ max(0, target − ratings) over each non-parent question,
        # matching calculate_recommendation's definition of "target not met".
        # Preview ratings are excluded — they aren't real data and must not
        # make the target look met.
        real_ratings = (
            select(Rating.id, Rating.question_id)
            .join(Rater, Rating.rater_id == Rater.id)
            .where(Rater.is_preview == False)  # noqa: E712
            .subquery()
        )
        per_question_counts = (
            select(
                Question.experiment_id.label("experiment_id"),
                Question.id.label("question_id"),
                func.count(real_ratings.c.id).label("cnt"),
            )
            .outerjoin(real_ratings, real_ratings.c.question_id == Question.id)
            .where(Question.experiment_id.in_(experiment_ids))
            .where(Question.id.notin_(parent_question_ids_subquery()))
            .group_by(Question.experiment_id, Question.id)
            .subquery()
        )
        deficit = Experiment.num_ratings_per_question - per_question_counts.c.cnt
        clamped_deficit = case((deficit < 0, 0), else_=deficit)
        remaining_rows = (
            await db.execute(
                select(
                    per_question_counts.c.experiment_id,
                    func.coalesce(func.sum(clamped_deficit), 0),
                )
                .join(Experiment, Experiment.id == per_question_counts.c.experiment_id)
                .group_by(per_question_counts.c.experiment_id)
            )
        ).all()
        remaining_by_experiment = {exp_id: int(rem or 0) for exp_id, rem in remaining_rows}

        status_rows = (
            await db.execute(
                select(
                    ExperimentRound.experiment_id,
                    ExperimentRound.prolific_study_status,
                    ExperimentRound.total_cost,
                ).where(ExperimentRound.experiment_id.in_(experiment_ids))
            )
        ).all()
        for exp_id, study_status, total_cost in status_rows:
            round_statuses_by_experiment.setdefault(exp_id, []).append(study_status)
            if total_cost:
                spend_by_experiment[exp_id] = spend_by_experiment.get(exp_id, 0) + int(total_cost)

    snapshots = await fetch_group_snapshots(
        [experiment.group_id for experiment, _, _ in rows if experiment.group_id is not None],
        db,
    )
    tags_by_experiment = await fetch_tag_names_by_experiment(experiment_ids, db)
    terms_refs = await fetch_terms_refs(
        {
            statement_id
            for experiment, _, _ in rows
            for statement_id in (experiment.consent_statement_id, experiment.debrief_statement_id)
        },
        db,
    )
    pilot_checks = await summaries_for(
        [(experiment, int(question_count or 0)) for experiment, question_count, _ in rows], db
    )

    return [
        build_experiment_response(
            experiment,
            question_count=int(question_count or 0),
            rating_count=int(rating_count or 0),
            consent_statement_ref=terms_refs.get(experiment.consent_statement_id),
            debrief_statement_ref=terms_refs.get(experiment.debrief_statement_id),
            dataset_filenames=filenames_by_experiment.get(experiment.id, []),
            attention_reason=compute_attention_reason(
                status=experiment.status,
                remaining_actions=remaining_by_experiment.get(experiment.id, 0),
                round_statuses=round_statuses_by_experiment.get(experiment.id, []),
                pilot_check_pending=(
                    int(question_count or 0) > 0
                    and pilot_checks[experiment.id].needs_acknowledgement
                ),
            ),
            spend_minor_units=spend_by_experiment.get(experiment.id, 0),
            group=snapshots.get(experiment.group_id) if experiment.group_id else None,
            tags=tags_by_experiment.get(experiment.id, []),
            pilot_check=pilot_checks[experiment.id],
        )
        for experiment, question_count, rating_count in rows
    ]


async def get_experiment(
    experiment_id: int,
    db: AsyncSession,
) -> ExperimentResponse:
    """Fetch a single experiment by id, regardless of archived state.

    The list endpoint hides archived rows, so the detail view needs a direct
    lookup to open one. Returns the same enriched shape as a list row.
    """
    experiment = await fetch_experiment_or_404(experiment_id, db)
    question_count = await fetch_total_questions_for_experiment(experiment_id, db)
    rating_count = await fetch_total_ratings_for_experiment(experiment_id, db)
    responses = await _build_experiment_responses([(experiment, question_count, rating_count)], db)
    return responses[0]


_LOCKED_META_FIELDS = (
    "description",
    "system_prompt",
    "human_prompt_prefix",
    "human_prompt_suffix",
    "content_warning_details",
    "prolific_pool",
)

# Locked alongside the meta fields, but kept separate because they are not strings:
# the meta loop strips strings. Session length is locked once the experiment
# leaves DRAFT because raters already mid-session hold a session_end_time
# computed from the old value, and their browsers never hear about a change.
_LOCKED_SCALAR_FIELDS = (
    "session_duration_minutes",
    "is_markdown",
    "render_math",
    "forbid_outside_tools",
)

# Matches the String(255) columns on Experiment.name / internal_name.
_NAME_MAX_LENGTH = 255


def _with_copy_suffix(base: str, suffix: str) -> str:
    """Append suffix, trimming the base so the result fits the name columns."""
    return base[: _NAME_MAX_LENGTH - len(suffix)].rstrip() + suffix


def _pick_copy_names(
    name: str,
    internal_name: str | None,
    existing_names: set[str],
    existing_internal_names: set[str],
) -> tuple[str, str | None]:
    """Choose "<base> COPY" names for a duplicate, bumping to "COPY (n)" on clashes.

    One shared n is used for both names so the public and internal labels of a
    duplicate never end up with mismatched suffixes.
    """
    n = 1
    while True:
        suffix = " COPY" if n == 1 else f" COPY ({n})"
        candidate_name = _with_copy_suffix(name, suffix)
        candidate_internal = _with_copy_suffix(internal_name, suffix) if internal_name else None
        if candidate_name not in existing_names and (
            candidate_internal is None or candidate_internal not in existing_internal_names
        ):
            return candidate_name, candidate_internal
        n += 1


def _stale_wave_warning(group: GroupSnapshot | None) -> WaveWarning | None:
    """Warn when a group's wave is not the current one. Ungrouped: no warning."""
    if group is None or group.wave == CURRENT_WAVE:
        return None
    return WaveWarning(
        group_wave=group.wave,
        current_wave=CURRENT_WAVE,
        message=(
            f"Copied into {group.group_name} (wave {group.wave}), but the current wave "
            f"is {CURRENT_WAVE}. If this copy is for {CURRENT_WAVE}, move it to a "
            f"{CURRENT_WAVE} group before launch."
        ),
    )


async def duplicate_experiment(
    experiment_id: int,
    db: AsyncSession,
) -> ExperimentDuplicateResponse:
    """Create a fresh DRAFT experiment from an existing one.

    Copied: names (with a " COPY" suffix), ratings per question, the dataset
    (questions + upload provenance), the experiment group, and the
    instructions-page fields (description, system prompt, prefix/suffix,
    prolific pool). Everything else — status, assistance config, rounds,
    raters, ratings, participant group — starts from defaults.

    The copy keeps the source's group even when that group's wave is not the
    current one; `wave_warning` says so, since a re-collection for the
    current wave would otherwise land in the old wave's group unnoticed.
    """
    source = await fetch_experiment_or_404(experiment_id, db)

    existing_names = set((await db.execute(select(Experiment.name))).scalars().all())
    existing_internal_names = {
        value
        for value in (await db.execute(select(Experiment.internal_name))).scalars().all()
        if value
    }
    name, internal_name = _pick_copy_names(
        source.name, source.internal_name, existing_names, existing_internal_names
    )

    duplicate = Experiment(
        name=name,
        internal_name=internal_name,
        num_ratings_per_question=source.num_ratings_per_question,
        session_duration_minutes=source.session_duration_minutes,
        description=source.description,
        system_prompt=source.system_prompt,
        human_prompt_prefix=source.human_prompt_prefix,
        human_prompt_suffix=source.human_prompt_suffix,
        study_flags=list(source.study_flags or []),
        content_warning_details=source.content_warning_details,
        is_markdown=source.is_markdown,
        render_math=source.render_math,
        forbid_outside_tools=source.forbid_outside_tools,
        prolific_pool=source.prolific_pool,
        group_id=source.group_id,
    )
    db.add(duplicate)
    await db.flush()

    source_questions = (
        (
            await db.execute(
                select(Question)
                .where(Question.experiment_id == experiment_id)
                .order_by(Question.id)
            )
        )
        .scalars()
        .all()
    )
    cloned_questions = [
        Question(
            experiment_id=duplicate.id,
            question_id=question.question_id,
            question_text=question.question_text,
            gt_answer=question.gt_answer,
            options=question.options,
            question_type=question.question_type,
            extra_data=question.extra_data,
            content=question.content,
            exclusion_key=question.exclusion_key,
        )
        for question in source_questions
    ]
    # Flushes in payload-bounded batches so the clones have DB ids before we
    # remap parent references, without handing Postgres one giant INSERT. A
    # single flush here OOM-killed the production database on a 760-row
    # longbenchv2 copy, taking the whole cluster down with it.
    batch_count = await insert_questions_in_batches(cloned_questions, db)
    clone_id_by_source_id = {
        source_question.id: clone.id
        for source_question, clone in zip(source_questions, cloned_questions)
    }
    for source_question, clone in zip(source_questions, cloned_questions):
        if source_question.parent_question_id is not None:
            clone.parent_question_id = clone_id_by_source_id.get(source_question.parent_question_id)

    # Carry over upload provenance so the Questions tab of the copy shows where
    # its dataset came from (uploaded_at reflects duplication time).
    source_uploads = (
        (
            await db.execute(
                select(Upload)
                .where(Upload.experiment_id == experiment_id)
                .order_by(Upload.uploaded_at)
            )
        )
        .scalars()
        .all()
    )
    for upload in source_uploads:
        db.add(
            Upload(
                experiment_id=duplicate.id,
                filename=upload.filename,
                question_count=upload.question_count,
                dataset_meta=upload.dataset_meta,
            )
        )

    source_tags = await fetch_tag_names_for_experiment(experiment_id, db)
    tag_names = await set_experiment_tags(duplicate.id, source_tags, db)

    await db.commit()
    await db.refresh(duplicate)

    logger.info(
        "Experiment duplicated",
        extra={
            "attributes": {
                "source_experiment_id": experiment_id,
                "experiment_id": duplicate.id,
                "experiment_name": duplicate.name,
                "question_count": len(cloned_questions),
                "insert_batches": batch_count,
            }
        },
    )

    question_count = await fetch_total_questions_for_experiment(duplicate.id, db)
    group = await fetch_group_snapshot(duplicate.group_id, db)
    response = build_experiment_response(
        duplicate,
        question_count=question_count,
        rating_count=0,
        dataset_filenames=[upload.filename for upload in source_uploads],
        group=group,
        tags=tag_names,
        pilot_check=await summary_for(duplicate, question_count=question_count, db=db),
    )
    return ExperimentDuplicateResponse(
        **response.model_dump(), wave_warning=_stale_wave_warning(group)
    )


def _collect_locked_field_changes(experiment: Experiment, payload: ExperimentUpdate) -> list[str]:
    """Names of locked-experiment fields whose payload value would change the row.

    Callers use this to reject a PATCH that mutates a locked field once the
    experiment is past DRAFT. Fields that match the current value are treated as
    no-ops — the frontend commonly re-sends unchanged fields alongside the one
    edit it wants (e.g. dataset-meta save also re-sends assistance_method), and
    those pass-through sends shouldn't spuriously trip the lock.
    """
    changes: list[str] = []
    if payload.assistance_method != experiment.assistance_method:
        changes.append("assistance_method")
    # `assistance_params is None` is "leave unchanged" in the update path
    # (mirrors the meta-field loop below), so treat it as a no-op here too —
    # otherwise a PATCH that omits the field trips the lock on any experiment
    # that has params set.
    if payload.assistance_params is not None:
        current_params = _stored_assistance_params(experiment)
        if _merged_assistance_params(experiment, payload.assistance_params) != current_params:
            changes.append("assistance_params")
    for field_name in _LOCKED_META_FIELDS:
        proposed = getattr(payload, field_name)
        if proposed is None:
            continue
        normalized = proposed.strip() or None
        if normalized != getattr(experiment, field_name):
            changes.append(field_name)
    for field_name in _LOCKED_SCALAR_FIELDS:
        proposed = getattr(payload, field_name)
        if proposed is None:
            continue
        if proposed != getattr(experiment, field_name):
            changes.append(field_name)
    # Rater terms lock with the rest: the consent version is pinned at first
    # publish, and the content warning went out on the Prolific listing.
    if payload.study_flags is not None and _flag_values(payload.study_flags) != _flag_values(
        experiment.study_flags
    ):
        changes.append("study_flags")
    if "group_id" in payload.model_fields_set and payload.group_id != experiment.group_id:
        changes.append("group_id")
    return changes


def _stored_assistance_params(experiment: Experiment) -> dict[str, Any]:
    return json.loads(experiment.assistance_params) if experiment.assistance_params else {}


def _merged_assistance_params(experiment: Experiment, incoming: dict[str, Any]) -> dict[str, Any]:
    """PATCH semantics for the `assistance_params` blob: named keys are set,
    omitted keys are kept.

    The admin UI sends partials — the Top-N stepper PATCHes `{"n": 4}` alone,
    the confidence dropdown `{"confidence_method": ...}` alone — so replacing
    the blob silently dropped everything else in it: the models an upload
    pinned, or `max_rounds`/`num_samples` set at create. The study still looked
    configured but ran on platform defaults.

    `assistance_models` merges one level deeper, per method, so PATCHing one
    method's entry keeps the others. An entry is replaced whole, never merged
    key by key: its model and options are one declaration. An explicit `None`
    entry is stored rather than dropped: a deliberate clear that a later
    upload will not re-pin. Sending `"assistance_models": None` clears the
    whole map.
    """
    stored = _stored_assistance_params(experiment)
    merged = {**stored, **incoming}
    stored_map, incoming_map = stored.get("assistance_models"), incoming.get("assistance_models")
    if isinstance(stored_map, dict) and isinstance(incoming_map, dict):
        merged["assistance_models"] = {**stored_map, **incoming_map}
    return merged


def _check_model_id(value: Any, field: str) -> None:
    if not isinstance(value, str):
        raise HTTPException(
            status_code=400, detail=f"Invalid model {value!r} in {field}. Expected a string."
        )
    validate_model_id(value, field=field)


def _validate_changed_models(stored: dict[str, Any], merged: dict[str, Any]) -> None:
    """400 on a model the transport can't run, here rather than at rater time.

    At rater time `parse_model` raises, which the methods turn into a silent
    no-assistance step. Only values this request changes are checked: the
    admin UI re-sends the stored params on every save, so a legacy value it
    merely restates must not block an unrelated edit. Covers every instrument
    role's override (a model id) and `assistance_models` (an entry per method).
    """
    for key in instrument_model_keys():
        value = merged.get(key)
        if value not in (None, "") and value != stored.get(key):
            _check_model_id(value, f"assistance_params.{key}")

    models = merged.get(ASSISTANCE_MODELS_KEY)
    if models is None or models == stored.get(ASSISTANCE_MODELS_KEY):
        return
    field = f"assistance_params.{ASSISTANCE_MODELS_KEY}"
    if not isinstance(models, dict):
        raise HTTPException(
            status_code=400,
            detail=f"{field} must be an object mapping assistance method to a model entry.",
        )
    previous = stored.get(ASSISTANCE_MODELS_KEY)
    previous = previous if isinstance(previous, dict) else {}
    allowed = assisted_methods()
    for method, value in models.items():
        if value is None or same_entry(previous.get(method), value):
            continue
        if method not in allowed:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Unknown assistance method {method!r} in {field}. "
                    f"Allowed: {', '.join(allowed)}."
                ),
            )
        validate_model_entry(value, field=f"{field}.{method}")


def _validate_changed_num_samples(stored: dict[str, Any], merged: dict[str, Any]) -> None:
    """400 on a `num_samples` that is not an integer from 1 to MAX_NUM_SAMPLES.

    The sampling estimators make that many LLM calls per subtask per round, and
    nothing else bounds it. Null is a clear back to the default. As with the
    models, only a value this request changes is checked.
    """
    value = merged.get("num_samples")
    previous = stored.get("num_samples")
    # The same type too: `True == 1` and `5.0 == 5` are not a restated 1 or 5.
    if value is None or (type(value) is type(previous) and value == previous):
        return
    # `type`, not `isinstance`: a bool is an int.
    if type(value) is not int or not 1 <= value <= MAX_NUM_SAMPLES:
        raise HTTPException(
            status_code=400,
            detail=(
                "assistance_params.num_samples must be an integer from 1 to "
                f"{MAX_NUM_SAMPLES}, got {value!r}."
            ),
        )


async def _terms_ref_kwargs(experiment: Experiment, db: AsyncSession) -> dict[str, str | None]:
    refs = await fetch_terms_refs(
        {experiment.consent_statement_id, experiment.debrief_statement_id}, db
    )
    return {
        "consent_statement_ref": refs.get(experiment.consent_statement_id),
        "debrief_statement_ref": refs.get(experiment.debrief_statement_id),
    }


async def update_experiment(
    experiment_id: int,
    payload: ExperimentUpdate,
    db: AsyncSession,
) -> ExperimentResponse:
    try:
        get_method(payload.assistance_method)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    if payload.assistance_params is not None:
        reject_removed_model_key(
            payload.assistance_params, where="assistance_params", hint=RELOAD_HINT
        )
        reject_role_models_key(payload.assistance_params, where="assistance_params")

    experiment = await fetch_experiment_or_404(experiment_id, db)

    if is_locked(experiment):
        locked_changes = _collect_locked_field_changes(experiment, payload)
        if locked_changes:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Cannot edit {', '.join(locked_changes)}: experiment is "
                    f"{experiment.status}. Config is locked once the first "
                    "main round is launched."
                ),
            )

    merged_params = None
    if payload.assistance_params is not None:
        stored_params = _stored_assistance_params(experiment)
        merged_params = _merged_assistance_params(experiment, payload.assistance_params)
        _validate_changed_models(stored_params, merged_params)
        _validate_changed_num_samples(stored_params, merged_params)

    experiment.assistance_method = payload.assistance_method

    if merged_params is not None:
        experiment.assistance_params = json.dumps(merged_params)
    if payload.name is not None:
        stripped_name = payload.name.strip()
        if not stripped_name:
            raise HTTPException(status_code=400, detail="Public name cannot be empty.")
        experiment.name = stripped_name
    if payload.internal_name is not None:
        experiment.internal_name = payload.internal_name.strip() or None
    # For each dataset-meta field, None means "leave unchanged"; an explicit
    # empty string clears the field. This keeps PATCHy edits straightforward
    # from the admin UI (only send what the user touched).
    for field_name in _LOCKED_META_FIELDS:
        value = getattr(payload, field_name)
        if value is None:
            continue
        stripped = value.strip()
        setattr(experiment, field_name, stripped or None)
    for field_name in _LOCKED_SCALAR_FIELDS:
        value = getattr(payload, field_name)
        if value is not None:
            setattr(experiment, field_name, value)

    if payload.study_flags is not None:
        experiment.study_flags = _flag_values(payload.study_flags)
    if payload.study_flags is not None or payload.content_warning_details is not None:
        validate_terms_config(experiment)

    if "group_id" in payload.model_fields_set:
        if payload.group_id is not None:
            await fetch_group_or_404(payload.group_id, db)
        experiment.group_id = payload.group_id

    if payload.tags is not None:
        tag_names = await set_experiment_tags(experiment_id, payload.tags, db)
    else:
        tag_names = await fetch_tag_names_for_experiment(experiment_id, db)

    await db.commit()
    await db.refresh(experiment)

    question_count = await fetch_total_questions_for_experiment(experiment_id, db)
    rating_count = await fetch_total_ratings_for_experiment(experiment_id, db)
    return build_experiment_response(
        experiment,
        question_count=question_count,
        rating_count=rating_count,
        group=await fetch_group_snapshot(experiment.group_id, db),
        tags=tag_names,
        **(await _terms_ref_kwargs(experiment, db)),
        pilot_check=await summary_for(experiment, question_count=question_count, db=db),
    )


async def finish_experiment(
    experiment_id: int,
    db: AsyncSession,
) -> ExperimentResponse:
    experiment = await fetch_experiment_or_404(experiment_id, db)
    await assert_can_finish(experiment, db)

    experiment.status = ExperimentStatus.FINISHED
    await db.commit()
    await db.refresh(experiment)

    logger.info(
        "Experiment marked finished",
        extra={"attributes": {"experiment_id": experiment_id}},
    )

    question_count = await fetch_total_questions_for_experiment(experiment_id, db)
    rating_count = await fetch_total_ratings_for_experiment(experiment_id, db)
    return build_experiment_response(
        experiment,
        question_count=question_count,
        rating_count=rating_count,
        group=await fetch_group_snapshot(experiment.group_id, db),
        tags=await fetch_tag_names_for_experiment(experiment_id, db),
        **(await _terms_ref_kwargs(experiment, db)),
        pilot_check=await summary_for(experiment, question_count=question_count, db=db),
    )


async def _set_archived(
    experiment_id: int,
    db: AsyncSession,
    archived_at: datetime | None,
) -> ExperimentResponse:
    """Soft-archive transition. Non-destructive and reversible; unlike
    delete it leaves all child rows and Prolific studies intact."""
    experiment = await fetch_experiment_or_404(experiment_id, db)

    experiment.archived_at = archived_at
    await db.commit()
    await db.refresh(experiment)

    logger.info(
        "Experiment archived" if archived_at else "Experiment unarchived",
        extra={"attributes": {"experiment_id": experiment_id}},
    )

    question_count = await fetch_total_questions_for_experiment(experiment_id, db)
    rating_count = await fetch_total_ratings_for_experiment(experiment_id, db)
    return build_experiment_response(
        experiment,
        question_count=question_count,
        rating_count=rating_count,
        group=await fetch_group_snapshot(experiment.group_id, db),
        tags=await fetch_tag_names_for_experiment(experiment_id, db),
        pilot_check=await summary_for(experiment, question_count=question_count, db=db),
        **(await _terms_ref_kwargs(experiment, db)),
    )


async def archive_experiment(
    experiment_id: int,
    db: AsyncSession,
) -> ExperimentResponse:
    return await _set_archived(experiment_id, db, datetime.now(timezone.utc))


async def unarchive_experiment(
    experiment_id: int,
    db: AsyncSession,
) -> ExperimentResponse:
    return await _set_archived(experiment_id, db, None)


_PROLIFIC_CLEANUP_TIMEOUT_SECONDS = 3.0


async def delete_experiment(
    experiment_id: int,
    db: AsyncSession,
) -> dict[str, str]:
    settings = get_settings()
    experiment = await fetch_experiment_or_404(experiment_id, db)
    experiment_name = experiment.name

    # Snapshot linked Prolific study IDs before deleting the local rows.
    round_study_ids: list[str] = []
    if settings.prolific.enabled:
        round_study_ids = list(
            (
                await db.execute(
                    select(ExperimentRound.prolific_study_id).where(
                        ExperimentRound.experiment_id == experiment_id
                    )
                )
            )
            .scalars()
            .all()
        )

    await db.delete(experiment)
    await db.commit()

    logger.info(
        "Experiment deleted",
        extra={
            "attributes": {
                "experiment_id": experiment_id,
                "experiment_name": experiment_name,
            }
        },
    )

    # Best-effort Prolific cleanup: fired in parallel and bounded to a short
    # timeout per study. The local delete already committed above, so any
    # Prolific-side failure just leaves an orphan study for the researcher to
    # clean up manually from the Prolific dashboard. This keeps the response
    # snappy even when Prolific is slow or unreachable (their DELETE calls
    # can take ~30s in the worst case).
    if round_study_ids:
        await asyncio.gather(
            *(
                _delete_prolific_study_best_effort(settings.prolific, study_id)
                for study_id in round_study_ids
            ),
        )

    return {"message": "Experiment deleted successfully"}


async def _delete_prolific_study_best_effort(prolific_settings: Any, study_id: str) -> None:
    try:
        await asyncio.wait_for(
            delete_study(settings=prolific_settings, study_id=study_id),
            timeout=_PROLIFIC_CLEANUP_TIMEOUT_SECONDS,
        )
        logger.info(
            "Prolific study deleted",
            extra={"attributes": {"study_id": study_id}},
        )
    except asyncio.TimeoutError:
        logger.warning(
            "Prolific study delete timed out; leaving orphan on Prolific",
            extra={"attributes": {"study_id": study_id}},
        )
    except Exception:
        logger.warning(
            "Failed to delete Prolific study after local delete",
            exc_info=True,
            extra={"attributes": {"study_id": study_id}},
        )


async def get_experiment_stats(
    experiment_id: int,
    db: AsyncSession,
    *,
    include_preview: bool = False,
) -> dict[str, Any]:
    experiment = await fetch_experiment_or_404(experiment_id, db)

    total_questions = await fetch_total_questions_for_experiment(experiment_id, db)

    ratings_stmt = (
        select(func.count(Rating.id))
        .join(Question, Rating.question_id == Question.id)
        .join(Rater, Rating.rater_id == Rater.id)
        .where(Question.experiment_id == experiment_id)
    )
    raters_stmt = select(func.count(Rater.id)).where(Rater.experiment_id == experiment_id)
    complete_stmt = (
        select(Question.id)
        .join(Rating, Rating.question_id == Question.id)
        .join(Rater, Rating.rater_id == Rater.id)
        .where(Question.experiment_id == experiment_id)
        .where(Question.id.notin_(parent_question_ids_subquery()))
        .group_by(Question.id)
        .having(func.count(Rating.id) >= experiment.num_ratings_per_question)
    )

    # Per-question counts capped at the target: overshoot on one question
    # must not offset a shortfall on another, so progress toward the target
    # sums min(count, target) rather than raw ratings. Parent rows are
    # excluded to match the total_questions denominator; they are never
    # served so this is defensive only.
    per_question_stmt = (
        select(func.count(Rating.id).label("count"))
        .join(Question, Rating.question_id == Question.id)
        .join(Rater, Rating.rater_id == Rater.id)
        .where(Question.experiment_id == experiment_id)
        .where(Question.id.notin_(parent_question_ids_subquery()))
        .group_by(Rating.question_id)
    )

    if not include_preview:
        preview_filter = Rater.is_preview == False  # noqa: E712
        ratings_stmt = ratings_stmt.where(preview_filter)
        raters_stmt = raters_stmt.where(preview_filter)
        complete_stmt = complete_stmt.where(preview_filter)
        per_question_stmt = per_question_stmt.where(preview_filter)

    per_question_counts = per_question_stmt.subquery()
    effective_stmt = select(
        func.coalesce(
            func.sum(func.least(per_question_counts.c.count, experiment.num_ratings_per_question)),
            0,
        )
    ).select_from(per_question_counts)

    total_ratings = (await db.execute(ratings_stmt)).scalar_one()
    total_raters = (await db.execute(raters_stmt)).scalar_one()
    questions_complete = len((await db.execute(complete_stmt)).all())
    effective_ratings = (await db.execute(effective_stmt)).scalar_one()

    return {
        "experiment_name": experiment.name,
        "total_questions": total_questions,
        "questions_complete": int(questions_complete),
        "total_ratings": int(total_ratings or 0),
        "effective_ratings": int(effective_ratings or 0),
        "total_raters": int(total_raters or 0),
        "target_ratings_per_question": experiment.num_ratings_per_question,
    }


def _flag_values(flags: list[StudyFlag] | list[str] | None) -> list[str]:
    """Stored form of a flag list: values, deduplicated, in declaration order."""
    return [flag.value for flag in parse_flags([getattr(f, "value", f) for f in flags or []])]
