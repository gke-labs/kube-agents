"""Helpers for the tests that hold a pool copy of a workflow to its hosted job.

A pool copy runs a hosted job's steps on the self-hosted runner pool as a
check that is not required (`.agents/rules/github_actions.md`, "What may run
on the self-hosted runner pool"). Each copy has a test of its own in `tests/`.
These are the helpers the bus copy's test uses; a new copy's test can use them
too.
"""

import pathlib

import yaml

_WORKFLOWS = pathlib.Path(__file__).resolve().parents[1] / ".github" / "workflows"
_POOL_LABEL = "kube-agents-ubuntu-latest"
_HOSTED_LABELS = ("ubuntu-latest", "ubuntu-24.04")
#: A copy's whole trigger: pull requests to main, and nothing that puts it
#: in the merge queue, on main's record, or under a manual run.
_COPY_TRIGGERS = {"pull_request": {"types": ["opened", "synchronize", "reopened"], "branches": ["main"]}}
#: The step whose filter decides whether a job does its work.
_FILTER_STEP = "Detect changes"
#: The action whose post step saves a cache on any event.
_ACTION_THAT_SAVES_A_CACHE = "actions/setup-go"
#: Its inputs that turn the cache on or key it; left out of the step comparison
#: and held by a test of their own.
_CACHE_INPUTS = ("cache", "cache-dependency-path")


def _doc(path: pathlib.Path) -> dict:
    return yaml.safe_load(path.read_text())


def _is_the_filter(step: dict) -> bool:
    return step.get("name") == _FILTER_STEP


def _filter(job: dict) -> dict:
    """The change filter as the action reads it: its YAML text, parsed."""
    (step,) = [step for step in job["steps"] if _is_the_filter(step)]
    return yaml.safe_load(step["with"]["filters"])


def _saves_a_cache(step: dict) -> bool:
    return str(step.get("uses")).startswith(_ACTION_THAT_SAVES_A_CACHE)


def _comparable(step: dict) -> dict:
    """The step without the two things a copy may change: the change filter's text and the setup-go cache."""
    if not (_is_the_filter(step) or _saves_a_cache(step)):
        return step
    inputs = dict(step["with"])
    for key in ("filters",) if _is_the_filter(step) else _CACHE_INPUTS:
        inputs.pop(key, None)
    return {**step, "with": inputs}


def _without(job: dict, keys: tuple[str, ...]) -> dict:
    return {key: value for key, value in job.items() if key not in keys}
