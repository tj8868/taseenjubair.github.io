# Architecture — Portfolio CMS

A headless CMS + static site. Content is edited in a server-rendered admin panel,
baked into static HTML at build time, and deployed to GitHub Pages. The published
site never calls the backend.

```
┌─────────────────────────────┐
│        Admin (you)          │
└──────────────┬──────────────┘
               │ edits content
               ▼
┌─────────────────────────────┐
│     FastAPI CMS  (/back)    │
└──────────────┬──────────────┘
               │ saves
               ▼
┌─────────────────────────────┐
│      SQLite portfolio.db    │
└──────┬───────────────┬──────┘
       │               │
       ▼               ▼
┌────────────┐  ┌────────────────────┐
│ /api/site  │  │ cms-snapshot.json  │
└─────┬──────┘  └─────────┬──────────┘
      │                   │
      └─────────┬─────────┘
                ▼
┌─────────────────────────────┐
│         Astro build         │
└──────────────┬──────────────┘
               ▼
          dist/ (static HTML)
               │
               ▼
     git push → GitHub Actions
               │
               ▼
          GitHub Pages
```

The API feeds local builds; the snapshot feeds the deploy build (the CI runner
cannot reach the backend).

## 1. Backend — FastAPI on port 8000 (`backend/app/`)

- **SQLite DB** (`portfolio.db`) with six tables:
  - `AdminUser` — admin accounts (username + password hash).
  - `Profile` — single row (id=1): name, kicker, role, location, bio, photo,
    resume link, accent color, about lead.
  - `AboutSection` / `Interest` — headed prose blocks and interest tags.
  - `Education` — degree rows with sort order.
  - `ContentItem` — published work: YouTube videos, LinkedIn posts, articles,
    talks (platform, title, url, tags, featured, published flags).
- Seeded on startup from `seed.py` (`lifespan` in `main.py`).
- **Public API** (`/api/site`, `/api/profile`, `/api/about`, `/api/education`,
  `/api/content`) — read-only JSON, consumed *only at build time* by Astro.
  CORS locked to `localhost:4321`, GET-only.
- **Admin panel at `/back`** — server-rendered Jinja2 templates
  (`backend/app/templates/`): login, dashboard, profile, about, education,
  content, account. Auth = signed session cookie (8h, `SessionMiddleware`) +
  CSRF token on every POST. Unauthenticated requests redirect to `/back/login`.
  `/` redirects to `/back`. Admin static assets served at `/back/static`;
  uploaded photos live in `static/uploads/`.

## 2. The snapshot bridge

Every admin edit immediately rewrites `frontend/src/data/cms-snapshot.json`
(`update_local_snapshot` in `routers/admin.py`). This is the key trick: the
GitHub Actions runner cannot reach a backend running on a laptop, so the
committed snapshot is what the deploy build actually reads.

## 3. Frontend — Astro static site (`frontend/`)

- `src/lib/cms.ts` resolves content from three sources, in order:
  1. **Live API** (`PUBLIC_CMS_URL`, default `http://127.0.0.1:8000`, 4s
     timeout). On success in a production build, the payload is saved as the
     snapshot.
  2. **Committed snapshot** (`src/data/cms-snapshot.json`) — what the
     GitHub Actions deploy uses.
  3. **Hand-written fallback** (`src/data/site.ts`).
  A build never fails and never silently ships stale content.
- Pages: index, cv, experience, content, publications, research, tools —
  baked to static HTML in `dist/` (directory format, trailing slashes).
- Deploy target: GitHub Pages project site
  `https://tj8868.github.io/taseenjubair.github.io` (see `astro.config.mjs`).

## 4. The Publish button (`POST /back/publish`)

One-click deploy from the admin dashboard:

1. Updates `cms-snapshot.json` from the DB.
2. `git add -A` → commit (skipped if nothing changed).
3. Pushes to `feat/content-backend` **and** `HEAD:main` — the push to `main`
   is what triggers the GitHub Pages rebuild (the deploy workflow builds only
   from `main`).
4. Failures (e.g., missing git credentials on the server;
   `GIT_TERMINAL_PROMPT=0` makes auth failures fail fast) surface as flash
   messages on the dashboard.

## The loop

**Edit at `/back` → snapshot updates → hit Publish → site rebuilds on GitHub Pages.**

## Operational notes

- Default credentials are `admin` / `admin` with a dev secret key
  (`backend/app/config.py`). Change both before exposing this machine.
- `https_only=False` on the session cookie is intentional for plain-HTTP
  localhost; flip it if the backend is ever served over HTTPS.
- Publish depends on stored git credentials on the server; run a manual
  `git push` once to save them if the publish button reports an auth error.
- `.env` in `backend/` can override `secret_key`, admin credentials,
  `database_url`, and `cors_origins` (see `config.py`).