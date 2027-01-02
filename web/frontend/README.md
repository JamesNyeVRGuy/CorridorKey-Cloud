# Web UI

The CorridorKey Cloud site: Next.js 16 (App Router), React 19 and TypeScript.

```bash
npm ci
npm run dev          # development server
npm test             # unit tests
npm run lint
npm run typecheck
npm run build
```

Pages are in `app/`, shared components in `components/`, and API and state code in `lib/`.

The site needs the API behind the same address. [`develop/`](../../develop/README.md) starts
everything together, with hot reload.
