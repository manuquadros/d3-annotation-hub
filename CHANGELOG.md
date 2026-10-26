# Changelog

All notable changes to this project will be documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed

- The frontend's wire types are now generated from the backend's OpenAPI schema (`pnpm gen:api`) rather than hand-mirrored, and the endpoints that feed them declare a read shape in which nothing is optional. A reference with no PubMed ID no longer fails to load — the frontend had required `pubmed_id` while the backend has always allowed it to be absent for a DOI-identified article.
- The backend's `/reference/` and `/save/` endpoints now send and accept the annotation as a JSON object instead of a JSON string wrapped in one, and every endpoint that previously answered with an undescribed object now declares its response shape. The generated OpenAPI schema therefore describes the whole API, which is what a typed frontend client can be generated from; `pdm run openapi` writes it to `openapi.json`.
- Entity search now matches per-word prefixes through the FTS index instead of scanning for arbitrary substrings, so it stays fast on large ontologies; searching a mid-word fragment (e.g. "bacterium" to find "Mycobacterium") no longer matches, but any leading or non-leading whole-word prefix still does.
- Large ontology imports are faster: the search index's per-row sync triggers are suppressed during a bulk load and the index is rebuilt once at the end.
- Ontology imports are substantially faster still: the entity, triple, and property loaders now write each batch with a few multi-row statements instead of ~7 database round-trips per entity (a 20k-entity load dropped from ~57 s to ~4 s in a local benchmark).
- Ontology import streams uploads, so very large ontologies (e.g. NCBITaxon 1.5 GB+) import without exhausting memory; entity/triple progress shows a running count.
- Sign-in and authenticated requests no longer block the server's async event loop: password hashing (login and change-password) and the per-request auth/permission lookups now run off the loop, so one slow login can't stall every other in-flight request. Each request also fetches its auth row once instead of 2–4 times. Under concurrent load this is a large win — 20 parallel logins dropped from ~3.7 s to ~0.3 s (~12×) in a local benchmark.
- Opening an article for annotation is faster: the referenced entities' names and synonyms are now loaded in a single query instead of two per entity, so an article citing many distinct entities no longer issues hundreds of extra database round-trips (an article referencing 300 entities dropped from ~90 ms to ~7 ms per load in a local benchmark).
- Curation CURIE rename is restricted to proposed (unconfirmed) entities; renaming a confirmed entity is rejected.
- The curation and admin CURIE editors show the rejection reason inline and stay open for correction.
- In the admin panel, a proposed entity's CURIE is edited by clicking the CURIE itself (the "Edit CURIE" button was removed).
- The curation page's CURIE editor now uses the same component as the admin panel, gaining explicit Save/Cancel buttons for consistent behavior.
- Failed create/save/delete actions now show a consistent error message, surfacing the server's reason or a non-JSON gateway/proxy body instead of a generic status or raw JSON.
- Editing an entity's metadata (rename, class/type change, synonym, or URI) no longer rebuilds and re-highlights the whole article body — the annotation render now depends only on where the annotations are, so metadata edits stay instant even on long, heavily annotated articles.
- The annotation sidebar's per-entity mention counts are computed once per edit and shared across the buttons instead of each button rescanning every annotation, keeping the sidebar responsive on documents with many entities and mentions.
- Rendering the annotated article resolves each highlight's position with a single indexed pass over the text instead of re-scanning the whole article per annotation, so opening and re-rendering a heavily annotated article is markedly faster.
- Clicking a highlight or selecting text no longer re-sanitizes the whole article body each time; the field's plain text is computed once and reused, keeping selection and highlight interactions responsive on large articles.
- Annotation undo history is capped at the most recent 100 changes so a long editing session can no longer grow it without bound; older steps beyond that are no longer undoable.
- Adding, deleting, or moving a single annotation no longer re-renders the whole article body: only the affected highlight is updated, so the surrounding text and every other highlight stay untouched. Articles whose annotations overlap each other still re-render in full.
- Entity search-as-you-type and opening/marking-complete an annotation stay fast as the data grows: the name→entity join and the latest-state/latest-snapshot lookups (by project + user + reference) are now indexed, and an ontology import refreshes the query planner's statistics so the search index is actually used. In local benchmarks a search keystroke against a 20k-entity ontology dropped from ~325 ms to ~2.5 ms, and the latest-state lookup from ~1.1 ms to ~0.3 ms.
- The Settings and New Project pages now use the shared management stylesheet.
- The Admin panel now uses the shared management stylesheet, so it matches the other management pages: slightly wider content, even 2rem spacing between sections, marginally larger feedback and table text, bold table headers with hairline rules, and tighter add-user field spacing. The Accept button on a proposed entity is no longer shrunk and nudged out of line with its Reject neighbour.
- The save indicator, project switcher, and class picker now draw their colors from the Digidive palette instead of their own hex values, so they match the rest of the app: the "Saving…"/"Saved"/error pill is brand blue, green, and dark red rather than the brighter shades it used, the selected project and "Create new project" in the project switcher are brand blue rather than near-black, and the switcher and class-picker dropdowns get the same border as every other Digidive popup.

### Fixed

- Renaming a CURIE to one already in use returns a 409 instead of a server error (curation and admin).
- Renaming a CURIE to an empty/whitespace value is rejected (422).
- In the admin panel, a proposed entity's Accept/Reject buttons are disabled while its CURIE rename is in flight.
- Renaming an entity's CURIE preserves SQLite foreign-key enforcement.
- Renaming a proposed entity's CURIE during curation refreshes the review immediately so the save uses the new identifier.
- Curators can rename a legacy proposed entity with no project scope (NULL `project_id`); the rename adopts it into the current project instead of returning 404.
- A rapid double-Enter in the CURIE editor no longer fires a duplicate rename (which showed a spurious error over the successful save).
- Renaming a proposed entity's CURIE during curation no longer fails with a spurious "already in use" error once the entity has been annotated; the rename now updates every annotation-pointer table atomically.
- Proposing an entity with an existing CURIE returns 409, and an empty/whitespace CURIE is rejected (422).
- Deleting a proposed entity that was already curated no longer errors; its curation rows are removed in the cascade.
- Project managers without global admin rights can open a project's Users, Documents, and Ontologies pages.
- Fixed a memory leak in the annotation view: the highlight cards mounted for each annotation are now torn down when the article re-renders, so editing an entity (rename, synonym change, add/delete) no longer leaves orphaned reactive instances accumulating for the life of the session.
- Autosave (both annotation and curation) now aborts an older in-flight save when a newer one starts, so a slow earlier request can no longer land after a newer one and overwrite it with stale data; a save superseded by rapid editing is no longer shown as a save failure.
- The ontology-detail page now shows a consistent number of rows per page: the first page and every Next/Previous step use the same page size, so classes and triples shown on the initial load are no longer skipped when paging forward.
- Filtering or paging the ontology-detail tables can no longer leave stale rows on screen: when a newer filter or page is requested, a slower earlier request is superseded instead of overwriting the table.
- User email addresses are now unique: the database enforces a UNIQUE constraint on `email`, and user creation refuses a second account for an address that already exists, so duplicate accounts (which made login/identity ambiguous) can no longer be created.
- Editing an already-selected class in the annotation editor's class picker no longer blanks the field and swallows the first keystroke; the typed text is kept and the selection clears only once it stops matching.
- Admin and project-management actions that fail on the server (making/removing a project manager, removing a project member, assigning an ontology, removing a project's ontology) now show the reason instead of silently doing nothing, and their buttons are disabled while the request is in flight to prevent double-submits.
- Adding or removing a project member (admin panel and a project's Users page) and deleting a project now refresh the sidebar immediately: the Annotate/Curate links, the project switcher, and the project list no longer show your old roles or a deleted project until the next navigation or reload.
- Saving an annotation now validates the whole body: a malformed pointer, relation, reference, or user (a non-numeric offset or year, a pointer field outside `abstract`/`body`, a missing required field) is rejected with a 422 instead of being accepted and written to the database. Only the annotation's own top-level fields were checked before.
- The admin panel's secondary buttons (Manage, Cancel, Edit, Load more, + New Project and the rest) look and behave like Digidive muted buttons again: a page-local rule of the same name was repainting all 17 of them as small flat grey text and stripping their hover and disabled treatment. The project description column keeps its muted text, now at the same size as the rest of the row.

### Security

- Paginated API list endpoints now reject an out-of-range page size (`limit` outside 1–200, or a negative `offset`) with a 422 instead of returning the entire table.
- Saving an annotation is recorded under the authenticated user and rejected (403) for non-members of the target project.
- Proposing an entity or property requires membership in the target project (403 otherwise).
- Curation CURIE rename is scoped to the caller's project (404 for another project's entity).
- Reading a project's OWL/proposed properties, scoping an entity search to a project, and fetching a project reference now require membership in that project (403 otherwise), so a project's privately coined proposed entities/properties are no longer readable by non-members.
- Ontology import is hardened against malicious XML (entity-expansion/XXE and "billion laughs" bombs) while still accepting OBO namespace entities.
- API proxy routes now percent-encode route and query parameters through a shared helper, closing a path/parameter-smuggling hole where a value such as `..%2Fontologies%2F5` could redirect a token-bearing request to a different backend endpoint. The helper also bounds the upstream time-to-first-byte and no longer forwards backend `Set-Cookie` headers to the browser.
- Login no longer leaks whether an email is registered: a failed sign-in now runs the same bcrypt verification whether or not the account exists, so response time can't be used to enumerate accounts.
- Login and change-password are rate-limited per client IP (default 10/minute each, configurable), throttling password brute-force and enumeration attempts.
- Changing a password now enforces a policy: the new password must be at least 8 characters, differ from the current one, and stay within bcrypt's 72-byte limit (so a long password can't be silently truncated).
- Upgraded the backend dependency set; the `nltk` transitive dependency moved to 3.10.0+, which fixes a path traversal in `FramenetCorpusReader` (CVE-2026-12074), a DNS-rebinding SSRF bypass in `nltk.pathsec` (CVE-2026-12075), and a quadratic ReDoS in `ReviewsCorpusReader` (CVE-2026-12061). None of the affected readers are reachable from the API surface, so this is hardening rather than a fix for a live exposure.
- Refreshed the `apiadapters` lock, which still pinned `nltk` 3.9.4 and so carried a batch of advisories fixed upstream in 3.10.0–3.10.3, among them a critical JVM argument-injection bypass in the Stanford wrappers (CVE-2026-79675); it now pins 3.10.3, the version the backend already resolved. Only a standalone install from that lock was ever exposed — the backend installs `apiadapters` from its path and takes `nltk` from its own lock — and the single `nltk` entry point in the tree is `RegexpTokenizer`, so no Java wrapper, corpus reader, or model loader is reached. CVE-2026-81726 has no fixed release yet and is unreachable for the same reason.

## [0.1.4]

### Added

- Retrieve PubMed abstract when fulltext is not available via PMC.
- Show a progress bar when importing (potentially large) ontologies.
- Extract metadata from the ontology file to populate the import fields.
- Harden ontology metadata extraction against malicious XML entity-expansion in uploaded files.

### Fixed

- Fix internal database error when deleting an ontology that has associated properties or project assignments.
- Project managers who also hold the annotator role can now see the annotation queue in the sidebar.

## [0.1.3] - 2026-05-13

### Added

- Managers can remove references from a project.

### Fixed

- Entity and class search suggestions respect prefix matches. Prefix matches > contains-only matches, and preferred-name matches > synonym-only matches.
- Prevent titles containing inline formatting from being truncated.

### Changed

- Show citation keys instead of PubMed IDs on the annotation queue.
