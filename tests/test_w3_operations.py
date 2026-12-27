"""W3 supporting edit ops: set-permissions, swap-runs-on, bump-action-version."""

from __future__ import annotations

from actionsplane.executor.operations import (
    OPERATIONS,
    add_concurrency,
    bump_action_version,
    inject_step,
    set_workflow_permissions,
    swap_runs_on,
    sync_to_template,
)

WF_NO_PERMS = """name: ci
on: [push]
jobs:
  build:
    runs-on: ubuntu-22.04
    steps:
      - uses: actions/setup-node@v2
      - run: make test
"""

WF_LIST_RUNNER = """name: ci
on: [push]
jobs:
  a:
    runs-on: [self-hosted, ubuntu-22.04]
    steps:
      - run: echo hi
  b:
    runs-on: ubuntu-latest
    steps:
      - run: echo hi
"""


def test_registry_has_all_w3_ops():
    for name in (
        "set-permissions",
        "swap-runs-on",
        "bump-action-version",
        "add-concurrency",
        "inject-step",
    ):
        assert name in OPERATIONS


def test_every_registered_op_has_a_dry_run_path():
    """A campaign labeled with a registry-known op must not blow up at dry-run time: the API
    accepts any name in OPERATIONS, so the two sets have to stay in lockstep (review §4 L-1)."""
    from actionsplane.executor.service import _DRY_RUN_SUPPORTED

    assert set(OPERATIONS) == _DRY_RUN_SUPPORTED


# --- set-permissions --------------------------------------------------------------------------
def test_set_permissions_adds_least_privilege_after_on():
    res = set_workflow_permissions(WF_NO_PERMS)
    assert res.changed is True
    assert "permissions:" in res.new_text
    assert "contents: read" in res.new_text
    # inserted right after `on:`, before `jobs:`
    assert res.new_text.index("permissions:") < res.new_text.index("jobs:")


def test_set_permissions_replaces_broad_grant():
    wf = WF_NO_PERMS.replace("on: [push]\n", "on: [push]\npermissions: write-all\n")
    res = set_workflow_permissions(wf)
    assert res.changed is True
    assert "write-all" not in res.new_text
    assert "contents: read" in res.new_text


def test_set_permissions_custom_params():
    res = set_workflow_permissions(
        WF_NO_PERMS, params={"permissions": {"contents": "read", "id-token": "write"}}
    )
    assert "id-token: write" in res.new_text


def test_set_permissions_idempotent():
    once = set_workflow_permissions(WF_NO_PERMS)
    twice = set_workflow_permissions(once.new_text)
    assert twice.changed is False


# --- swap-runs-on -----------------------------------------------------------------------------
def test_swap_runs_on_scalar_and_list():
    res = swap_runs_on(WF_LIST_RUNNER)  # default ubuntu-22.04 -> ubuntu-24.04
    assert res.changed is True
    assert "ubuntu-24.04" in res.new_text
    assert "ubuntu-22.04" not in res.new_text
    assert "ubuntu-latest" in res.new_text  # untouched
    assert len(res.changes) == 1  # only job `a`'s list label matched


def test_swap_runs_on_custom_and_idempotent():
    res = swap_runs_on(WF_NO_PERMS, params={"from": "ubuntu-22.04", "to": "ubuntu-24.04"})
    assert "runs-on: ubuntu-24.04" in res.new_text
    assert swap_runs_on(res.new_text).changed is False


# --- bump-action-version ----------------------------------------------------------------------
def test_bump_action_version_bumps_matching_action():
    res = bump_action_version(WF_NO_PERMS, params={"action": "actions/setup-node", "to": "v4"})
    assert res.changed is True
    assert "actions/setup-node@v4" in res.new_text
    assert "@v2" not in res.new_text


def test_bump_action_version_requires_params():
    assert bump_action_version(WF_NO_PERMS).changed is False  # no params -> no-op


def test_bump_action_version_ignores_other_actions():
    res = bump_action_version(WF_NO_PERMS, params={"action": "actions/checkout", "to": "v4"})
    assert res.changed is False  # no actions/checkout in this workflow


# --- add-concurrency --------------------------------------------------------------------------
def test_add_concurrency_inserts_default_block():
    res = add_concurrency(WF_NO_PERMS)
    assert res.changed is True
    assert "concurrency:" in res.new_text
    assert "cancel-in-progress: true" in res.new_text
    assert "${{ github.workflow }}-${{ github.ref }}" in res.new_text
    # inserted after `on:`, before `jobs:`
    assert res.new_text.index("concurrency:") < res.new_text.index("jobs:")


def test_add_concurrency_idempotent():
    once = add_concurrency(WF_NO_PERMS)
    twice = add_concurrency(once.new_text)
    assert twice.changed is False  # a concurrency block already exists


def test_add_concurrency_custom_params():
    res = add_concurrency(WF_NO_PERMS, params={"group": "deploy", "cancel_in_progress": False})
    assert "group: deploy" in res.new_text
    assert "cancel-in-progress: false" in res.new_text


# --- sync-template ----------------------------------------------------------------------------
CANONICAL = """name: ci
on: [push]
jobs:
  build:
    runs-on: ubuntu-24.04
    steps:
      - run: make ci
"""


def test_sync_template_replaces_with_canonical():
    res = sync_to_template(WF_NO_PERMS, params={"canonical_yaml": CANONICAL})
    assert res.changed is True
    assert res.new_text == CANONICAL
    assert res.changes == ["sync workflow to canonical template"]


def test_sync_template_noop_when_already_matching():
    res = sync_to_template(CANONICAL, params={"canonical_yaml": CANONICAL})
    assert res.changed is False


def test_sync_template_noop_without_canonical():
    assert sync_to_template(WF_NO_PERMS).changed is False
    assert "sync-template" in OPERATIONS


# --- inject-step (the fourth W3 op) --------------------------------------------------------------
WF_TWO_JOBS = """name: ci
on: [push]
jobs:
  build:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@v4
      - run: make build
  call:
    uses: acme/shared/.github/workflows/deploy.yml@v1
"""

HARDEN = {
    "name": "Harden runner",
    "uses": "step-security/harden-runner@v2",
    "with": {"egress-policy": "audit"},
}


def test_inject_step_prepends_to_every_steps_job():
    res = inject_step(WF_TWO_JOBS, params={"step": HARDEN})
    assert res.changed is True
    # the reusable-workflow job has no `steps:` — it must be skipped, not corrupted
    assert res.changes == ["job `build`: inject step `Harden runner` (first)"]
    assert "uses: acme/shared/.github/workflows/deploy.yml@v1" in res.new_text
    body = res.new_text
    assert body.index("step-security/harden-runner@v2") < body.index("actions/checkout@v4")
    assert "egress-policy: audit" in body


def test_inject_step_appends_when_position_last():
    res = inject_step(WF_TWO_JOBS, params={"step": HARDEN, "position": "last"})
    assert "(last)" in res.changes[0]
    assert res.new_text.index("step-security/harden-runner") > res.new_text.index("make build")


def test_inject_step_is_idempotent_across_refs():
    once = inject_step(WF_TWO_JOBS, params={"step": HARDEN})
    twice = inject_step(once.new_text, params={"step": HARDEN})
    assert twice.changed is False
    # a *different ref* of the same action is still the same step — don't stack duplicates
    bumped = dict(HARDEN, uses="step-security/harden-runner@v3")
    assert inject_step(once.new_text, params={"step": bumped}).changed is False


def test_inject_step_scopes_to_named_jobs():
    wf = WF_TWO_JOBS.replace(
        "  call:\n    uses: acme/shared/.github/workflows/deploy.yml@v1\n",
        "  test:\n    runs-on: ubuntu-24.04\n    steps:\n      - run: make test\n",
    )
    res = inject_step(wf, params={"step": HARDEN, "jobs": ["test"]})
    assert res.changes == ["job `test`: inject step `Harden runner` (first)"]
    assert res.new_text.count("step-security/harden-runner") == 1


def test_inject_step_emits_no_yaml_aliases_across_jobs():
    """Each job gets its own copy — a shared node would serialize as `&id001` / `*id001`."""
    wf = WF_TWO_JOBS.replace(
        "  call:\n    uses: acme/shared/.github/workflows/deploy.yml@v1\n",
        "  test:\n    runs-on: ubuntu-24.04\n    steps:\n      - run: make test\n",
    )
    res = inject_step(wf, params={"step": HARDEN})
    assert len(res.changes) == 2
    assert "*id" not in res.new_text and "&id" not in res.new_text
    assert res.new_text.count("step-security/harden-runner@v2") == 2


def test_inject_step_matches_run_steps_by_name():
    step = {"name": "Audit egress", "run": "./scripts/audit.sh"}
    once = inject_step(WF_TWO_JOBS, params={"step": step})
    assert once.changed is True
    assert inject_step(once.new_text, params={"step": step}).changed is False


def test_inject_step_noop_without_a_step_param():
    assert inject_step(WF_TWO_JOBS).changed is False
    assert inject_step(WF_TWO_JOBS, params={"step": "not-a-mapping"}).changed is False
    assert "inject-step" in OPERATIONS
