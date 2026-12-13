"""Champion/challenger promotion gate — the decision half of the self-adapting loop."""

import logging
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # heavy/circular at runtime; this module stays importable on its own
    from sqlalchemy.orm import Session

    from quantpulse.db import ModelRun

from sqlalchemy import select

from quantpulse.ml.baselines import STANDING_COMPETITOR

logger = logging.getLogger(__name__)

# Keys expected in the metric dicts compared below
SHARPE = "holdout_sharpe"
IC = "holdout_ic"
DRAWDOWN = "holdout_max_drawdown"


@dataclass(frozen=True)
class PromotionPolicy:
    """What it takes to replace a champion.

    The comparison runs on information coefficient, not Sharpe. That is a measurement
    decision rather than a modelling one: on this data, refitting the same specification
    with only the seed changed moves holdout Sharpe by far more than any sensible promotion
    margin, and scoring one fixed model across different windows moves it further still,
    while IC barely moves. A Sharpe margin narrow enough to be useful sits below its own
    noise, so decisions inside it are coin flips wearing a number.

    Sharpe is kept as a veto, not a comparison. A model can rank better while building a
    worse book, and `max_sharpe_regression` catches that — but the tolerance is wide on
    purpose, because Sharpe can only be trusted to object when the drop is far larger than
    the noise that produced it.
    """

    #: Per-market IC margin (2 sd of the seed re-roll) lives on the Exchange registry;
    #: this is the fallback when a caller does not supply one.
    min_ic_improvement: float = 0.006
    max_drawdown_floor: float = -0.35  # reject anything with worse drawdown than this
    min_ic: float = 0.0  # reject negative-IC models outright
    # How far Sharpe may fall while IC improves. Roughly 2 sd of the seed re-roll, rounded
    # up: below this a "regression" is indistinguishable from reshuffling the RNG, so
    # objecting to it would just reintroduce the noise this gate was rewritten to escape.
    max_sharpe_regression: float = 0.50
    # A first champion has nothing to beat, so "better than the incumbent" cannot gate it.
    # It still has to be worth acting on: a model that lost money on data it never saw
    # must not become the signal a dashboard presents as its champion's view.
    min_first_sharpe: float = 0.0


@dataclass(frozen=True)
class PromotionDecision:
    promote: bool
    reason: str


def decide_promotion(
    candidate: dict[str, float],
    champion: dict[str, float] | None,
    policy: PromotionPolicy | None = None,
    *,
    baseline: dict[str, float] | None = None,
) -> PromotionDecision:
    """Pure decision: should `candidate` replace `champion`? (NaN-safe: NaN never promotes.)

    The rules, in order:

    - **Unmeasured metrics block.** A NaN or missing Sharpe, IC or drawdown on the
      candidate rejects it, whatever the champion and baseline hold: a metric that could
      not be measured never lets a model through.
    - **Floors.** IC ≥ `min_ic` and drawdown ≥ `max_drawdown_floor` (exactly -35% passes).
    - **Baseline.** `baseline` is the standing competitor — a fit-free momentum rule scored
      on the same holdout. Beating the incumbent is not enough on its own: a lineage of
      models can beat each other while all of them lose to a rule that fits on one line,
      which has happened here. The candidate's IC must reach the baseline's + the margin,
      and a NaN baseline IC blocks. Optional so the unit tests of the other rules stay
      readable; the production path always supplies one, and a test enforces that.
    - **First champion.** With no champion, or a champion whose re-scored IC is NaN (there
      is nothing measurable to beat), the candidate is judged as a first champion: its
      Sharpe must be ≥ `min_first_sharpe` (0.0 clears it).
    - **Against a champion.** IC must reach the champion's + the margin, then the Sharpe
      veto: Sharpe may fall at most `max_sharpe_regression` below the champion's. When the
      champion's re-scored Sharpe is NaN the veto cannot run, so the candidate must clear
      `min_first_sharpe` instead.
    """
    p = policy or PromotionPolicy()
    cand_sharpe = candidate.get(SHARPE, float("nan"))
    cand_ic = candidate.get(IC, float("nan"))
    cand_dd = candidate.get(DRAWDOWN, float("nan"))

    if math.isnan(cand_sharpe):
        return PromotionDecision(False, "candidate holdout Sharpe is NaN")
    if math.isnan(cand_ic):
        return PromotionDecision(False, "candidate holdout IC is NaN — it cannot be ranked")
    if math.isnan(cand_dd):
        return PromotionDecision(False, "candidate holdout drawdown is NaN — its risk is unknown")
    if cand_ic < p.min_ic:
        return PromotionDecision(False, f"candidate IC {cand_ic:.4f} below floor {p.min_ic}")
    if cand_dd < p.max_drawdown_floor:
        return PromotionDecision(
            False, f"candidate drawdown {cand_dd:.2%} worse than floor {p.max_drawdown_floor:.2%}"
        )
    # The standing competitor gates *every* promotion, including the first — a market's
    # opening champion is exactly where an unjustified model is least likely to be noticed,
    # because there is no incumbent to compare it against.
    #
    # Fails closed. A NaN baseline means the comparison could not be made, and a
    # justification check that waves models through when it cannot run is not a check; the
    # visible cost of failing closed is that nothing promotes until it is fixed, which is
    # the loud failure rather than the silent one.
    if baseline is not None:
        base_ic = baseline.get(IC, float("nan"))
        if math.isnan(base_ic):
            return PromotionDecision(False, "baseline IC is NaN — cannot show the model earns it")
        if cand_ic < base_ic + p.min_ic_improvement:
            return PromotionDecision(
                False,
                f"candidate IC {cand_ic:.4f} does not beat the {STANDING_COMPETITOR} baseline "
                f"{base_ic:.4f} + margin {p.min_ic_improvement:.4f} — a model that loses to a "
                "fit-free rule has not earned a promotion",
            )

    # A champion whose re-scored IC is NaN gives the candidate nothing measurable to beat,
    # so it is judged as a first champion. Waving it through instead let a Sharpe -0.8
    # candidate promote on the baseline alone (decision of 2026-12-13).
    champ_ic = float("nan") if champion is None else champion.get(IC, float("nan"))
    if champion is None or math.isnan(champ_ic):
        incumbent = "no champion exists" if champion is None else "champion has no comparable IC"
        if cand_sharpe < p.min_first_sharpe:
            return PromotionDecision(
                False,
                f"{incumbent}, and the candidate's holdout Sharpe {cand_sharpe:.3f} is below the "
                f"floor {p.min_first_sharpe:.2f} — no champion is better than a losing one",
            )
        return PromotionDecision(True, f"{incumbent} — promoting first viable model")

    # IC decides. The Sharpe veto is applied *after*, and only to a candidate that would
    # otherwise be promoted — a veto that runs first is not a veto, it is the primary test,
    # and it would quietly restore Sharpe as the decider this gate was rewritten to demote.
    required = champ_ic + p.min_ic_improvement
    if cand_ic < required:
        return PromotionDecision(
            False,
            f"candidate IC {cand_ic:.4f} does not beat champion {champ_ic:.4f} "
            f"+ margin {p.min_ic_improvement:.4f}",
        )

    # Ranking better while the book gets materially worse is not an upgrade. Wide on
    # purpose: only a collapse far beyond the metric's own noise may overrule IC. When the
    # champion's Sharpe cannot be measured the veto cannot run, and the first-champion floor
    # stands in for it rather than letting the check lapse (decision of 2026-12-13).
    champ_sharpe = champion.get(SHARPE, float("nan"))
    if math.isnan(champ_sharpe):
        if cand_sharpe < p.min_first_sharpe:
            return PromotionDecision(
                False,
                f"candidate IC {cand_ic:.4f} beats champion {champ_ic:.4f}, but the champion's "
                f"Sharpe is NaN, so the veto cannot run, and the candidate's Sharpe "
                f"{cand_sharpe:.3f} is below the floor {p.min_first_sharpe:.2f}",
            )
    elif cand_sharpe < champ_sharpe - p.max_sharpe_regression:
        return PromotionDecision(
            False,
            f"candidate IC {cand_ic:.4f} beats champion {champ_ic:.4f}, but Sharpe "
            f"{cand_sharpe:.3f} falls more than {p.max_sharpe_regression:.2f} below "
            f"{champ_sharpe:.3f} — better ranking, materially worse book",
        )
    return PromotionDecision(
        True,
        f"candidate IC {cand_ic:.4f} beats champion {champ_ic:.4f} "
        f"+ margin {p.min_ic_improvement:.4f}",
    )


def audit_champion(session: "Session", exchange: str) -> "ModelRun | None":
    """The champion according to the **audit trail**, independent of MLflow.

    `model_runs` is append-only, so a promotion that was later reversed is still in it. A
    demotion withdraws *its own version's* promotion, and the champion falls back to the
    most recent promotion with no later demotion; when every promotion is withdrawn, the
    market has no champion.

    Extracted so the API and the `champion_registry_agrees` asset check ask the question
    exactly once. Two copies of this query is the shape of bug the check exists to find:
    the platform would compare two answers that were never really independent, and agree
    with itself while disagreeing with the model that is actually scoring.
    """
    from sqlalchemy import exists, select
    from sqlalchemy.orm import aliased

    from quantpulse.db import ModelRun

    demoted = aliased(ModelRun)
    return session.scalars(
        select(ModelRun)
        .where(
            ModelRun.decision == "promoted",
            ModelRun.exchange == exchange,
            ~exists().where(
                demoted.exchange == ModelRun.exchange,
                demoted.run_type == "demotion",
                demoted.model_version == ModelRun.model_version,
                demoted.id > ModelRun.id,
            ),
        )
        .order_by(ModelRun.id.desc())
    ).first()


@dataclass(frozen=True)
class DemotionResult:
    exchange: str
    demoted_version: str
    fell_back_to: str | None
    reason: str


def demote_champion(
    session: "Session",
    exchange: str,
    reason: str,
    version: str | None = None,
    dry_run: bool = False,
) -> DemotionResult:
    """Withdraw a promotion and move the `@champion` alias to whatever stands behind it.

    The ordering matters. MLflow's alias and the Postgres audit trail are two writable
    records with no transaction between them, so: resolve the target first, write the audit
    row, move the alias, and commit last. If the registry refuses, the transaction rolls
    back and nothing moved. The one unprotected window is a commit failing after the alias
    moved, which leaves the alias ahead of the audit trail; `champion_registry_agrees`
    reports that disagreement.

    The fallback is resolved after flushing the new row. `audit_champion` means "the most
    recent promotion with no later demotion", so the row has to be visible to it — resolve
    first and it returns the version being demoted.
    """
    from quantpulse.db import ModelRun
    from quantpulse.ml import registry

    current = registry.get_champion(exchange=exchange)
    target = version or (current.version if current else None)
    if target is None:
        raise ValueError(f"{exchange} has no champion to demote")

    promoted = session.scalars(
        select(ModelRun).where(
            ModelRun.decision == "promoted",
            ModelRun.exchange == exchange,
            ModelRun.model_version == str(target),
        )
    ).first()
    if promoted is None:
        raise ValueError(
            f"{exchange} v{target} has no recorded promotion to withdraw — "
            "a demotion row would withdraw nothing"
        )

    row = ModelRun(
        run_type="demotion",
        exchange=exchange,
        mlflow_run_id=promoted.mlflow_run_id,
        model_version=str(target),
        metrics={"demotion_reason": reason},
        decision="rejected",
    )
    session.add(row)
    session.flush()  # visible to audit_champion, still uncommitted
    fallback = audit_champion(session, exchange)
    fallback_version = fallback.model_version if fallback else None

    if dry_run:
        session.rollback()
        logger.info(
            "%s dry run: would demote v%s and fall back to %s",
            exchange,
            target,
            f"v{fallback_version}" if fallback_version else "no champion",
        )
        return DemotionResult(exchange, str(target), fallback_version, reason)

    try:
        if fallback_version is None:
            registry.clear_champion(exchange=exchange)
        else:
            registry.promote(fallback_version, exchange=exchange)
    except Exception:
        session.rollback()
        logger.error("%s demotion aborted: the registry did not accept the change", exchange)
        raise

    try:
        session.commit()
    except Exception:
        logger.critical(
            "%s alias now points at %s but the audit row failed to commit — the two records "
            "disagree; champion_registry_agrees will flag it until this is reconciled",
            exchange,
            f"v{fallback_version}" if fallback_version else "no champion",
        )
        raise

    logger.info(
        "%s demoted v%s (%s); champion is now %s",
        exchange,
        target,
        reason,
        f"v{fallback_version}" if fallback_version else "none",
    )
    return DemotionResult(exchange, str(target), fallback_version, reason)
