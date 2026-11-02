# Annotation Hub

Annotation Hub is a biomedical text annotation tool. Annotators work through a
queue of scientific articles, marking up entities (Enzyme, Bacteria, Strain)
and the relations between them. Curators then consolidate the annotators'
snapshots into one canonical annotation per article.

This site documents the *implementation*, for people working on the code.

## Where to go next

| You want to... | Go to |
|---|---|
| Use the application — annotate, curate, manage a project | The **User Guide** at `/docs` in the running application |
| Install and run it locally for the first time | The repository `README.md` |
| Understand how the parts fit together | [Architecture](architecture.md) |
| Understand or change the backend | [Backend](backend/index.md) |
| Understand or change the frontend | [Frontend](frontend/index.md) |
| Look up an endpoint, a database function, a TypeScript symbol | [API](backend/api.md), [Database](backend/db.md), [TypeScript reference](frontend/reference/README.md) |
| Put it on a server | [Deployment](deploy.md) |

The User Guide is not part of this site: it ships inside the application as
mdsvex pages under `frontend/src/routes/docs/`, so that users reach it without
leaving the tool. Behaviour changes that users can see belong there.

## Private dependencies

The backend depends on two packages that are not on PyPI:

- `d3textdb` — the `d3textdb/` folder in this repository, used directly from
  the working tree.
- `xmlparser` — a private repository fetched over SSH at install time. The
  SSH key must be available to `pdm install`.

## Building this site

```bash
make docs-serve   # live-reload server
make docs         # build to site/
```

Both first regenerate the TypeDoc reference from the frontend sources. MkDocs
and its plugins are installed globally with `pipx`:

```bash
pipx install mkdocs
pipx inject mkdocs mkdocs-material "mkdocstrings[python]" mkdocs-awesome-pages-plugin
```
