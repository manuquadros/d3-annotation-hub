<script>
    /* global digidive */
    /**
     * @typedef {Object} Props
     * @property {import('svelte').Snippet} [children]
     */

    /** @type {Props} */
    import { page } from "$app/stores";
    import { auth } from "$lib/auth.svelte";
    import AnnotationQueue from "$lib/components/AnnotationQueue.svelte";
    import { showsAnnotationQueue } from "$lib/utils/sidebarQueue";
    import ProjectSwitcher from "$lib/components/ProjectSwitcher.svelte";
    import "../styles.css";
    let { children, data } = $props();

    let isLoginPage = $derived($page.url.pathname === "/login");

    /* global __APP_VERSION__ */

    /**
     * @typedef {{ label: string, href?: string }} Crumb
     * @type {Crumb[]}
     */
    let breadcrumbs = $derived.by(() => {
        const path = $page.url.pathname;
        const pd = $page.data;

        if (path === "/") {
            const doi = pd.documentData?.reference?.doi;
            return doi ? [{ label: doi }] : [];
        }
        if (path === "/curate") {
            return [{ label: "Curation Queue" }];
        }
        if (path.startsWith("/curate/")) {
            const doi = pd.data?.reference?.doi;
            const projectId = pd.projectId ?? pd.currentProjectId;
            return [
                {
                    label: "Curation Queue",
                    href: `/curate?project=${projectId}`,
                },
                { label: doi ?? `Reference ${$page.params.refId}` },
            ];
        }
        if (path.includes("/documents")) return [{ label: "Documents" }];
        if (path.includes("/pdfs")) return [{ label: "Import PDFs" }];
        const ontologyDetailMatch = path.match(
            /^\/projects\/(\d+)\/ontologies\/(\d+)$/,
        );
        if (ontologyDetailMatch) {
            const projectId = ontologyDetailMatch[1];
            const ontologyName =
                pd.ontology?.name ?? `Ontology ${ontologyDetailMatch[2]}`;
            return [
                {
                    label: "Ontologies",
                    href: `/projects/${projectId}/ontologies`,
                },
                { label: ontologyName },
            ];
        }
        if (path.includes("/ontologies")) return [{ label: "Ontologies" }];
        if (path.includes("/users")) return [{ label: "Users" }];
        if (/^\/projects\/\d+$/.test(path)) return [{ label: "Management" }];
        if (path === "/admin") return [{ label: "Admin" }];
        if (path === "/projects/new") return [{ label: "New Project" }];
        if (path === "/settings") return [{ label: "Settings" }];
        return [];
    });
</script>

<div class="layout">
    <div id="loader">
        <span></span>
    </div>

    <!-- Page wrapper start -->
    <div
        class="page-wrapper"
        data-sidebar-hidden={!data.authenticated || isLoginPage
            ? "hidden"
            : undefined}
    >
        <!-- Sticky alerts (toasts), empty container -->
        <div class="sticky-alerts"></div>

        <!-- Navbar start -->
        <div class="navbar navbar-top">
            <a href="/" class="navbar-brand ml-20">
                <!-- here goes your database logo -->
                <img src="/digidive/img/Logo D3_1.png" alt="Annotation Hub" />
            </a>

            <a href="//www.dsmz.de/" class="navbar-brand ml-auto">
                <!-- DSMZ Logo is mandatory -->
                <img
                    src="//www.dsmz.de/fileadmin/templates/main/img/logo_en.svg"
                    alt="DSMZ"
                />
            </a>
        </div>

        {#if data.authenticated && !isLoginPage}
            <!-- Sidebar overlay -->
            <div
                class="sidebar-overlay"
                role="button"
                tabindex="-1"
                aria-label="Close sidebar"
                onclick={() => digidive.toggleSidebar()}
                onkeydown={(e) => e.key === "Enter" && digidive.toggleSidebar()}
            ></div>

            <nav class="navbar navbar-bottom">
                <div class="container">
                    <button
                        class="btn btn-action active"
                        type="button"
                        aria-label="Toggle sidebar"
                        onclick={(e) => digidive.toggleSidebar(e.currentTarget)}
                    ></button>

                    {#if breadcrumbs.length > 0}
                        <ul class="breadcrumb navbar-breadcrumb">
                            {#each breadcrumbs as crumb, i (crumb.label)}
                                {@const isLast = i === breadcrumbs.length - 1}
                                <li
                                    class:active={isLast}
                                    aria-current={isLast ? "page" : undefined}
                                >
                                    {#if crumb.href}
                                        <a href={crumb.href}>{crumb.label}</a>
                                    {:else}
                                        {crumb.label}
                                    {/if}
                                </li>
                            {/each}
                        </ul>
                    {/if}

                    <form
                        id="navbar-search"
                        action="/media"
                        method="get"
                        class="nav-search ml-auto"
                        style="margin: 0;"
                    >
                        <div class="input-group">
                            <input
                                type="text"
                                name="search"
                                class="form-control"
                                autocomplete="off"
                                placeholder="Search article"
                            />
                            <div class="input-group-append">
                                <button
                                    class="btn primary"
                                    aria-label="Search article"
                                >
                                    <i class="ph ph-magnifying-glass"></i>
                                </button>
                            </div>
                        </div>
                    </form>
                </div>
            </nav>

            <!-- Sidebar start -->
            <div class="sidebar">
                <div class="sidebar-menu">
                    {#if data.projects.length > 0 && data.currentProjectId !== null}
                        <div class="sidebar-section">
                            <ProjectSwitcher
                                projects={data.projects}
                                currentProjectId={data.currentProjectId}
                                isAdmin={data.isAdmin}
                            />
                        </div>
                    {:else}
                        <div class="sidebar-section">
                            <p class="title">No projects assigned</p>
                        </div>
                    {/if}
                    <div class="divider"></div>
                    <nav>
                        <a class="with-icon" href="/docs">
                            <i class="ph ph-book"></i>
                            Manual
                        </a>
                        <a class="with-icon" href="/settings">
                            <i class="ph ph-sliders"></i>
                            Settings
                        </a>
                        <button
                            type="button"
                            class="with-icon"
                            onclick={() => auth.logout()}
                        >
                            <i class="ph ph-sign-out"></i>
                            Log out
                        </button>
                    </nav>

                    {#if (data.isSuperuser || data.isProjectManager) && data.currentProjectId !== null}
                        <nav>
                            <p class="title">Management</p>

                            <a
                                class="with-icon"
                                href="/projects/{data.currentProjectId}/documents"
                            >
                                <i class="ph ph-file-text"></i>
                                Documents
                            </a>
                            <a
                                class="with-icon"
                                href="/projects/{data.currentProjectId}/pdfs"
                            >
                                <i class="ph ph-file-pdf"></i>
                                Import PDFs
                            </a>
                            <a
                                class="with-icon"
                                href="/projects/{data.currentProjectId}/ontologies"
                            >
                                <i class="ph ph-tree-structure"></i>
                                Ontologies
                            </a>
                            <a
                                class="with-icon"
                                href="/projects/{data.currentProjectId}/users"
                            >
                                <i class="ph ph-users"></i>
                                Users
                            </a>
                            {#if data.isSuperuser}
                                <a class="with-icon" href="/admin">
                                    <i class="ph ph-gear"></i>
                                    Admin
                                </a>
                            {/if}
                        </nav>
                    {/if}

                    {#if data.currentProjectId !== null && showsAnnotationQueue(data)}
                        <nav class="queue-wrapper">
                            <p class="title">Annotation Queue</p>
                            <AnnotationQueue
                                projectId={data.currentProjectId}
                                items={data.queue}
                            />
                        </nav>
                    {/if}

                    {#if data.canCurate}
                        <nav>
                            <p class="title">Curation</p>
                            <a
                                class="with-icon"
                                href="/curate?project={data.currentProjectId}"
                            >
                                <i class="ph ph-check-square"></i>
                                Curation Queue
                            </a>
                        </nav>
                    {/if}
                </div>
            </div>
            <!-- Sidebar end -->
        {/if}

        <!-- Content wrapper start -->
        <div class="content-wrapper">
            <!-- OPTIONAL: title-bar -->
            <div class="content-container">
                <div style="display: contents">{@render children?.()}</div>
            </div>
        </div>
        <!-- Content wrapper end -->

        <div class="page-footer">
            <div class="footer">
                <span> &copy; DSMZ 2026 </span>
                <span class="version">Version: {__APP_VERSION__}</span>
                <a href="/docs/changelog">Changelog</a>
                {#if data.email}
                    <span class="ml-auto">Logged as: {data.email}</span>
                {/if}
            </div>
        </div>
    </div>
    <!-- Page wrapper end -->
</div>
