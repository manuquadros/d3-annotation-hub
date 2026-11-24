<script lang="ts">
    import "$lib/styles/management.css";
    import { invalidateAll } from "$app/navigation";
    import ImportProgress from "$lib/components/ImportProgress.svelte";
    import { errorDetail, jsonDetail } from "$lib/utils/http";
    import {
        annotateHref,
        describeUpload,
        isBatchRunning,
        toImportSteps,
        type PdfJob,
        type PdfUploadResult,
    } from "$lib/utils/pdfJobs";

    let { data }: { data: { projectId: number } } = $props();

    const POLL_MS = 2000;

    let jobs = $state<PdfJob[]>([]);
    let files = $state<File[]>([]);
    let submitting = $state(false);
    let errorMessage = $state<string | null>(null);
    let notice = $state<string | null>(null);
    let fileInput: HTMLInputElement | undefined = $state();

    let steps = $derived(toImportSteps(jobs));
    let jobsByStep = $derived(
        new Map(jobs.map((job) => [String(job.job_id), job])),
    );

    /**
     * Read the project's jobs. Returns whether the batch is still running, so
     * the caller need not re-read the reactive copy and make the poll's own
     * effect depend on it.
     */
    async function refresh(projectId: number): Promise<boolean> {
        try {
            const res = await fetch(`/api/projects/${projectId}/pdf-jobs`);
            if (!res.ok) {
                errorMessage = await errorDetail(res);
                // A blip is not an answer about the batch: keep polling.
                return true;
            }
            jobs = (await res.json()) as PdfJob[];
            errorMessage = null;
            // Each finished parse links its article into this project, which
            // the sidebar queue reads through the layout load. Nothing else
            // reruns that load while the manager waits on this page.
            const done = jobs.filter((job) => job.status === "done").length;
            if (finished !== null && done > finished) void invalidateAll();
            finished = done;
            return isBatchRunning(jobs);
        } catch (err) {
            errorMessage = err instanceof Error ? err.message : String(err);
            return true;
        }
    }

    // Jobs already done when this page started polling: the articles they
    // produced are in the queue the current load already read.
    let finished: number | null = null;

    let timer: ReturnType<typeof setTimeout> | undefined;
    let pollGeneration = 0;
    let mounted = false;

    function startPolling(projectId: number): void {
        // An upload can resolve after the manager has left. Bumping the
        // generation only stops the chain already running, not a fresh one
        // this would otherwise arm for the life of the tab.
        if (!mounted) return;
        clearTimeout(timer);
        const generation = ++pollGeneration;

        async function tick(): Promise<void> {
            const running = await refresh(projectId);
            // A response that arrived after a newer poll started (or after the
            // page went away) must not schedule another round.
            if (generation !== pollGeneration) return;
            if (running) timer = setTimeout(() => void tick(), POLL_MS);
        }

        void tick();
    }

    $effect(() => {
        const projectId = data.projectId;
        mounted = true;
        startPolling(projectId);
        // The batch belongs to the worker's job table, not to this page:
        // leaving stops the polling and nothing else, and coming back reads
        // the same rows again.
        return () => {
            mounted = false;
            ++pollGeneration;
            clearTimeout(timer);
        };
    });

    async function handleSubmit(e: SubmitEvent) {
        e.preventDefault();
        if (files.length === 0) return;

        submitting = true;
        errorMessage = null;
        notice = null;

        const form = new FormData();
        for (const file of files) form.append("files", file);

        try {
            const res = await fetch(`/api/projects/${data.projectId}/pdfs`, {
                method: "POST",
                body: form,
            });
            if (res.status === 413) {
                // Two layers refuse an oversized upload. The backend sends a
                // reason of its own, saying the batch is over the cap and to
                // split it; nginx and SvelteKit's adapter reject the body
                // themselves, with a gateway page or a bare status line that
                // says nothing a manager can act on.
                errorMessage =
                    (await jsonDetail(res)) ??
                    "The server rejected the upload as too large. This deployment still caps request bodies below a typical PDF — ask an administrator to raise the upload size limit.";
            } else if (!res.ok) {
                errorMessage = await errorDetail(res);
            } else {
                notice = describeUpload((await res.json()) as PdfUploadResult);
                files = [];
                if (fileInput) fileInput.value = "";
                startPolling(data.projectId);
            }
        } catch (err) {
            errorMessage = err instanceof Error ? err.message : String(err);
        } finally {
            submitting = false;
        }
    }
</script>

<div class="page">
    <h1>Import PDFs</h1>

    <section class="card">
        <p class="hint">
            Upload PDFs to have them parsed into this project's annotation
            queue. Parsing runs on the server, one document at a time: each
            article joins the queue as it finishes, and closing this page does
            not interrupt it.
        </p>

        <form class="stacked-form" onsubmit={handleSubmit}>
            <div class="field">
                <!-- svelte-ignore a11y_label_has_associated_control -->
                <label>PDF files</label>
                <div class="custom-file">
                    <input
                        id="pdf-files"
                        type="file"
                        accept="application/pdf,.pdf"
                        multiple
                        bind:this={fileInput}
                        disabled={submitting}
                        onchange={(e) => {
                            files = [
                                ...((e.currentTarget as HTMLInputElement)
                                    .files ?? []),
                            ];
                        }}
                        required
                    />
                    <label for="pdf-files">Browse…</label>
                    <span class="file-names">
                        {files.length === 0
                            ? "No files chosen"
                            : files.map((f) => f.name).join(", ")}
                    </span>
                </div>
            </div>

            {#if errorMessage}
                <p class="error">{errorMessage}</p>
            {/if}

            {#if notice}
                <p class="success">{notice}</p>
            {/if}

            <button
                type="submit"
                class="btn primary filled"
                disabled={submitting || files.length === 0}
            >
                {submitting ? "Uploading…" : "Upload PDFs"}
            </button>
        </form>
    </section>

    <section class="card">
        <h2>Parsing queue</h2>
        {#if jobs.length === 0}
            <p class="empty">No PDFs have been queued for this project.</p>
        {:else}
            <ImportProgress {steps} perStepBar>
                {#snippet detail(step)}
                    {@const job = jobsByStep.get(step.step)}
                    {#if job?.status === "done" && job.reference_id !== null}
                        <a
                            class="step-detail"
                            href={annotateHref(
                                data.projectId,
                                job.reference_id,
                            )}>Open in the annotation queue</a
                        >
                    {:else if job?.status === "failed"}
                        <span class="step-detail"
                            >Failed: {job.error ?? "no reason recorded"}</span
                        >
                    {:else if job?.status === "leased"}
                        <span class="step-detail">Parsing…</span>
                    {:else if job?.status === "pending"}
                        <span class="step-detail">Queued</span>
                    {/if}
                {/snippet}
            </ImportProgress>
        {/if}
    </section>
</div>

<style>
    .step-detail {
        margin-left: auto;
        font-weight: 400;
    }
</style>
