# Frontend

The frontend is a [SvelteKit](https://kit.svelte.dev/) application using
Svelte 5 runes syntax, managed with `pnpm`. It serves two workspaces — the
annotator's view and the curator's view — and proxies every backend call
through its own server routes.

This page explains how the application is put together. For the user guide —
how to annotate an article, how to curate one — read the **User Guide**
served by the running application at `/docs`; it is written for annotators,
curators and managers rather than for developers. Per-symbol API
documentation generated from TSDoc comments is in the
[Reference](reference/README.md) section.

## Why the JWT never reaches client JavaScript

A token held in client-side JavaScript can be read by any script on the page.
This application keeps it out of reach entirely:

1. The login page calls `auth.login()`, which posts to `/api/login`, a
   SvelteKit **server** route.
2. That server route calls the backend `/token`, receives the JWT, and sets it
   as an HttpOnly, SameSite=Strict cookie on the SvelteKit domain. The
   response body carries no token.
3. Every later API call goes through a SvelteKit proxy route under
   `src/routes/api/`. Those routes read the cookie server-side and add the
   `Authorization: Bearer <token>` header before forwarding to the backend.
4. `+layout.server.ts` reads the same cookie to gate routes, redirecting to
   `/login` when it is absent.

The consequence for anyone adding a feature: the proxy routes are the only
files that may touch the cookie or call the backend directly. A component that
calls the backend URL itself will be unauthenticated.

## How annotated text is rendered

The article arrives as HTML and has to be shown with annotation spans layered
over it, which means injecting markup rather than rendering a component tree:

1. `+page.ts` calls `fetchReference()`, which hits the `/api/reference` proxy.
2. `AnnotationState` (`src/lib/annotation.svelte.ts`) holds entities, pointers
   and relations as reactive `$state`.
3. `ArticleBody.svelte` runs `annotateHTMLString()` from a Svelte `{@attach}`
   directive. It sanitizes the article HTML with DOMPurify, injects it, then
   mounts a `ResourceCard` component over each annotated span.

Because those cards are mounted imperatively with `mount()`, they have no
parent to tear them down — the attachment must return an `unmount()` teardown
or the reactive state leaks.

## How the curation view assembles its data

The curator sees every annotator's snapshot merged into one set of decision
tables. `src/routes/curate/[refId]/+page.server.ts` loads the snapshots and
exports the merged types; `+page.svelte` renders the tables beside the article
text and records accept/reject decisions against each entity, mention group and
individual mention.

Two details are easy to get wrong when editing this view:

- **Agreement is expressed as CSS classes**, not as a value the component
  branches on: `agreement-full`, `agreement-partial`, `agreement-low` and
  `accepted`. The stylesheet owns what each one looks like.
- **Decisions autosave on a debounce.** Overlapping saves are sequenced by
  `SaveSequencer` (`src/lib/utils/saveSequencer.ts`), which aborts the
  in-flight request and exposes `isCurrent()`. Do not hand-roll an
  `AbortController` beside it.

## Key files

| File | Description |
|---|---|
| `src/lib/config.ts` | Single source for `API_BASE_URL` |
| `src/lib/types.ts` | Zod schemas and TypeScript types |
| `src/lib/annotation.svelte.ts` | `AnnotationState` class and `annotateHTMLString()` |
| `src/lib/utils/autosave.ts` | Debounced save for the annotator view |
| `src/lib/utils/saveSequencer.ts` | Latest-wins sequencing for overlapping requests |
| `src/routes/api/*/+server.ts` | Proxy routes — the only callers of the backend |
| `src/routes/curate/[refId]/` | Curation view and its data loader |
| `src/routes/docs/` | The in-app User Guide (mdsvex `.svx` pages) |

## Commands

Run these from `frontend/`:

```bash
pnpm dev         # development server
pnpm build       # production build
pnpm check       # type-check
pnpm lint        # lint and format check
pnpm test        # unit tests (vitest)
pnpm build:docs  # regenerate the TypeDoc reference
```

`pnpm test:e2e` additionally needs a running backend and `E2E_USERNAME` /
`E2E_PASSWORD` in the environment.
