import { error } from "@sveltejs/kit";
import { API_BASE_URL } from "$lib/config";
import { canManageProject } from "$lib/utils/projectAccess";
import type { PageServerLoad } from "./$types";

export const load: PageServerLoad = async ({ cookies, params, parent }) => {
    if (!canManageProject(await parent(), Number(params.id)))
        error(403, "Access required");

    const token = cookies.get("auth_token")!;
    const headers = { Authorization: `Bearer ${token}` };
    const [res, projectRes] = await Promise.all([
        fetch(`${API_BASE_URL}/projects/${params.id}/members`, { headers }),
        fetch(`${API_BASE_URL}/projects/${params.id}`, { headers }),
    ]);
    const members = res.ok ? await res.json() : [];
    // Two-tier projects have no annotator role to offer.
    const curatorsAnnotate: boolean = projectRes.ok
        ? (await projectRes.json()).curators_annotate
        : false;
    return { projectId: Number(params.id), members, curatorsAnnotate };
};
