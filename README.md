# Annotation Hub

Annotation Hub is a biomedical text annotation tool. Annotators work through a
queue of scientific articles, marking up entities (Enzyme, Bacteria, Strain)
and the relations between them; curators then consolidate the annotators'
snapshots into one canonical annotation per article.

The repository is a monorepo: a Python/FastAPI backend and a SvelteKit
frontend.

## Requirements

- Python 3.13 and [pdm](https://pdm-project.org/)
- Node.js and [pnpm](https://pnpm.io/) (npm and yarn are blocked by a
  `preinstall` hook)
- An Ed25519 SSH key pair for token signing, and SSH access to the private
  `xmlparser` repository

## Quick start

Backend — from `backend/`:

```bash
pdm install
pdm run dev
```

`pdm install` needs a `config.toml` and the signing keys in place first; see
the [backend setup guide](docs/backend/index.md) for both.

Frontend — from `frontend/`:

```bash
pnpm install
pnpm dev
```

Point the frontend at the backend by writing `VITE_API_URL=http://localhost:8000`
into `frontend/.env`.

## Documentation

The documentation is a MkDocs site under `docs/`. Build and serve it locally:

```bash
make docs-serve
```

- [Backend](docs/backend/index.md) — configuration, API reference, database
  access, authentication
- [Frontend](docs/frontend/index.md) — auth flow, annotation and curation
  views, generated TypeScript reference
- [Deployment](docs/deploy.md) — deploying to a Linux VM with systemd and nginx

## Contributing

Working conventions, test commands and architecture notes for both components
live in [CLAUDE.md](CLAUDE.md). The backlog is a
[ticketkit](https://github.com/manuquadros/ticketkit) shard set under
`tickets/`; pick work with `pdm run tickets` from that directory.

## License

See [LICENSE](LICENSE).
