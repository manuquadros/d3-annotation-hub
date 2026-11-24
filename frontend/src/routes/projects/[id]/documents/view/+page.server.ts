import { error } from "@sveltejs/kit";
import { API_BASE_URL } from "$lib/config";
import { canManageProject } from "$lib/utils/projectAccess";
import type { components } from "$lib/api.generated";
import type { PageServerLoad } from "./$types";

type ReferenceProvenance = components["schemas"]["ReferenceProvenanceOut"];

export const load: PageServerLoad = async ({
    cookies,
    params,
    parent,
    url,
}) => {
    if (!canManageProject(await parent(), Number(params.id)))
        error(403, "Access required");

    const ref = url.searchParams.get("ref");
    if (!ref) error(400, "No document selected");

    const token = cookies.get("auth_token")!;
    const query = new URLSearchParams({ ref_identifier: ref });
    const res = await fetch(
        `${API_BASE_URL}/projects/${params.id}/provenance?${query}`,
        { headers: { Authorization: `Bearer ${token}` } },
    );
    if (res.status === 404) error(404, "Document not found");
    if (!res.ok) error(res.status, "Could not load annotations");
    const provenance: ReferenceProvenance = await res.json();
    return { provenance };
};
