import type { components } from "$lib/api.generated";
import type { ImportStep } from "$lib/utils/importProgress";

export type PdfJob = components["schemas"]["PdfJobOut"];
export type PdfUploadResult = components["schemas"]["UploadPdfsResponse"];

/**
 * Whether the worker still owes this batch anything.
 *
 * The job rows are the batch — a page reading them is a viewer, so this is
 * also the poll's stop condition: nothing pending or leased means nothing
 * will change until the next upload.
 */
export function isBatchRunning(jobs: PdfJob[]): boolean {
    return jobs.some(
        (job) => job.status === "pending" || job.status === "leased",
    );
}

const STEP_STATUS: Record<PdfJob["status"], ImportStep["status"]> = {
    pending: "pending",
    leased: "active",
    done: "done",
    failed: "error",
};

/**
 * One progress step per queued PDF, for its own per-row bar.
 *
 * A leased job reports real pages-OCR'd/pages-total counts once the worker
 * has rendered the PDF (`pages_total` set); before that — or for a status
 * other than "leased" — there is nothing to show a fraction of, so the row
 * falls back to its icon alone.
 *
 * The label is the name this project uploaded the file under, so a failed row
 * points at the file to re-upload. Jobs queued before names were recorded
 * still fall back to the id.
 */
export function toImportSteps(jobs: PdfJob[]): ImportStep[] {
    return jobs.map((job) => ({
        step: String(job.job_id),
        label: job.filename ?? `PDF #${job.job_id}`,
        status: STEP_STATUS[job.status],
        counts: { loaded: job.pages_done, total: job.pages_total ?? 0 },
        isBinary: !(job.status === "leased" && job.pages_total),
    }));
}

/**
 * Link to the annotation view of a reference the worker produced.
 *
 * Addressed by the `ref:`-tagged primary key (`REFERENCE_KEY_PREFIX` in
 * `ahbackend.db.queries`) because a PDF-sourced article often has neither a
 * PubMed id nor a DOI to be named by.
 */
export function annotateHref(projectId: number, referenceId: number): string {
    return `/?ref=${encodeURIComponent(`ref:${referenceId}`)}&project=${projectId}`;
}

/** One-line summary of what an upload did, for the manager's feedback line. */
export function describeUpload(result: PdfUploadResult): string {
    const parts = [`${result.queued} queued for parsing`];
    if (result.already_queued > 0)
        parts.push(`${result.already_queued} already in the queue`);
    if (result.already_parsed > 0)
        parts.push(`${result.already_parsed} already parsed and linked`);
    // Each refusal keeps its own sentence: the reasons differ per file, and
    // the backend writes them for the manager to read unchanged.
    const refused = result.rejected.map(
        ({ filename, reason }) => `${filename}: ${reason}`,
    );
    return [`${parts.join("; ")}.`, ...refused].join(" ");
}
