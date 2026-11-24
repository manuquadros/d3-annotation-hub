import type { RequestHandler } from "@sveltejs/kit";
import { backendPath, proxy } from "$lib/server/proxy";

const path = (id: string) => backendPath`/projects/${id}/roles/annotator`;

export const DELETE: RequestHandler = (event) =>
    proxy(event, path(event.params.id!), { method: "DELETE" });

export const POST: RequestHandler = (event) =>
    proxy(event, path(event.params.id!), { method: "POST" });
