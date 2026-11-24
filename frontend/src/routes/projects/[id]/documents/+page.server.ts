import { error } from "@sveltejs/kit";
import { API_BASE_URL } from "$lib/config";
import { canManageProject } from "$lib/utils/projectAccess";
import type { components } from "$lib/api.generated";
import type { PageServerLoad } from "./$types";

type AnnotationProgress = components["schemas"]["AnnotationProgress"];

export const load: PageServerLoad = async ({ cookies, params, parent }) => {
    if (!canManageProject(await parent(), Number(params.id)))
        error(403, "Access required");

    const token = cookies.get("auth_token")!;
    const res = await fetch(
        `${API_BASE_URL}/projects/${params.id}/annotation-progress`,
        { headers: { Authorization: `Bearer ${token}` } },
    );
    if (!res.ok) error(res.status, "Could not load annotation progress");
    const progress: AnnotationProgress = await res.json();
    return { projectId: Number(params.id), progress };
};
