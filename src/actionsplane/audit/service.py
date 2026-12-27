"""Audit service — run the audit engine over a real repo's workflows (plan §5.2, Phase 2).

Ties the pure pieces together with I/O: fetch each workflow file via the GitHub client, parse it,
run the audit engine, and persist findings with lifecycle tracking (upsert by fingerprint, then
resolve anything no longer present). Returns the number of open findings written.
"""

from __future__ import annotations

import logging

from actionsplane.audit.dangling import detect_dangling_references
from actionsplane.audit.engine import audit_workflow
from actionsplane.audit.immutable import resolve_immutable_refs
from actionsplane.audit.parser import parse_workflow
from actionsplane.audit.sha_versions import resolve_sha_versions
from actionsplane.db.models import Repo
from actionsplane.db.repository import (
    clear_notified,
    prune_workflow_relations,
    resolve_stale_findings,
    upsert_finding,
    upsert_workflow_relation,
)
from actionsplane.github.client import GitHubClient
from actionsplane.notifications import Alert, dispatch_many
from actionsplane.observability import span
from actionsplane.relations import extract_relations

log = logging.getLogger(__name__)


async def audit_repo(
    session,
    gh: GitHubClient,
    repo: Repo,
    *,
    publisher_allowlist: set[str] | None = None,
) -> int:
    """Audit every workflow in a repo, persist findings, resolve stale ones. Returns count."""
    with span("audit.audit_repo", **{"repo": f"{repo.owner}/{repo.name}", "repo_id": repo.id}):
        return await _audit_repo(session, gh, repo, publisher_allowlist=publisher_allowlist)


async def _audit_repo(
    session,
    gh: GitHubClient,
    repo: Repo,
    *,
    publisher_allowlist: set[str] | None = None,
) -> int:
    # Phase 1 — all GitHub I/O + pure analysis, BEFORE touching the DB (review §5 M2). An async
    # session only checks a connection out of the pool on its first query, so doing every fetch
    # here means the connection stays in the pool during the slow network calls instead of being
    # held across them — which is what let concurrent sweeps exhaust the pool.
    parsed: list[tuple[str, object]] = []  # (path, workflow)
    # Files this audit could not evaluate (fetch error — 5xx, timeout, rate-limit — or unparseable
    # YAML). Their existing findings must stay open: not seeing a finding in a file we never read
    # is no evidence of a fix, and resolving it fired a false "fix landed" alert (P0 #5).
    unevaluated: set[str] = set()
    listed = await gh.list_workflow_files(repo.owner, repo.name)
    for path in listed:
        try:
            text = await gh.get_file_text(repo.owner, repo.name, path)
        except Exception:  # one bad fetch should not abort the whole repo audit
            log.warning("could not fetch workflow %s/%s:%s", repo.owner, repo.name, path)
            unevaluated.add(path)
            continue
        try:
            parsed.append((path, parse_workflow(text, path)))
        except Exception:
            log.warning("skipping unparseable workflow %s/%s:%s", repo.owner, repo.name, path)
            unevaluated.add(path)

    # Still Phase 1 I/O: resolve which tag-pinned refs across all this repo's workflows are backed
    # by immutable releases, so the audit doesn't nag to SHA-pin a tag that's already tamper-proof
    # (W1). One bounded, ETag-cacheable lookup per distinct tag ref; done before the DB writes.
    all_uses = {ref for _, wf in parsed for ref in wf.all_uses()}
    immutable_refs = await resolve_immutable_refs(gh, all_uses)
    # Still Phase 1 I/O: resolve SHA-pinned refs back to the version tag they are (W8). Persisted on
    # the relation descriptor below so the Deprecation Radar — which is deliberately pure DB reads —
    # can see through a SHA pin without any GitHub access of its own.
    sha_versions = await resolve_sha_versions(gh, all_uses)

    # Phase 2 — DB writes only (connection checked out here, released on commit).
    # A deleted workflow must drop out of the radar / advisory / policy scans (P2 #30).
    await prune_workflow_relations(session, repo_id=repo.id, keep_paths=listed)
    seen: set[str] = set()
    written = 0
    high_alerts: list[dict] = []  # critical/high findings to alert on after the commit
    relation_items: list[dict] = []  # for the repo-level dangling-reference pass
    for path, wf in parsed:
        descriptor = extract_relations(wf)
        resolved_here = {
            u: sha_versions[u] for u in descriptor.get("uses", []) if u in sha_versions
        }
        if resolved_here:
            descriptor["uses_resolved"] = resolved_here
        await upsert_workflow_relation(
            session, repo_id=repo.id, path=path, name=wf.name, descriptor=descriptor
        )
        relation_items.append({"path": path, "name": wf.name, "descriptor": descriptor})
        for finding in audit_workflow(
            wf, publisher_allowlist=publisher_allowlist, immutable_refs=immutable_refs
        ):
            row = finding.as_row(repo_id=repo.id, path=path)
            seen.add(row["fingerprint"])
            await upsert_finding(session, row)
            written += 1
            if str(row.get("severity", "")).lower() in ("critical", "high"):
                high_alerts.append(row)

    # Repo-level pass: dangling workflow_run / missing local reusable-workflow references (needs the
    # full set of this repo's workflows). Same lifecycle as engine findings — resolves when fixed.
    for path, finding in detect_dangling_references(relation_items):
        row = finding.as_row(repo_id=repo.id, path=path)
        if row["fingerprint"] in seen:
            continue
        seen.add(row["fingerprint"])
        await upsert_finding(session, row)
        written += 1
        if str(row.get("severity", "")).lower() in ("critical", "high"):
            high_alerts.append(row)

    resolved = await resolve_stale_findings(
        session, repo_id=repo.id, seen_fingerprints=seen, skip_paths=unevaluated
    )
    # The alert ledger tracks *episodes*: a finding that is open again may alert as resolved again
    # later, and a resolved one may alert as open again if it comes back. Without this the first
    # open/resolve pair silenced that fingerprint forever.
    await clear_notified(
        session,
        [f"finding-resolved:{row['fingerprint']}" for row in high_alerts]
        + [f"finding:{row['fingerprint']}" for row in resolved],
    )
    await session.commit()

    # Notify on new critical/high findings (deduped by fingerprint, so once per finding — not
    # every audit). Done after the commit so a delivery hiccup can't roll back the audit.
    slug = f"{repo.owner}/{repo.name}"
    alerts = [
        Alert(
            f"finding:{row['fingerprint']}",
            "finding.high",
            title=f"{str(row['severity']).title()} finding — {slug}",
            body=f"{row['message']} ({row.get('path') or '?'})",
        )
        for row in high_alerts
    ]

    # The other half of the lifecycle: a finding that stopped being detected. Without this the
    # product only ever tells you things got worse — a merged fix produced silence, so operators
    # had to go re-read the Security tab to learn a campaign worked. Only critical/high, mirroring
    # `finding.high`, so the two events describe the same population opening and closing.
    alerts += [
        Alert(
            f"finding-resolved:{row['fingerprint']}",
            "finding.resolved",
            title=f"Resolved — {slug}",
            body=f"{row['message']} ({row.get('path') or '?'}) is no longer detected.",
        )
        for row in resolved
        if str(row.get("severity", "")).lower() in ("critical", "high")
    ]
    await dispatch_many(session, alerts)
    return written
