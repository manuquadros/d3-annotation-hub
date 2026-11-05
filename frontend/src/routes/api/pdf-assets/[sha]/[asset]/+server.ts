import type { RequestHandler } from "@sveltejs/kit";
import { backendPath, proxy } from "$lib/server/proxy";

/** Figure crops from a parsed PDF: article content, so behind the cookie. */
export const GET: RequestHandler = (event) =>
    proxy(
        event,
        backendPath`/pdf-assets/${event.params.sha!}/${event.params.asset!}`,
    );
