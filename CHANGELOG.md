# Changelog

All notable changes to this project will be documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Project managers can delete a project's Annotator role from the Users page: curators then annotate and managers decide what goes into the database. Restoring the role brings back the three-role setup.
- The database location can now be set in `config.toml` (`[database]` table), so a deployment can keep it outside the application directory and survive a redeploy. Unset, it stays where it has always been.
- Figures from an imported PDF appear in the article, loaded as separate images so the article text itself stays small; they are visible only to members of a project the PDF was uploaded to.
- A PDF uploaded to a project is parsed in the background and joins the annotation queue as soon as it is ready, without waiting for the rest of the batch.
- An imported PDF's title, authors, journal, volume, pages and year come from the record registered for its DOI; what the parse read off the page is used only where that record is silent, and every field stays blank when there is no DOI or no record for it.
- An article with no author or year to build a citation key from is now listed in the annotation queue under its title, instead of as "0".
- Project managers can upload PDFs to a project. Files are accepted and queued for background parsing straight away; uploading the same PDF twice does not parse it twice, one another project already had parsed joins this project's queue at once, and one whose parse failed is retried by uploading it again.
- Project managers get an Import PDFs page, which uploads a batch and then tracks it: a progress bar over the batch, each PDF shown as queued, parsing, finished with a link into the annotation queue, or failed with the reason. Closing the page or navigating away does not interrupt parsing, and reopening it picks the batch back up.
- Each row in a project's PDF parsing queue is named with the file the manager uploaded, so a failed document can be traced back to the file to send again. Two projects that uploaded the same PDF under different names each see their own.
- From the Documents page, a manager can open an article read-only with its completed annotations and relations highlighted, and click any of them to see who annotated it and which curators approved or rejected it.
- The Documents page shows each article as not started, in progress or ready for curation, with who has completed it and who is still working on it, and counts how many articles are in each status.
- Retrieve PubMed abstract when fulltext is not available via PMC.
- Show a progress bar when importing (potentially large) ontologies.
- Extract metadata from the ontology file to populate the import fields.
- Harden ontology metadata extraction against malicious XML entity-expansion in uploaded files.

### Changed

- In a project where annotators annotate, managers no longer curate; a manager who should curate needs the curator role.
- Removing a PDF-imported article from the last project that has it now also deletes the uploaded file and the figures taken out of it, which cannot be undone. While any other project still has the article, nothing is deleted.
- A PDF batch that declares more than the 512 MB an upload may carry is now turned away as it arrives, with that reason shown, instead of being written to the server's disk first and then partly accepted.
- Reopening an article imported from a PDF no longer re-downloads its figures: the browser keeps them for a week, and when it does check back the server confirms them without resending the images. An article with 12 figures re-transferred 2.1 MB on every visit before, and none of it now.
- Tables and figure captions in an article now stand apart from the surrounding text: tables get ruled cells, a shaded header row and a bold caption above them, figure captions and table footnotes read smaller and greyer than body prose. Applies to articles from PubMed and from an imported PDF alike.
- Adding references to a project by PubMed ID or DOI is now limited to 100 identifiers per request; a larger batch is rejected up front instead of being processed slowly.
- A reference with no PubMed ID no longer fails to load: the frontend required one, while the backend has always allowed a DOI-identified article to omit it. The frontend's wire types are now generated from the backend's OpenAPI schema (`pnpm gen:api`) rather than hand-mirrored.
- The `/reference/` and `/save/` endpoints now send and accept the annotation as a JSON object instead of a JSON string wrapped in one, and every endpoint declares its response shape. The OpenAPI schema therefore describes the whole API; `pdm run openapi` writes it to `openapi.json`.
- Entity search now matches per-word prefixes through the FTS index instead of scanning for arbitrary substrings, so it stays fast on large ontologies; searching a mid-word fragment (e.g. "bacterium" to find "Mycobacterium") no longer matches, but any leading or non-leading whole-word prefix still does.
- Large ontology imports are faster: the search index's per-row sync triggers are suppressed during a bulk load and the index is rebuilt once at the end.
- Ontology imports are substantially faster still: the entity, triple, and property loaders now write each batch with a few multi-row statements instead of ~7 database round-trips per entity (a 20k-entity load dropped from ~57 s to ~4 s in a local benchmark).
- A batch of PDFs is streamed to the backend as it arrives instead of being held whole in the frontend server's memory, so it costs that server a little over its own size rather than about four times it in a local benchmark. The upload size limit can be raised further on the same machine.
- Ontology import streams uploads, so very large ontologies (e.g. NCBITaxon 1.5 GB+) import without exhausting memory; entity/triple progress shows a running count.
- Sign-in and authenticated requests no longer block the server's event loop, so one slow login can't stall every other request in flight. 20 parallel logins dropped from ~3.7 s to ~0.3 s (~12×) in a local benchmark.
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
- Entity search-as-you-type and opening or marking an annotation complete stay fast as the data grows. Against a 20k-entity ontology, a search keystroke dropped from ~325 ms to ~2.5 ms and the latest-state lookup from ~1.1 ms to ~0.3 ms in a local benchmark.
- The Settings and New Project pages now use the shared management stylesheet.
- The Admin panel now uses the shared management stylesheet, so it matches the other management pages: wider content, even spacing between sections, slightly larger feedback and table text, bold table headers with hairline rules. A proposed entity's Accept button is no longer shrunk and out of line with its Reject neighbour.
- The save indicator, project switcher, and class picker now draw their colors from the Digidive palette, so they match the rest of the app: the "Saving…"/"Saved"/error pill is brand blue, green, and dark red; the selected project and "Create new project" are brand blue rather than near-black; both dropdowns get the standard Digidive border.
- The PDF import page now shows a progress bar per document, with a live page count, instead of one bar averaged across the whole batch. A document's bar appears only while it is being parsed and disappears the moment it finishes.

### Fixed

- Adding a user no longer fails with a server error on a database created before email addresses were made unique.
- An article from a PDF now reaches the sidebar annotation queue as soon as the parse finishes, instead of only after a full page reload. The queue also follows a switch to another project.
- Starting the API and the PDF import worker at the same moment against a new or newly upgraded database no longer kills one of them: whichever starts second now waits for the first to finish setting the database up instead of failing and needing a restart.
- Restarting the PDF import worker no longer leaves the document it was parsing stuck as parsing for hours. The document goes back in the queue as the worker starts, so it is taken up again straight away.
- Moving the server's PDF staging directory no longer strands the PDFs already queued in it: the import worker looks for each one wherever that directory points now, rather than where it pointed when the PDF was uploaded.
- A queued PDF whose uploaded file is no longer on the server now says so on the Import PDFs page and asks for it to be uploaded again, instead of failing with a filesystem error.
- A PDF with a page the OCR server never finishes reading is now marked failed after a retry, with a reason saying the same page will stop it again, instead of being read from the start over and over while the rest of the queue waits behind it. A server that is simply down is still waited out as before.
- A PDF that the import worker takes up again and again without any parse ever finishing is now marked failed, with that reason on the Import PDFs page, instead of being retried forever while the rest of the queue waits behind it. Uploading it again retries it.
- A PDF stuck behind an OCR server outage that never comes back is now marked failed, with that reason on the Import PDFs page, once the outage has far outlasted an ordinary restart. Before, it retried silently forever with no visible failure. A brief outage or restart is still waited out as before.
- A PDF refused during an upload now says why it was refused — it is not a PDF, it is over the size limit for one file, or the batch had no room left for it — instead of listing the filename with no explanation.
- Asking for the import progress of a project that does not exist now says so, instead of answering as though the project were there with nothing queued.
- An uploaded PDF can no longer end up in a project's annotation queue twice. When a document took long enough that its parse was picked up a second time, both copies were added; now only one is, and the parse that lost the document is reported instead of being silently dropped.
- An article imported from a PDF no longer shows a year of "0" where it has no year. The year is now left blank, like the journal, volume and pages a PDF does not carry, in the article header, the curation queue and header, and the project documents table.
- An article imported from a PDF whose title the parser could not find no longer shows a section heading such as "Materials and methods" or "Results" as its title. Its title is left blank instead, unless its DOI record supplies one.
- The annotation queue sidebar no longer appends a year of "0" to a reference's citation key when it has authors but no year. The key now shows the authors alone.
- An article whose stored text cannot be parsed now reports that plainly instead of opening as a blank article with no explanation.
- A project that added a PDF-imported article by DOI can now see its figures. Previously only the project that originally uploaded the PDF could load them; the article text was visible either way.
- The curation claims list no longer comes up empty when one article's stored text cannot be parsed. The other claims are listed as usual and the affected evidence says its text could not be displayed, instead of the whole page looking like a project with nothing to curate.
- An article identified by a DOI alone, or by no identifier at all, can now be opened from the annotation queue, annotated and saved. Previously the queue listed it but opening it answered "not found", and re-saving detached the annotation. Links by PubMed ID keep working.
- Renaming a CURIE to one already in use returns a 409 instead of a server error (curation and admin).
- A PDF's author list in the annotation queue no longer glues the paper's affiliation-superscript digits onto the name or reverses given/family name order when no DOI record supplies the authors.
- A PDF that is re-parsed after its DOI record becomes available now updates the stored title, authors, journal, volume, number, pages and year, instead of leaving an earlier, metadata-less parse's guesses (such as a section heading read as the title) stuck in the annotation queue.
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
- The admin panel's secondary buttons (Manage, Cancel, Edit, Load more, + New Project and the rest) look and behave like Digidive muted buttons again, with their hover and disabled treatment restored; a page-local rule had repainted all 17 as small flat grey text. The project description column keeps its muted text at the row's size.
- Fix internal database error when deleting an ontology that has associated properties or project assignments.
- Project managers who also hold the annotator role can now see the annotation queue in the sidebar.
- Pages no longer stall or error while another user's save is being written: reading the database and writing to it no longer lock each other out.
- Archiving a project now deletes the uploaded PDF and figure crops of any imported article this was the last project holding, instead of leaving them on disk with nothing pointing at them. While any other project still holds the article, nothing is deleted.
- A PDF import that fails for good — a corrupt file, a repeated crash, or an OCR outage that never recovers — no longer leaves its figure crops on disk forever with nothing pointing at them; they are now deleted along with the failure.

### Security

- Paginated API list endpoints now reject an out-of-range page size (`limit` outside 1–200, or a negative `offset`) with a 422 instead of returning the entire table.
- Saving an annotation is recorded under the authenticated user and rejected (403) for non-members of the target project.
- Proposing an entity or property requires membership in the target project (403 otherwise).
- Curation CURIE rename is scoped to the caller's project (404 for another project's entity).
- Reading a project's OWL/proposed properties, scoping an entity search to a project, and fetching a project reference now require membership in that project (403 otherwise), so a project's privately coined proposed entities/properties are no longer readable by non-members.
- Saving an annotation can no longer add an entity to the vocabulary outright: an entity not already known is saved as a proposal awaiting review, and saving no longer changes the names or synonyms of an ontology or accepted entity.
- Opening, saving or marking complete an article now requires that the article belong to the project it is requested under. With a hand-crafted link, a reader could previously read the full text of, and write annotations against, any article in the database from any project they belonged to.
- Ontology import is hardened against malicious XML (entity-expansion/XXE and "billion laughs" bombs) while still accepting OBO namespace entities.
- API proxy routes now percent-encode route and query parameters, closing a parameter-smuggling hole where a value such as `..%2Fontologies%2F5` could redirect a token-bearing request to a different backend endpoint. They also bound the upstream time-to-first-byte and no longer forward backend `Set-Cookie` headers to the browser.
- Login no longer leaks whether an email is registered: a failed sign-in now runs the same bcrypt verification whether or not the account exists, so response time can't be used to enumerate accounts.
- Login and change-password are rate-limited per client IP (default 10/minute each, configurable), throttling password brute-force and enumeration attempts.
- Changing a password now enforces a policy: the new password must be at least 8 characters, differ from the current one, and stay within bcrypt's 72-byte limit (so a long password can't be silently truncated).
- Upgraded the backend dependencies; `nltk` moved to 3.10.0+, fixing a path traversal in `FramenetCorpusReader` (CVE-2026-12074), a DNS-rebinding SSRF bypass (CVE-2026-12075), and a quadratic ReDoS (CVE-2026-12061). None of the affected readers are reachable from the API surface, so this is hardening, not a live exposure.
- Refreshed the `apiadapters` lock from `nltk` 3.9.4 to 3.10.3, clearing advisories including a critical JVM argument-injection bypass in the Stanford wrappers (CVE-2026-79675). Only a standalone install from that lock was exposed, and its one `nltk` entry point, `RegexpTokenizer`, reaches no Java wrapper — nor the unfixed CVE-2026-81726.
- Removing a reference from a project now requires that the project actually held it (404 otherwise). A project manager could previously delete another project's imported PDF and its figures by guessing that project's reference id.

## [0.1.3] - 2026-05-13

### Added

- Managers can remove references from a project.

### Fixed

- Entity and class search suggestions respect prefix matches. Prefix matches > contains-only matches, and preferred-name matches > synonym-only matches.
- Prevent titles containing inline formatting from being truncated.

### Changed

- Show citation keys instead of PubMed IDs on the annotation queue.
