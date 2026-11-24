import { redirect } from "@sveltejs/kit";
import { API_BASE_URL } from "$lib/config";
import type { QueueItem } from "$lib/api";
import type { components } from "$lib/api.generated";
import { showsAnnotationQueue } from "$lib/utils/sidebarQueue";
import type { LayoutServerLoad } from "./$types";

type ProjectRoles = components["schemas"]["ProjectRolesResponse"];

export const load: LayoutServerLoad = async ({ cookies, url }) => {
    const token = cookies.get("auth_token");

    if (!token && url.pathname !== "/login") {
        redirect(302, "/login");
    }

    if (!token)
        return {
            authenticated: false,
            isSuperuser: false,
            isAdmin: false,
            canCurate: false,
            canAnnotate: false,
            isProjectManager: false,
            projects: [],
            currentProjectId: null,
            queue: null,
        };

    const headers = { Authorization: `Bearer ${token}` };

    const [meRes, projectsRes, lastProjectRes] = await Promise.all([
        fetch(`${API_BASE_URL}/me`, { headers }),
        fetch(`${API_BASE_URL}/projects`, { headers }),
        fetch(`${API_BASE_URL}/me/last-project`, { headers }),
    ]);

    if (meRes.status === 401) {
        cookies.delete("auth_token", { path: "/" });
        redirect(302, "/login");
    }

    const me = meRes.ok ? await meRes.json() : null;
    const projects: Array<{ project_id: number; name: string }> = projectsRes.ok
        ? await projectsRes.json()
        : [];
    const lastProject = lastProjectRes.ok ? await lastProjectRes.json() : null;

    // Determine the active project ID. Priority order:
    //   1. ?project=X query param (explicit override, e.g. curation queue)
    //   2. Project ID embedded in the URL path: /projects/{id}/...
    //   3. Stored last-project for this user
    //   4. First project in the user's project list
    const urlProject = url.searchParams.get("project");
    const pathMatch = url.pathname.match(/^\/projects\/(\d+)/);
    const pathProjectId = pathMatch ? Number(pathMatch[1]) : null;
    const currentProjectId: number | null =
        urlProject !== null
            ? Number(urlProject)
            : (pathProjectId ??
              lastProject?.project_id ??
              projects[0]?.project_id ??
              null);

    const isSuperuser = me?.is_super_user === true;
    const isAdmin = me?.can_manage === true || isSuperuser;

    let canCurate = false;
    let canAnnotate = false;
    let isProjectManager = false;
    if (currentProjectId !== null) {
        const rolesRes = await fetch(
            `${API_BASE_URL}/me/project-roles?project_id=${currentProjectId}`,
            { headers },
        );
        if (rolesRes.ok) {
            const body = (await rolesRes.json()) as ProjectRoles;
            canCurate = body.can_curate;
            canAnnotate = body.can_annotate;
            isProjectManager = body.roles.includes("manager");
        }
    }

    // The sidebar queue is layout data, not a widget's own fetch: a PDF the
    // worker finishes mid-session joins the queue on the server, and only a
    // load that reruns — on navigation, or on the import page's
    // `invalidateAll()` — brings it into the sidebar. `null` means the read
    // failed, which the sidebar reports rather than showing an empty queue.
    let queue: QueueItem[] | null = null;
    if (
        currentProjectId !== null &&
        showsAnnotationQueue({ isSuperuser, canAnnotate })
    ) {
        const queueRes = await fetch(
            `${API_BASE_URL}/projects/${currentProjectId}/queue`,
            { headers },
        );
        queue = queueRes.ok ? await queueRes.json() : null;
    }

    return {
        authenticated: true,
        isSuperuser,
        isAdmin,
        canCurate,
        canAnnotate,
        isProjectManager,
        projects,
        currentProjectId,
        queue,
        email: me?.email ?? null,
    };
};
