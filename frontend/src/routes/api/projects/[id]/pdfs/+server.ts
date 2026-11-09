import type { RequestHandler } from "@sveltejs/kit";
import { backendPath, proxy } from "$lib/server/proxy";

/**
 * Queue a batch of PDFs for the ingest worker.
 *
 * The multipart body is streamed straight through — reading it as text would
 * corrupt the PDFs, and reading it as bytes would hold the whole batch in this
 * process's memory — with the client's Content-Type, which carries the part
 * boundary, and its Content-Length, so the backend still sees a sized request
 * rather than a chunked one. The default 30s time-to-first-byte budget is too
 * tight: the backend answers only once every file is on disk, so a batch of
 * multi-megabyte PDFs is given five minutes.
 */
export const POST: RequestHandler = (event) => {
    const length = event.request.headers.get("content-length");

    return proxy(event, backendPath`/projects/${event.params.id!}/pdfs`, {
        method: "POST",
        headers: {
            "Content-Type":
                event.request.headers.get("content-type") ??
                "multipart/form-data",
            ...(length ? { "Content-Length": length } : {}),
        },
        body: event.request.body,
        timeoutMs: 300_000,
    });
};
