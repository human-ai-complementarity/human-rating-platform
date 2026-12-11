"""Experiment lifecycle helpers: lock enforcement, finish transition,
exclusion-target validation.

Grouped here so every entry point (update, upload, round create/update,
finish) applies the same rules against a single source of truth.
"""

from __future__ import annotations

import json

from fastapi import HTTPException
from sqlalchemy import ColumnElement, and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from models import (
    ROUND_TERMINAL_STATUSES,
    Experiment,
    ExperimentGroup,
    ExperimentRound,
    ExperimentStatus,
    ProlificStudyStatus,
)
from config import get_settings
from schemas import PREVIEW_TESTING_TAG
from services.assistance.llm import missing_key_env_var
from services.assistance.model_resolution import pinned_model

from .queries import fetch_total_questions_for_experiment
from .tags import fetch_tag_names_for_experiment


def is_locked(experiment: Experiment) -> bool:
    """True once experiment-level config must be frozen (LAUNCH or FINISHED)."""
    return experiment.status != ExperimentStatus.DRAFT


def compute_attention_reason(
    *,
    status: ExperimentStatus,
    remaining_actions: int,
    round_statuses: list[ProlificStudyStatus],
    pilot_check_pending: bool = False,
) -> str | None:
    """Short reason an experiment has a pending admin action, or None if not.

    Mirrors the actionable states the detail view surfaces so the list can
    flag a row without loading round data per experiment:

      * An UNPUBLISHED round draft exists — publish it. (DRAFT or LAUNCH)
      * DRAFT with questions but no clean pilot check — run the check.
      * LAUNCH, every round closed, target not met — launch another round.
      * LAUNCH, every round closed, target met — mark the experiment finished.

    A round still collecting (any non-terminal published status) means "just
    wait", and a FINISHED experiment is terminal — neither is actionable.

    `needs_attention_clause` is the same rule in SQL, for the paged list's
    filter and counts: change the two together.
    """
    if status == ExperimentStatus.FINISHED:
        return None
    if ProlificStudyStatus.UNPUBLISHED in round_statuses:
        return "A round draft is waiting to be published on Prolific."
    if status == ExperimentStatus.DRAFT and not round_statuses and pilot_check_pending:
        # Questions are in but no clean pilot check backs them (docs/pilot-check.md).
        return "Run the pilot check before launching."
    if status != ExperimentStatus.LAUNCH or not round_statuses:
        return None
    if any(s not in ROUND_TERMINAL_STATUSES for s in round_statuses):
        return None  # a round is still collecting — nothing to do yet
    if remaining_actions > 0:
        return "All rounds have closed but the rating target isn't met — launch another round."
    return "The rating target is met — mark the experiment finished."


def needs_attention_clause() -> ColumnElement[bool]:
    """SQL twin of `compute_attention_reason(...) is not None`, correlated on
    `Experiment`, so the list can filter and count flagged rows in the
    database instead of loading every row's rounds.

    The reason's wording needs the rating shortfall, but whether there is a
    reason does not: a LAUNCH experiment whose rounds have all closed is
    flagged either way (launch another round, or mark it finished). Keep the
    two in step; the list tests compare them row by row.
    """
    rounds = (
        select(ExperimentRound.id)
        .where(ExperimentRound.experiment_id == Experiment.id)
        .correlate(Experiment)
    )
    has_unpublished = rounds.where(
        ExperimentRound.prolific_study_status == ProlificStudyStatus.UNPUBLISHED.value
    ).exists()
    has_open_round = rounds.where(
        ExperimentRound.prolific_study_status.notin_(
            sorted(status.value for status in ROUND_TERMINAL_STATUSES)
        )
    ).exists()
    return and_(
        Experiment.status != ExperimentStatus.FINISHED.value,
        or_(
            has_unpublished,
            and_(
                Experiment.status == ExperimentStatus.LAUNCH.value,
                rounds.exists(),
                ~has_open_round,
            ),
        ),
    )


# --- Launch readiness (#96) ----------------------------------------------
# Read off the *experiment row*, not the dataset card. Two reasons: the card
# snapshots onto the row at create, so the card's current state has nothing to
# do with what raters will see; and #84 deliberately keeps ungrouped
# experiments valid, so they have no card at all. Asking the row — "will this
# rater actually get instructions and a pinned model?" — is a question every
# experiment can answer, and holds ungrouped ones to the same bar instead of
# blocking them wholesale or waving them through.
#
# The prompt prefix and suffix are optional: a dataset may frame its questions
# with one, both or neither.
_ROW_REQUIRED_TEXT: tuple[tuple[str, str], ...] = (
    ("description", "rater instructions"),
    ("internal_name", "internal study name"),
)


# The blocker a `preview-testing` tag raises. Not something the experiment is
# missing, so it reads apart from the rest (`launch_blocker_summary`).
TESTING_PREVIEW_BLOCKER = "testing preview"


def is_preview_testing(tags: list[str]) -> bool:
    """True when the tags mark a preview-only draft (`PREVIEW_TESTING_TAG`)."""
    return any(tag.lower() == PREVIEW_TESTING_TAG for tag in tags)


def experiment_launch_blockers(
    experiment: Experiment, *, question_count: int, tags: list[str]
) -> list[str]:
    """What still stops this experiment launching a study, in report order.

    A `preview-testing` tag comes first: it marks a preview-only draft holding
    a subsample of the questions, which no amount of filling in makes
    launchable (#174).

    `question_count` is `ExperimentResponse.question_count`, which skips parent
    rows (header-only, never served). Publishing with none would move the
    experiment to LAUNCH, which blocks uploads. First of what is missing, since the
    upload also brings the rater instructions and, when assisted, the model.

    `name` is not checked: it is required at create, so it is always present.
    The model is only required when assistance is actually on — a control arm
    never calls an LLM. It arrives with the upload, stamped into the export by
    the pipeline from the wave's comparable arm, so a wave that declares no
    comparable arm lands here and is asked for one. It is present when
    `pinned_model` finds one for the current method, the resolver's own test,
    so the gate and the model that runs cannot disagree.
    """
    blockers = [TESTING_PREVIEW_BLOCKER] if is_preview_testing(tags) else []
    if question_count == 0:
        blockers.append("questions")
    blockers += [
        label for attr, label in _ROW_REQUIRED_TEXT if not (getattr(experiment, attr) or "").strip()
    ]
    if experiment.assistance_method != "none":
        params = json.loads(experiment.assistance_params) if experiment.assistance_params else {}
        pinned = pinned_model(params, experiment.assistance_method)
        try:
            missing_key = missing_key_env_var(pinned.model, get_settings().llm) if pinned else None
        except ValueError:
            # A stored id the transport cannot parse (written before validation
            # existed) would fail every call: as good as no model.
            pinned = None
            missing_key = None
        if not pinned:
            blockers.append("assistance model")
        elif missing_key:
            # Validation accepts an id for any registered provider; the key
            # that provider needs is checked here, where the fix is a config
            # change, rather than failing every rater's first call.
            blockers.append("assistance model key")
    return blockers


# The fix for each blocker, by where its value comes from. The rater
# instructions and model are part of the pipeline export's metadata, applied
# at upload (`_apply_meta_to_experiment`); the internal study name comes from
# the dataset card, and only when an experiment is created, so editing the
# card afterwards cannot fix an existing one. Served to the admin UI too
# (`ExperimentResponse.launch_blocker_fixes`), so the wording names its fields.
_LAUNCH_BLOCKER_FIXES: dict[str, str] = {
    TESTING_PREVIEW_BLOCKER: (
        f"Testing preview only: this experiment is tagged {PREVIEW_TESTING_TAG}, which the "
        "pipeline's create_human_rating_study.py --mode testing sets on drafts holding a "
        "subsample of the questions, for clicking through. Create the study with --mode "
        f"prod, or remove the {PREVIEW_TESTING_TAG} tag if this experiment really should run."
    ),
    "questions": (
        "Questions: upload questions on the Questions tab. The pipeline export's metadata "
        "brings the rater instructions with them (and the model, on an assisted arm), so "
        "upload before setting those by hand."
    ),
    "rater instructions": (
        "Rater instructions: part of the pipeline export's metadata, applied at upload. "
        "If the upload lacked them, set them under Instructions & settings; uploading "
        "the file again would add its questions twice."
    ),
    "internal study name": (
        "Internal study name: copied from the dataset card's template only when an "
        "experiment is created, so set it on this experiment with the pencil by its title."
    ),
    "assistance model key": (
        "Assistance model key: the model's provider has no API key on the server. Set "
        "LLM__OPENROUTER_API_KEY for an openrouter/ model or LLM__OAI_API_KEY for an "
        "oai/ model, or pin a model on a provider that has one."
    ),
    "assistance model": (
        "Assistance model: part of the pipeline export's metadata, per method under "
        "assistance_models, applied at upload. It has no field in the admin UI; to set "
        "it by hand, PATCH /api/admin/experiments/<id> with "
        "assistance_params.assistance_models.<method>."
    ),
}


def launch_blocker_fixes(blockers: list[str]) -> list[str]:
    """The fix for each blocker, in the blockers' order."""
    return [_LAUNCH_BLOCKER_FIXES[blocker] for blocker in blockers]


def launch_blocker_summary(blockers: list[str]) -> str | None:
    """The blockers as one clause, or None when there are none:
    "this experiment is a testing preview and is missing questions".

    Every blocker but the testing preview is something the experiment lacks.
    The launch 400 opens with it, and the admin UI's banners show it as served
    (`ExperimentResponse.launch_blocker_summary`).
    """
    if not blockers:
        return None
    missing = [blocker for blocker in blockers if blocker != TESTING_PREVIEW_BLOCKER]
    parts = ["is a testing preview"] if TESTING_PREVIEW_BLOCKER in blockers else []
    if missing:
        parts.append(f"is missing {', '.join(missing)}")
    return "this experiment " + " and ".join(parts)


async def assert_launch_ready(experiment: Experiment, db: AsyncSession) -> int:
    """Refuse to create a study for an experiment that isn't fully onboarded.

    Bites at first study creation — the last moment before a Prolific study
    object and real money exist. Not at experiment create (per Joshua on #96,
    headroom analysis must keep working on an unfinished card) and not at
    publish, where refusing would leave an orphan draft study to discard.
    The testing-preview blocker alone also bites later on
    (`assert_not_preview_testing`).
    """
    question_count = await fetch_total_questions_for_experiment(experiment.id, db)
    blockers = experiment_launch_blockers(
        experiment,
        question_count=question_count,
        tags=await fetch_tag_names_for_experiment(experiment.id, db),
    )
    if blockers:
        raise HTTPException(
            status_code=400,
            detail=" ".join(
                [
                    f"Cannot launch: {launch_blocker_summary(blockers)}.",
                    *launch_blocker_fixes(blockers),
                ]
            ),
        )
    return question_count


async def assert_not_preview_testing(experiment: Experiment, db: AsyncSession, action: str) -> None:
    """Refuse `action`, a Prolific write, on a `preview-testing` experiment (#174).

    The launch gate stops the pilot. This covers what comes after it: a round
    created, or a draft published, once the tag is on, whenever it went on.
    The rest of the gate is not re-run here, since an experiment that passed
    it at pilot time should not be stranded mid-collection by, say, a model
    key rotated out since. Closing and discarding a round stay open: they
    take a study off Prolific, which is the way out.
    """
    if is_preview_testing(await fetch_tag_names_for_experiment(experiment.id, db)):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Cannot {action}: this experiment is a testing preview. "
                + _LAUNCH_BLOCKER_FIXES[TESTING_PREVIEW_BLOCKER]
            ),
        )


def assert_editable(experiment: Experiment, action: str) -> None:
    """Reject `action` on an experiment whose config is locked."""
    if is_locked(experiment):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Cannot {action}: experiment is {experiment.status}. "
                "Config is locked once the first main round is launched."
            ),
        )


async def assert_can_finish(experiment: Experiment, db: AsyncSession) -> None:
    """Precondition for LAUNCH -> FINISHED.

    Requires the experiment to be in LAUNCH and every round in a Prolific
    terminal status (`AWAITING_REVIEW` or `COMPLETED`). We check the DB rather
    than the cached round list because callers may not have it handy.
    """
    if experiment.status == ExperimentStatus.FINISHED:
        raise HTTPException(status_code=400, detail="Experiment is already finished.")
    if experiment.status != ExperimentStatus.LAUNCH:
        raise HTTPException(
            status_code=400,
            detail="Only launched experiments can be marked as finished.",
        )

    statuses = (
        (
            await db.execute(
                select(ExperimentRound.prolific_study_status).where(
                    ExperimentRound.experiment_id == experiment.id
                )
            )
        )
        .scalars()
        .all()
    )
    # Belt-and-braces: LAUNCH implies a main round exists, but we double-check
    # rather than assume the invariant is intact.
    if not statuses:
        raise HTTPException(
            status_code=400,
            detail="Cannot finish: no rounds have been run yet.",
        )
    non_terminal = [s for s in statuses if s not in ROUND_TERMINAL_STATUSES]
    if non_terminal:
        raise HTTPException(
            status_code=400,
            detail=(
                "Cannot finish: close every round on Prolific first. "
                f"Non-terminal rounds: {len(non_terminal)}."
            ),
        )


async def _same_dataset_experiment_ids(experiment: Experiment, db: AsyncSession) -> set[int]:
    """Every other experiment on `experiment`'s dataset, in any wave."""
    if experiment.group_id is None:
        return set()
    dataset_id = (
        select(ExperimentGroup.dataset_id)
        .where(ExperimentGroup.id == experiment.group_id)
        .scalar_subquery()
    )
    rows = await db.execute(
        select(Experiment.id)
        .join(ExperimentGroup, Experiment.group_id == ExperimentGroup.id)
        .where(ExperimentGroup.dataset_id == dataset_id, Experiment.id != experiment.id)
    )
    return set(rows.scalars())


async def validate_new_exclusion_targets(
    experiment: Experiment,
    new_ids: list[int],
    *,
    previously_allowed_ids: list[int],
    db: AsyncSession,
) -> None:
    """Ensure any newly-added exclusion target is a FINISHED experiment, or
    one on `experiment`'s own dataset in any status (a sibling arm still
    collecting is exactly the one to block).

    IDs that were already present in `previously_allowed_ids` are grandfathered
    — they were legal when set, and we don't want a status change on the target
    to break an unrelated update of the referencing round. Only *new* IDs
    (present in `new_ids` but not in `previously_allowed_ids`) are checked.
    """
    added = set(new_ids) - set(previously_allowed_ids)
    if not added:
        return
    added -= await _same_dataset_experiment_ids(experiment, db)
    if not added:
        return

    experiments_by_id = {
        exp.id: exp
        for exp in (await db.execute(select(Experiment).where(Experiment.id.in_(added)))).scalars()
    }
    invalid: list[str] = []
    for exp_id in added:
        exp = experiments_by_id.get(exp_id)
        if exp is None:
            invalid.append(f"{exp_id} (missing)")
        elif exp.status != ExperimentStatus.FINISHED:
            invalid.append(f"{exp_id} ({exp.status})")

    if invalid:
        raise HTTPException(
            status_code=400,
            detail=(
                "Exclusion targets must be finished experiments or on the same dataset. "
                f"Rejected: {', '.join(sorted(invalid))}."
            ),
        )
