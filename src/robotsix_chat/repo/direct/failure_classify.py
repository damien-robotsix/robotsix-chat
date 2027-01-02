"""Startup-failure classification for GitHub Actions zero-job runs.

Provides :class:`StartupFailureClass`, :class:`StartupFailureClassification`
and :func:`_classify_startup_failure` — deterministic root-cause
classification of a ``startup_failure`` (zero-job) run, pure with no I/O.

Split out of :mod:`robotsix_chat.repo.direct.actions_client` so the
``ActionsClient`` monolith can stay focused on GitHub Actions API
operations.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

# Conclusions that prove a run reached real job execution — a terminal
# verdict on actual jobs — as opposed to ``startup_failure`` (rejected
# before any job), ``cancelled`` / ``stale``, or a pending status.
_JOB_EXECUTION_CONCLUSIONS: frozenset[str] = frozenset(
    {"success", "failure", "timed_out", "action_required"}
)


class StartupFailureClass(StrEnum):
    """Deterministic root-cause plane for a zero-job ``startup_failure`` run."""

    PER_WORKFLOW_CONFIG = "per_workflow_config"
    ACCOUNT_OR_RUNNER = "account_or_runner"


@dataclass(frozen=True)
class StartupFailureClassification:
    """Result of :func:`_classify_startup_failure`.

    ``classification`` picks the root-cause plane; ``summary`` is a
    one-line human-readable explanation.
    """

    classification: StartupFailureClass
    summary: str


def _classify_startup_failure(
    failing_run: dict[str, Any],
    latest_by_wf: Mapping[Any, dict[str, Any]],
) -> StartupFailureClassification:
    """Classify a ``startup_failure`` (zero-job) run deterministically — pure, no I/O.

    An account-level cause (billing lapse, org-wide Actions disablement,
    no available runners) zeroes out **every** workflow on a commit at once,
    whereas a per-workflow config cause leaves sibling workflows on the same
    commit running.  This helper turns that into a fact by checking
    *latest_by_wf* for sibling runs on the failing run's ``head_sha`` whose
    ``conclusion`` proves real job execution (``success`` / ``failure`` /
    ``timed_out`` / ``action_required`` — NOT ``startup_failure``,
    ``cancelled`` / ``stale``, or a pending status).

    Args:
        failing_run: The failing (zero-job) run dict.  Must carry
            ``head_sha`` (string) and ``id`` (to exclude itself).
        latest_by_wf: Mapping of ``workflow_id`` to the latest run dict
            per workflow (sibling candidates on any branch).

    Returns:
        ``PER_WORKFLOW_CONFIG`` when at least one sibling on the same
        commit reached job execution; ``ACCOUNT_OR_RUNNER`` when every
        workflow on the commit produced zero jobs, or there are no
        siblings at all.

    """
    head_sha = failing_run.get("head_sha")
    failing_id = failing_run.get("id")

    executed: list[dict[str, Any]] = []
    for sibling in latest_by_wf.values():
        if sibling.get("head_sha") != head_sha:
            continue
        if failing_id is not None and sibling.get("id") == failing_id:
            continue
        conclusion = str(sibling.get("conclusion") or "").lower()
        if conclusion in _JOB_EXECUTION_CONCLUSIONS:
            executed.append(sibling)

    if executed:
        names = ", ".join(
            str(sibling.get("name") or "").strip() or "?" for sibling in executed
        )
        return StartupFailureClassification(
            classification=StartupFailureClass.PER_WORKFLOW_CONFIG,
            summary=(
                f"{len(executed)} sibling workflow(s) ran jobs on "
                f"{head_sha} ({names}) → per-workflow config issue, "
                f"not an account-level problem"
            ),
        )
    return StartupFailureClassification(
        classification=StartupFailureClass.ACCOUNT_OR_RUNNER,
        summary=(
            f"no sibling workflow on {head_sha} reached job execution → "
            f"account/runner plane implicated (operator action, "
            f"not a workflow-file edit)"
        ),
    )
