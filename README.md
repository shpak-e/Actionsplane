<div align="center">

<img src=".github/assets/banner.svg" alt="ActionsPlane — the fleet control plane for GitHub Actions" width="100%">

<br>

**Observe, audit, and fix GitHub Actions across all your repositories — from one self-hosted UI, API, and CLI.**
Every fix ships as a reviewable pull request.

[![CI](https://github.com/shpak-e/Actionsplane/actions/workflows/ci.yml/badge.svg)](https://github.com/shpak-e/Actionsplane/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue)
![Status: preview](https://img.shields.io/badge/status-preview-orange)

</div>

> [!WARNING]
> **🚧 Preview — not production-ready.** The full loop (install → ingest → audit → dry-run → merged PR →
> findings resolved) has been validated end-to-end against a real GitHub App on lab repositories, but not at
> org scale. Interfaces and schema may still change without notice — evaluate in a sandbox before pointing it
> at repositories you care about.

---

## Why

If your team owns 30+ repositories, GitHub Actions gives you no fleet view. You get:

- **Status fragmentation** — N browser tabs to know if builds are green.
- **Supply-chain blindness** — unpinned actions and over-broad `GITHUB_TOKEN` scopes, invisible until an incident (tj-actions, trivy-action…).
- **Workflow drift** — the same workflow copy-pasted everywhere, slowly diverging.
- **Fix toil** — every deprecation or pinning push means N checkouts, N edits, N PRs, by hand.

Existing tools each cover a fragment: scanners find problems in one repo, bots bump versions, dashboards show metrics. ActionsPlane combines **observe + audit + fix** in one loop — and every change it makes lands as a pull request, never a push.

## What it does

**🔭 Observe** — a GitHub App streams `workflow_run`/`workflow_job` webhooks into Postgres (HMAC-verified, deduped, with a polling reconciler as safety net). One dashboard shows live runs across every repo, with per-workflow metrics (success rate, p50/p95 duration, flakiness) and a **Pipelines** graph that maps cross-repo trigger chains (`workflow_run`, reusable workflows, dispatch) — down to the failing step of a broken pipeline.

**🔍 Audit** — workflows are parsed into a typed AST and checked continuously: unpinned actions, missing/over-broad `permissions:`, deprecated actions, missing `concurrency:`, unverified publishers. Findings have a lifecycle, roll up into a per-repo posture scorecard, and upload as SARIF to GitHub Code Scanning (resolved findings close their alerts).

**🛡️ Advisory watch** — polls the GitHub Advisory Database (GHSA) for the `actions` ecosystem and joins it against the actions your fleet actually uses, so a newly-disclosed vulnerability in an action you depend on surfaces as a severity-ranked, per-repo impact list — and alerts your notification channels the first time it's seen.

**📐 Drift** — register a canonical workflow template, bind repos to it, and get structural AST diffs (identical → minor → content → structural) instead of noisy text diffs. See exactly which of 120 repos diverged from the golden release workflow, and how badly.

**🔧 Fix** — bulk **campaigns**: pick an operation (e.g. *pin every action to its commit SHA*), preview a per-repo **dry-run diff**, then apply — ActionsPlane opens a branch + PR per repo with comment- and format-preserving YAML edits (`ruamel` round-trip). Apply is double-gated (opt-in flag + operate token), reuses the dry-run-resolved SHAs so the reviewed diff is exactly what lands, and every write is recorded in an append-only audit log. Campaigns run in the background worker, one repo at a time in up to four parallel lanes: you see progress as it happens, can **Stop** or **Retry failed**, and a rate limit or a restart only makes it take longer. Each target then tracks its PR through to merged or closed.

**✅ Verified-closed** — a campaign doesn't just open PRs, it **proves the fix landed**. At create it snapshots the findings it targets; after the PRs merge, re-auditing the repos confirms which are actually resolved — the campaign reports *"resolved 41/47"* with a per-repo breakdown, so you can see fleet posture move, not just PR counts. **Export evidence** downloads a tamper-evident compliance bundle (printable HTML report + machine-readable JSON + SHA-256 manifest) for any campaign.

**🚧 Regression check** — once a campaign's fix is merged and an audit has confirmed it, that type of problem is protected in that repo. ActionsPlane then posts a check, **`ActionsPlane regression check`**, on every open pull request, and warns when one brings the problem back. Problems that were already there don't count. A warning never stops a merge. To stop one, switch the repo to blocking in *Settings → Repositories* **and** require the check in the repo's rules on GitHub, with your ActionsPlane App as its source (required, it also holds new pull requests while ActionsPlane is down). An operator can accept a single regression, with a reason that is saved in Activity. The App needs the `Checks: write` permission and the `pull_request` event. GitHub's merge queue isn't covered yet, so don't require the check on a branch that uses one.

**⏳ Deprecation radar** — GitHub's dated retirements (runner images, action majors) joined against your fleet and sorted by deadline, each with a one-click migration campaign. It sees **through SHA pins** — a pinned commit is resolved back to the tag it is, so the fleets that took the pinning advice aren't the ones under-reported — and reads **transitively** into the actions you consume, catching the `node20` runtime buried inside a composite action your workflows never name.

**⚖️ Governance posture** — what actually protects your default branches: effective rules per repo (own + inherited org rulesets + legacy protection), rolled up fleet-wide. Then the check that matters — a spot scan of recent commits, using GitHub's own commit→PR association, that answers *"did anything land without review anyway?"* Protection describes intent; this reports what happened.

**🔑 Roles & access** — role-based access control with named API tokens: **viewer** (read-only), **operator** (run campaigns, apply fixes), **admin** (manage tokens). Admins mint scoped, revocable tokens from the UI (the secret is shown once; only its hash is stored), and every mutation records *which* token performed it. The legacy env tokens still work (`ACTIONSPLANE_API_TOKEN` = admin, `ACTIONSPLANE_API_READ_TOKEN` = viewer); OIDC/SSO maps onto the same roles later.

**No GitHub App? Offline mode** pulls workflows/runs for any list of public repos over the public API — full dashboard, no webhooks. And `actionsplane audit local .` scans a local checkout as a CI gate (non-zero exit on findings).

## What it looks like

<div align="center">

<img src=".github/assets/screenshots/home-dark.png" alt="Home dashboard — fleet posture, attention strip, and per-tab deep links" width="100%">

<em>Home — customizable widgets over the fleet read model; every card deep-links into its tab.</em>

</div>

|  |  |
|---|---|
| <img src=".github/assets/screenshots/security-dark.png" alt="Security tab — findings with severity and one-click Fix"> | <img src=".github/assets/screenshots/campaign-detail-dark.png" alt="Campaign detail — verified-closed count, per-repo breakdown, PR links"> |
| **Security** — findings with a lifecycle, per-repo posture, and a **Fix** that previews the exact diff before it opens a PR. | **Verified closed** — the campaign proves its fixes landed: targeted findings snapshotted at create, re-audited after merge. |
| <img src=".github/assets/screenshots/radar-dark.png" alt="Deprecation radar — deadline-sorted retirements with one-click migrations"> | <img src=".github/assets/screenshots/policy-dark.png" alt="Policy tab — SHA-pin readiness hero and branch-protection rollup"> |
| **Radar** — dated deprecations sorted by deadline. Note the top row: a **SHA-pinned** `upload-artifact` still caught, because the pin was resolved back to `v3.1.3`. | **Policy** — simulate a ruleset before enforcing it, lead with the SHA-pin lane that is enforceable *today*, and read the fleet's real branch protection. |
| <img src=".github/assets/screenshots/cost-dark.png" alt="Cost tab — longest-running and most-expensive workflows"> | <img src=".github/assets/screenshots/pipelines-light.png" alt="Pipelines graph in the light Blueprint theme"> |
| **Cost** — longest-running and most-expensive workflows (Actions-minutes proxy) and queue-latency outliers, with optimization advice. | **Pipelines** — cross-repo trigger chains down to the failing step. Shown in the light *Blueprint* theme; both themes ship. |

<sub>Screenshots are the built-in demo dataset (`scripts/seed_local.py`) — which is why the header badge reads <b>SEEDED</b> rather than a live fleet.</sub>

## Quickstart

**Fastest — prebuilt images, nothing to build.** Pulls the four component images from GHCR and (by
default) keeps them auto-updated as new versions ship:

```sh
cp .env.example .env              # set POSTGRES_PASSWORD + REDIS_PASSWORD (openssl rand -hex 24)
docker compose --env-file .env -f deploy/docker-compose.ghcr.yml pull
docker compose --env-file .env -f deploy/docker-compose.ghcr.yml up -d

open http://localhost:3001        # dashboard (bound to 127.0.0.1 — see deploy/README.md to widen)
open http://localhost:8000/docs   # API
```

> If the images are still private (they are until first published & flipped to Public), `docker login
> ghcr.io` first — see [deploy/README.md](deploy/README.md#the-images).

**Or build from source** (the dev sandbox):

```sh
# full local stack: Postgres + Redis + API + ingestor + worker, auto-migrated (same .env as above)
docker compose --env-file .env -f deploy/docker-compose.full.yml up --build

# demo data, no GitHub App needed — the dataset every screenshot above was taken from
# (4 repos, runs with step trees, findings, drift, pipelines, radar hits, campaigns):
PYTHONPATH=src python scripts/seed_local.py
```

**Or for iterating on the code:**

```sh
make install   # uv sync
make up        # Postgres + Redis
make migrate && make test && make lint
make api       # + make ingestor / make worker (host-run, fast reload)
```

To ingest **real repositories**, create a GitHub App and install it on the repos you want (permissions and webhook setup are documented in `.env.example`) — or use offline mode for public repos, no App needed.

```sh
# CLI highlights
actionsplane audit local .                          # scan a local repo, CI-gate friendly
actionsplane audit all                              # fleet audit via the API
actionsplane campaign preview --op pin-shas --file  # what would change, before anything changes
actionsplane campaign create / status               # create one, wait for its preview, check on it
```

## Deploy

Four paths — Compose (build-from-source or prebuilt+auto-reload), Kubernetes via kustomize
(`deploy/k8s/`) or Helm (`deploy/helm/actionsplane/`) — all covered in **[deploy/README.md](deploy/README.md)**,
including how the GHCR images are built (`edge` on every `master` push, semver on tags) and how to
enable auto-updates (Watchtower for Compose, Keel for k8s). Ships hardened by default: non-root
read-only containers, default-deny NetworkPolicies, Redis auth, ingress TLS, role-based API tokens
(viewer/operator/admin).

## How it's built

FastAPI + SQLAlchemy (async) + Postgres + Redis/arq worker; React + Vite + TanStack Query frontend with SSE live updates; Typer CLI; optional OpenTelemetry tracing end-to-end. 400+ hermetic tests incl. hypothesis property tests on the YAML-edit engine.

**Design principles:** GitHub App, never PATs · webhooks first, polling only as reconciliation · **all edits via PRs**, never a direct push · AST, not regex — edits preserve comments and formatting · fail-closed write gates · self-hosted, no SaaS dependency.

## Project status & roadmap

Feature-complete and hardened in a sandbox; the full install → ingest → audit → dry-run → merged PR → findings-resolved loop is proven against a real GitHub App.

The product now closes the loop it set out to close — find fleet-wide problems, open the PRs, **prove they landed**, and export the evidence:

- **Verified-closed campaigns** — targeted findings are snapshotted at create, so after the PRs merge a re-audit reports *"resolved 41/47"*, not just PR counts.
- **Regression check** — a check on every pull request that warns, or blocks, when it brings back a type of problem that a campaign already fixed in that repo.
- **Compliance evidence export** — a tamper-evident bundle per campaign (printable HTML + JSON + SHA-256 manifest).
- **Advisory watch** — GHSA for the `actions` ecosystem, joined against the actions your fleet uses, alerting the first time a match appears.
- **RBAC with named tokens** — viewer / operator / admin, minted and revoked from the UI, with every mutation attributed.
- **Radar that sees through a SHA pin, and through the action itself** — pinned commits resolve back to their version, and the runtime scan reads the `runs.using` inside consumed (and composite-nested) actions.
- **Governance posture** — effective branch protection per repo, plus a direct-push spot check against GitHub's commit→PR association.
- **Bulk-edit ops** — `pin-shas`, `set-permissions`, `swap-runs-on`, `bump-action-version`, `add-concurrency`, `inject-step`, `sync-template`. All preview-then-apply, all idempotent.

**Next:** consumer graph / blast-radius incident mode (D8), a zizmor `--fix` autofix runner (D1), and OIDC/SSO onto the existing roles. Two items stay blocked on GitHub previews: lockfile (`dependencies:`) coverage and allowed-actions/ruleset posture as IaC drift.

## Contributing

Issues and PRs welcome once the project exits preview. Until then: `make test && make lint` must pass; the CI dogfoods ActionsPlane's own rules (all third-party actions SHA-pinned).

## License

Apache-2.0 — see [`LICENSE`](LICENSE).
