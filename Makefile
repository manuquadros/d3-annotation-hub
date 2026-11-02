.PHONY: docs docs-frontend docs-build docs-serve

docs-frontend:
	cd frontend && pnpm build:docs

docs-build: docs-frontend
	mkdocs build

docs-serve: docs-frontend
	mkdocs serve

docs: docs-build
