# How the pieces fit together

Annotation Hub is split into a browser-based frontend and a server-side
backend that communicate over HTTP.

![The Annotation Hub technology stack](tech-stack.svg)

## Frontend

[SvelteKit](https://kit.svelte.dev/) is the application framework, handling
server-side rendering and routing. It uses Svelte 5, whose runes system
(`$state`, `$derived`, `$effect`) provides the fine-grained reactivity the
annotation UI depends on. Everything is written in TypeScript.

[Zod](https://zod.dev/) schemas validate data at the boundary between the
frontend and the backend. Because Zod infers types from those schemas, the
same declaration drives both the runtime check and the TypeScript type, so
there is one source of truth for each data shape.

## The proxy in between

The browser never talks to the backend directly. SvelteKit's server routes
act as a proxy: they receive the request from the browser, attach the
authentication token, and forward it to the backend API. The JWT lives in an
HttpOnly cookie that the browser sends automatically but client-side
JavaScript cannot read — only the server routes can reach it.

This is the single most consequential design decision in the codebase, and
[the frontend page](frontend/index.md) works through what it means for
anyone adding a feature.

## Backend

[FastAPI](https://fastapi.tiangolo.com/) exposes the REST API and generates
the OpenAPI description from the code itself. It runs on Python 3.13 with
dependencies managed by PDM. SQLAlchemy maps Python objects to database
tables and builds the queries; the database is SQLite, an embedded engine
that runs as a file beside the application rather than as a separate server.

## The request path

The browser runs the Svelte application, which calls a SvelteKit server route
over HTTPS. That route proxies the request to FastAPI, which reads or writes
through SQLAlchemy to the SQLite file and answers back along the same path.
