# ActionsPlane UI

React + Vite + TanStack Query dashboard for the ActionsPlane control plane.

```sh
npm install
npm run dev      # http://localhost:5173, proxies /api -> FastAPI on :8000
npm run build    # type-check + production build to dist/
npm run lint     # type-check the app and the browser tests
npm run test:e2e # build, then run the browser tests
```

Views, grouped as in the navigation rail:

- **Home:** customizable fleet overview.
- **Observe:** Runs (with run detail, jobs and per-workflow metrics), Pipelines, Cost.
- **Audit:** Security, Drift, Radar (deprecations), Advisories, Policy.
- **Act:** Campaigns, Activity (audit trail).
- **Manage:** Settings (notifications, repositories, access control), Docs.

## Browser tests

The tests in `e2e/` use [Playwright](https://playwright.dev) and run against the production build.
Install the browser once with `npx playwright install chromium`.

They never reach a real server. Every API response comes from `e2e/mocks.ts`, and a test fails if the
app makes a request with no mock or throws an uncaught error. To write one, import `test` and `expect`
from `e2e/fixtures.ts`, not from Playwright. To give one test other data, change its `mocks` before
`page.goto`.

The mocks use the types in `src/types.ts`, so `npm run lint` catches a mismatch with the app. Nothing
compares them with the Python API: when a response changes there, update `src/types.ts` and the mocks
in the same PR.

## Live updates

Live updates arrive over Server-Sent Events (`/api/v1/events/stream`)
and invalidate the React Query caches for sub-second refresh.
