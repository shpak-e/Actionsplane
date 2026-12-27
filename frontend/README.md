# ActionsPlane UI

React + Vite + TanStack Query dashboard for the ActionsPlane control plane.

```sh
npm install
npm run dev      # http://localhost:5173, proxies /api -> FastAPI on :8000
npm run build    # type-check + production build to dist/
```

Views, grouped as in the navigation rail:

- **Home:** customizable fleet overview.
- **Observe:** Runs (with run detail, jobs and per-workflow metrics), Pipelines, Cost.
- **Audit:** Security, Drift, Radar (deprecations), Advisories, Policy.
- **Act:** Campaigns, Activity (audit trail).
- **Manage:** Settings (notifications, repositories, access control), Docs.

Live updates arrive over Server-Sent Events (`/api/v1/events/stream`)
and invalidate the React Query caches for sub-second refresh.
