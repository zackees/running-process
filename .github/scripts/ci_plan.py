"""Translate GitHub and the pinned verifier's outputs into one typed job plan."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from enum import Enum
from typing import TypedDict


class Event(Enum):
    PR = "pull_request"
    QUEUE = "merge_group"
    MAIN = "push"
    NIGHTLY = "schedule"
    MANUAL = "workflow_dispatch"


class PlanWire(TypedDict):
    run_lint: bool
    quick: bool
    full: bool
    queue: bool
    maintenance: bool
    save_remote: bool


@dataclass(frozen=True)
class CiPlan:
    run_lint: bool
    quick: bool
    full: bool
    queue: bool
    maintenance: bool
    save_remote: bool

    def to_wire(self) -> PlanWire:
        return PlanWire(
            run_lint=self.run_lint,
            quick=self.quick,
            full=self.full,
            queue=self.queue,
            maintenance=self.maintenance,
            save_remote=self.save_remote,
        )


def plan(event: Event, *, gate_skip_lint: bool, full: bool, on_main: bool, hosted: bool) -> CiPlan:
    if event is Event.PR and not (gate_skip_lint or hosted):
        raise ValueError("Missing trusted lint proof for this head. Run ./attest before pushing.")
    nightly = event is Event.NIGHTLY
    matrix = nightly or (event is Event.MANUAL and full)
    queue = event is Event.QUEUE
    return CiPlan(
        run_lint=event is not Event.PR and not (queue and gate_skip_lint),
        quick=event is not Event.PR and not matrix,
        full=matrix,
        queue=queue,
        maintenance=nightly,
        save_remote=event is Event.MAIN and on_main,
    )


if __name__ == "__main__":
    decision = plan(
        Event(os.environ["GITHUB_EVENT_NAME"]),
        gate_skip_lint=os.environ["TRUSTED"] == "true" and os.environ["SKIP_LINT"] == "true",
        hosted=os.environ["HOSTED_VALIDATION"] == "true",
        full=os.environ["FULL"] == "true",
        on_main=os.environ["GITHUB_REF"] == "refs/heads/main",
    )
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print("plan=" + json.dumps(decision.to_wire()), file=output)
