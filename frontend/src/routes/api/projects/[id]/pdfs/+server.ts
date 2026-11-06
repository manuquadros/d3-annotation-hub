import type { RequestHandler } from "@sveltejs/kit";
import { backendPath, proxy } from "$lib/server/proxy";

/**
 * Queue a batch of PDFs for the ingest worker.
 *
 * The multipart body is forwarded as bytes — reading it as text would corrupt
 * the PDFs — with the client's Content-Type, which carries the part boundary.
 * The default 30s time-to-first-byte budget is too tight: the backend answers
 * only once every file is on disk, so a batch of multi-megabyte PDFs is given
 * five minutes.
 */
export const POST: RequestHandler = async (event) =>
    proxy(event, backendPath`/projects/${event.params.id!}/pdfs`, {
        method: "POST",
        headers: {
            "Content-Type":
                event.request.headers.get("content-type") ??
                "multipart/form-data",
        },
        body: await event.request.arrayBuffer(),
        timeoutMs: 300_000,
    });
