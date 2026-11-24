<script lang="ts">
    import { SvelteSet } from "svelte/reactivity";
    import { invalidateAll } from "$app/navigation";
    import "$lib/styles/management.css";
    import { errorDetail } from "$lib/utils/http";

    interface Result {
        imported: number;
        already_in_project: number;
        not_found: string[];
    }

    let { data } = $props();

    const STATUS = {
        not_started: { label: "Not started", badge: "muted" },
        in_progress: { label: "In progress", badge: "signal" },
        ready_for_curation: { label: "Ready for curation", badge: "primary" },
    } as const;

    const documents = $derived(data.progress.documents);
    const required = $derived(data.progress.required_annotators);
    const counts = $derived({
        not_started: documents.filter((d) => d.status === "not_started").length,
        in_progress: documents.filter((d) => d.status === "in_progress").length,
        ready_for_curation: documents.filter(
            (d) => d.status === "ready_for_curation",
        ).length,
    });
    let input = $state("");
    let submitting = $state(false);
    let result = $state<Result | null>(null);
    let errorMessage = $state<string | null>(null);
    const removing = new SvelteSet<number>();

    async function handleRemove(referenceId: number) {
        removing.add(referenceId);
        try {
            const res = await fetch(
                `/api/projects/${data.projectId}/references/${referenceId}`,
                { method: "DELETE" },
            );
            if (res.ok) {
                await invalidateAll();
            } else {
                errorMessage = `Failed to remove reference: ${await errorDetail(res)}`;
            }
        } catch (err) {
            errorMessage = String(err);
        } finally {
            removing.delete(referenceId);
        }
    }

    async function handleSubmit(e: SubmitEvent) {
        e.preventDefault();
        submitting = true;
        result = null;
        errorMessage = null;

        const identifiers = input
            .split(/[\n,]+/)
            .map((s) => s.trim())
            .filter(Boolean);

        if (identifiers.length === 0) {
            submitting = false;
            return;
        }

        try {
            const res = await fetch(
                `/api/projects/${data.projectId}/references`,
                {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ identifiers }),
                },
            );

            if (!res.ok) {
                errorMessage = await errorDetail(res);
            } else {
                result = await res.json();
                if (result!.imported > 0) {
                    input = "";
                    await invalidateAll();
                }
            }
        } catch (err) {
            errorMessage = String(err);
        } finally {
            submitting = false;
        }
    }
</script>

<div class="page">
    <h1>Documents</h1>

    <section class="card">
        <p class="hint">
            Enter PubMed IDs or DOIs (one per line, or comma-separated).
            Matching references already in the database will be added to this
            project's annotation queue.
        </p>

        <form onsubmit={handleSubmit}>
            <textarea
                bind:value={input}
                placeholder="36828727&#10;10.1038/s41586-023-05881-4&#10;37001221"
                rows={6}
                disabled={submitting}></textarea>

            {#if errorMessage}
                <p class="error">{errorMessage}</p>
            {/if}

            {#if result}
                <div class="feedback">
                    <p>
                        {result.imported === 1
                            ? "1 reference imported into the project."
                            : `${result.imported} references imported into the project.`}
                    </p>
                    {#if result.already_in_project > 0}
                        <p>
                            {result.already_in_project === 1
                                ? "1 reference was already in the project and was not imported again."
                                : `${result.already_in_project} references were already in the project and were not imported again.`}
                        </p>
                    {/if}
                    {#if result.not_found.length > 0}
                        <p class="warn">
                            {result.not_found.length === 1
                                ? "1 identifier was not found in the database:"
                                : `${result.not_found.length} identifiers were not found in the database:`}
                            <span class="monospace"
                                >{result.not_found.join(", ")}</span
                            >
                        </p>
                    {/if}
                </div>
            {/if}

            <button
                type="submit"
                class="btn primary filled"
                disabled={submitting || !input.trim()}
            >
                {submitting ? "Importing…" : "Import references"}
            </button>
        </form>
    </section>

    <section class="card">
        <h2>Annotation status</h2>
        <p class="hint">
            Each document needs {required} completed
            {required === 1 ? "annotation" : "annotations"} before it enters the curation
            queue.
        </p>
        <p>
            <span class="badge muted">Not started: {counts.not_started}</span>
            <span class="badge signal">In progress: {counts.in_progress}</span>
            <span class="badge primary"
                >Ready for curation: {counts.ready_for_curation}</span
            >
        </p>
    </section>

    {#if documents.length > 0}
        <section class="card">
            <h2>Documents in this project ({documents.length})</h2>
            <table>
                <thead>
                    <tr>
                        <th>Document</th>
                        <th>Identifier</th>
                        <th>Status</th>
                        <th>Completed</th>
                        <th>In progress</th>
                        <th></th>
                    </tr>
                </thead>
                <tbody>
                    {#each documents as doc (doc.reference_id)}
                        <tr>
                            <td class="title">
                                <a
                                    href="/projects/{data.projectId}/documents/view?ref={encodeURIComponent(
                                        doc.ref,
                                    )}">{doc.citation}</a
                                >
                            </td>
                            <td class="monospace doi">
                                {#if doc.pubmed_id != null}
                                    <div>PMID {doc.pubmed_id}</div>
                                {/if}
                                {#if doc.doi}
                                    <div>DOI {doc.doi}</div>
                                {/if}
                                {#if doc.pubmed_id == null && !doc.doi}
                                    —
                                {/if}
                            </td>
                            <td>
                                <span class="badge {STATUS[doc.status].badge}"
                                    >{STATUS[doc.status].label}</span
                                >
                            </td>
                            <td>
                                {doc.completed_by.length}/{required}
                                {#if doc.completed_by.length > 0}
                                    <br /><small
                                        >{doc.completed_by.join(", ")}</small
                                    >
                                {/if}
                            </td>
                            <td>
                                {#if doc.in_progress_by.length > 0}
                                    <small
                                        >{doc.in_progress_by.join(", ")}</small
                                    >
                                {:else}
                                    —
                                {/if}
                            </td>
                            <td class="remove-cell">
                                <button
                                    class="remove-btn"
                                    onclick={() =>
                                        handleRemove(doc.reference_id)}
                                    disabled={removing.has(doc.reference_id)}
                                    title="Remove from project"
                                    aria-label="Remove {doc.citation} from project"
                                    >×</button
                                >
                            </td>
                        </tr>
                    {/each}
                </tbody>
            </table>
        </section>
    {/if}
</div>

<style>
    textarea {
        width: 100%;
        padding: 0.5rem;
        border: 1px solid #ccc;
        border-radius: 4px;
        font-size: 0.9rem;
        font-family: monospace;
        resize: vertical;
        box-sizing: border-box;
    }

    textarea:disabled {
        background: #f5f5f5;
    }

    .feedback {
        background: #f0f7f0;
        border: 1px solid #c3dfc3;
        border-radius: 4px;
        padding: 0.75rem 1rem;
        font-size: 0.9rem;
    }

    .feedback p {
        margin: 0 0 0.25rem;
    }

    .feedback p:last-child {
        margin-bottom: 0;
    }

    .warn {
        color: #7a5500;
    }

    .monospace {
        font-family: monospace;
    }

    td.doi {
        font-size: 0.85rem;
        color: #555;
        white-space: nowrap;
    }

    td.title {
        font-weight: 500;
    }

    td.remove-cell {
        width: 1px;
        padding: 0 0.25rem;
        text-align: center;
    }

    .remove-btn {
        background: none;
        border: none;
        cursor: pointer;
        color: #aaa;
        font-size: 1.1rem;
        line-height: 1;
        padding: 0.1rem 0.3rem;
        border-radius: 3px;
        transition:
            color 0.15s,
            background 0.15s;
    }

    .remove-btn:hover:not(:disabled) {
        color: #c0392b;
        background: #fdecea;
    }

    .remove-btn:disabled {
        opacity: 0.4;
        cursor: default;
    }
</style>
