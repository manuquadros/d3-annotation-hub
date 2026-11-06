import { error } from "@sveltejs/kit";
import { canManageProject } from "$lib/utils/projectAccess";
import type { PageServerLoad } from "./$types";

export const load: PageServerLoad = async ({ params, parent }) => {
    if (!canManageProject(await parent(), Number(params.id)))
        error(403, "Access required");

    // The jobs themselves are not loaded here: the page polls for them from
    // the moment it mounts, so a server-rendered copy would only be a second,
    // immediately stale source for the same rows.
    return { projectId: Number(params.id) };
};
