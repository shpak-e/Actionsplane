"""Tests for the workflow AST parser."""

from __future__ import annotations

import pytest

from actionsplane.audit.parser import parse_workflow
from actionsplane.relations.analyze import extract_relations

CLEAN = """
name: CI
on: [push, pull_request]
permissions:
  contents: read
concurrency:
  group: ci-${{ github.ref }}
jobs:
  build:
    name: Build
    runs-on: ubuntu-latest
    needs: setup
    steps:
      - id: co
        uses: actions/checkout@8f4b7f84864484a7bf31766abe9204da3cbe65b3
      - name: test
        run: pytest
        env:
          CI: "true"
  setup:
    runs-on: ubuntu-latest
    steps:
      - uses: ./.github/actions/prep
"""


def test_parses_structure():
    wf = parse_workflow(CLEAN, "ci.yml")
    assert wf.name == "CI"
    assert set(wf.jobs) == {"build", "setup"}
    assert wf.jobs["build"].needs == ["setup"]
    assert wf.jobs["build"].runs_on == "ubuntu-latest"
    assert wf.permissions == {"contents": "read"}
    assert wf.concurrency is not None


def test_on_keyword_recovered():
    # YAML 1.1 turns `on:` into True; the parser must recover the triggers.
    wf = parse_workflow(CLEAN, "ci.yml")
    assert wf.on == ["push", "pull_request"]


def test_steps_and_uses():
    wf = parse_workflow(CLEAN, "ci.yml")
    steps = wf.jobs["build"].steps
    assert steps[0].uses.startswith("actions/checkout@")
    assert steps[0].id == "co"
    assert steps[1].run == "pytest"
    assert steps[1].env == {"CI": "true"}
    assert sorted(wf.all_uses()) == [
        "./.github/actions/prep",
        "actions/checkout@8f4b7f84864484a7bf31766abe9204da3cbe65b3",
    ]


def test_non_mapping_raises():
    with pytest.raises(ValueError):
        parse_workflow("- just\n- a\n- list\n", "bad.yml")


def test_deeply_nested_yaml_raises_value_error_not_recursion_error():
    """Hostile, pathologically nested YAML must surface as the parser's normal ValueError (so
    callers' skip-unparseable handling applies), not crash the sweep with a RecursionError."""
    hostile = "a: " + "[" * 20_000 + "]" * 20_000 + "\n"
    with pytest.raises(ValueError, match="nesting"):
        parse_workflow(hostile, "hostile.yml")


def test_values_github_takes_as_text_or_expressions_are_accepted():
    wf = parse_workflow(
        "on: push\nname: 3.12\njobs:\n  1:\n    name: 1\n    needs: build\n"
        "    runs-on: {group: big, labels: [ubuntu-20.04]}\n    steps:\n"
        "      - {name: 3.12, run: true, env: {PORT: 8080}}\n"
        "      - {uses: a/b@v1, with: '${{ inputs.all }}', env: '${{ inputs.env }}'}\n",
        "ci.yml",
    )
    assert wf.name == "3.12"
    job = wf.jobs["1"]
    assert (job.name, job.needs) == ("1", ["build"])
    assert job.steps[0].name == "3.12"
    assert wf.all_uses() == ["a/b@v1"]
    assert extract_relations(wf)["runs_on"] == ["ubuntu-20.04"]


def test_a_document_that_unfolds_into_a_huge_one_is_refused():
    steps = "      - run: x\n" * 1000
    jobs = "".join(f"  j{i}: *a\n" for i in range(1000))
    with pytest.raises(ValueError, match="aliases"):
        parse_workflow(f"jobs:\n  a: &a\n    steps:\n{steps}{jobs}", "ci.yml")


def test_ordinary_aliases_still_work():
    wf = parse_workflow("jobs:\n  a: &a\n    steps:\n      - uses: x/y@v1\n  b: *a\n", "ci.yml")
    assert wf.all_uses() == ["x/y@v1", "x/y@v1"]


@pytest.mark.parametrize("use", ["name: [{0}]", "jobs: {{a: {{steps: [{0}]}}}}"])
def test_a_long_text_repeated_by_aliases_is_refused(use):
    """Few values, but gigabytes of text once they are written out."""
    text = f"x: &s {{uses: '{'y' * 100_000}'}}\n" + use.format(",".join(["*s"] * 1000))
    with pytest.raises(ValueError, match="aliases"):
        parse_workflow(text, "ci.yml")


def test_a_list_is_no_name():
    with pytest.raises(ValueError):
        parse_workflow("name: [a, b]\njobs: {}\n", "ci.yml")
