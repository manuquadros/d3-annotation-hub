import { describe, test, expect, vi, beforeEach, afterEach } from "vitest";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { render, fireEvent, waitFor } from "@testing-library/svelte";
import { invalidateAll } from "$app/navigation";
import {
    annotateHref,
    describeUpload,
    isBatchRunning,
    toImportSteps,
    type PdfJob,
} from "$lib/utils/pdfJobs";
import { load as pdfPageLoad } from "../../routes/projects/[id]/pdfs/+page.server";
import PdfImportPage from "../../routes/projects/[id]/pdfs/+page.svelte";

vi.mock("$app/navigation", () => ({
    goto: vi.fn(() => Promise.resolve()),
    invalidateAll: vi.fn(() => Promise.resolve()),
}));

const invalidateAllMock = vi.mocked(invalidateAll);

function job(
    job_id: number,
    status: PdfJob["status"],
    extra: Partial<PdfJob> = {},
): PdfJob {
    return {
        job_id,
        status,
        error: null,
        reference_id: null,
        filename: null,
        pages_done: 0,
        pages_total: null,
        ...extra,
    };
}

const BASE_ACCESS = {
    isAdmin: false,
    isProjectManager: false,
    currentProjectId: null as number | null,
};

type LoadEvent = Parameters<typeof pdfPageLoad>[0];

/** The route's `load` only needs `params` and `parent`. */
function loadEvent(id: string, access: Partial<typeof BASE_ACCESS>): LoadEvent {
    return {
        params: { id },
        parent: () => Promise.resolve({ ...BASE_ACCESS, ...access }),
    } as unknown as LoadEvent;
}

describe("PDF import page — manager gate", () => {
    test("a manager of this project is let through", async () => {
        await expect(
            pdfPageLoad(
                loadEvent("7", {
                    isProjectManager: true,
                    currentProjectId: 7,
                }),
            ),
        ).resolves.toEqual({ projectId: 7 });
    });

    test("a plain annotator is refused with 403", async () => {
        await expect(pdfPageLoad(loadEvent("7", {}))).rejects.toMatchObject({
            status: 403,
        });
    });

    test("a manager of another project is refused with 403", async () => {
        await expect(
            pdfPageLoad(
                loadEvent("7", {
                    isProjectManager: true,
                    currentProjectId: 9,
                }),
            ),
        ).rejects.toMatchObject({ status: 403 });
    });
});

describe("isBatchRunning", () => {
    test("is running while a job is pending", () => {
        expect(isBatchRunning([job(1, "done"), job(2, "pending")])).toBe(true);
    });

    test("is running while a job is leased", () => {
        expect(isBatchRunning([job(1, "failed"), job(2, "leased")])).toBe(true);
    });

    test("has stopped once every job is done or failed", () => {
        expect(isBatchRunning([job(1, "done"), job(2, "failed")])).toBe(false);
    });

    test("an empty job list is not running", () => {
        expect(isBatchRunning([])).toBe(false);
    });
});

describe("toImportSteps", () => {
    test("maps each job status onto a progress status", () => {
        const steps = toImportSteps([
            job(1, "pending"),
            job(2, "leased"),
            job(3, "done"),
            job(4, "failed"),
        ]);
        expect(steps.map((s) => s.status)).toEqual([
            "pending",
            "active",
            "done",
            "error",
        ]);
    });

    test("a leased job with a known page count reports it, not binary", () => {
        const [leased] = toImportSteps([
            job(2, "leased", { pages_done: 3, pages_total: 8 }),
        ]);
        expect(leased.counts).toEqual({ loaded: 3, total: 8 });
        expect(leased.isBinary).toBe(false);
    });

    test("a leased job with no page count yet falls back to the icon alone", () => {
        const [leased] = toImportSteps([job(2, "leased")]);
        expect(leased.counts).toEqual({ loaded: 0, total: 0 });
        expect(leased.isBinary).toBe(true);
    });

    test("a non-leased job is always binary, whatever its counts say", () => {
        const [done] = toImportSteps([
            job(3, "done", { pages_done: 8, pages_total: 8 }),
        ]);
        expect(done.isBinary).toBe(true);
    });

    test("labels each step with the filename the manager uploaded", () => {
        const steps = toImportSteps([
            job(1, "failed", { filename: "smith-2019.pdf" }),
            job(2, "pending"),
        ]);
        expect(steps.map((s) => s.label)).toEqual(["smith-2019.pdf", "PDF #2"]);
    });
});

describe("annotateHref", () => {
    test("addresses the reference by its ref:-tagged primary key", () => {
        expect(annotateHref(3, 42)).toBe("/?ref=ref%3A42&project=3");
    });
});

describe("describeUpload", () => {
    test("gives each rejected file its own reason", () => {
        const line = describeUpload({
            queued: 1,
            already_queued: 0,
            already_parsed: 0,
            rejected: [
                { filename: "notes.txt", reason: "Not a PDF." },
                { filename: "big.pdf", reason: "Larger than the limit." },
            ],
        });
        expect(line).toContain("notes.txt: Not a PDF.");
        expect(line).toContain("big.pdf: Larger than the limit.");
    });
});

function json(body: unknown, status = 200): Response {
    return new Response(JSON.stringify(body), {
        status,
        headers: { "Content-Type": "application/json" },
    });
}

let fetchMock: ReturnType<typeof vi.fn>;

beforeEach(() => {
    vi.useFakeTimers();
    fetchMock = vi.fn(() => Promise.resolve(json([])));
    vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    vi.clearAllMocks();
});

/** Let the pending poll promises settle without advancing the 2s timer. */
async function settle(): Promise<void> {
    await vi.advanceTimersByTimeAsync(0);
}

const PROPS = { data: { projectId: 3 } };

describe("PDF import page — polling", () => {
    test("polls again while a job is still pending", async () => {
        fetchMock.mockResolvedValue(json([job(1, "pending")]));
        render(PdfImportPage, { props: PROPS });

        await settle();
        expect(fetchMock).toHaveBeenCalledTimes(1);

        await vi.advanceTimersByTimeAsync(2000);
        expect(fetchMock).toHaveBeenCalledTimes(2);
    });

    test("stops polling once no job is pending or leased", async () => {
        fetchMock.mockResolvedValue(json([job(1, "done"), job(2, "failed")]));
        render(PdfImportPage, { props: PROPS });

        await settle();
        expect(fetchMock).toHaveBeenCalledTimes(1);

        await vi.advanceTimersByTimeAsync(10_000);
        expect(fetchMock).toHaveBeenCalledTimes(1);
    });

    test("unmounting stops the poll without cancelling the batch", async () => {
        fetchMock.mockResolvedValue(json([job(1, "pending")]));
        const { unmount } = render(PdfImportPage, { props: PROPS });

        await settle();
        const reads = fetchMock.mock.calls.length;

        unmount();
        await vi.advanceTimersByTimeAsync(10_000);

        // No further reads, and nothing was ever sent to cancel the jobs.
        expect(fetchMock).toHaveBeenCalledTimes(reads);
        for (const [, init] of fetchMock.mock.calls) {
            expect(init?.method ?? "GET").toBe("GET");
        }
    });
});

describe("PDF import page — sidebar queue", () => {
    test("a parse that finishes while the page is open refreshes the queue", async () => {
        fetchMock
            .mockResolvedValueOnce(json([job(1, "leased")]))
            .mockResolvedValue(json([job(1, "done", { reference_id: 42 })]));
        render(PdfImportPage, { props: PROPS });

        await settle();
        expect(invalidateAllMock).not.toHaveBeenCalled();

        await vi.advanceTimersByTimeAsync(2000);
        expect(invalidateAllMock).toHaveBeenCalled();
    });

    test("articles already parsed before the page opened refresh nothing", async () => {
        fetchMock.mockResolvedValue(
            json([job(1, "done", { reference_id: 42 }), job(2, "pending")]),
        );
        render(PdfImportPage, { props: PROPS });

        await settle();
        await vi.advanceTimersByTimeAsync(10_000);

        expect(invalidateAllMock).not.toHaveBeenCalled();
    });
});

describe("PDF import page — per-PDF outcome", () => {
    test("shows each job's outcome and links the finished article", async () => {
        fetchMock.mockResolvedValue(
            json([
                job(1, "done", { reference_id: 42 }),
                job(2, "failed", { error: "Encrypted PDF" }),
                job(3, "pending"),
            ]),
        );
        const { container, findByText } = render(PdfImportPage, {
            props: PROPS,
        });

        await settle();

        const link = await findByText("Open in the annotation queue");
        expect(link.getAttribute("href")).toBe("/?ref=ref%3A42&project=3");
        expect(container.textContent).toContain("Failed: Encrypted PDF");
        expect(container.textContent).toContain("Queued");
    });
});

describe("PDF import page — upload", () => {
    /** A promise lets a test hold the upload in flight and resolve it later. */
    async function submitOneFile(uploadResponse: Response | Promise<Response>) {
        fetchMock
            .mockResolvedValueOnce(json([])) // first poll
            .mockResolvedValueOnce(uploadResponse);

        const utils = render(PdfImportPage, { props: PROPS });
        await settle();

        const fileInput = utils.container.querySelector(
            'input[type="file"]',
        ) as HTMLInputElement;
        Object.defineProperty(fileInput, "files", {
            value: [new File(["%PDF-"], "paper.pdf")],
            configurable: true,
        });
        await fireEvent.change(fileInput);
        await fireEvent.submit(utils.container.querySelector("form")!);
        return utils;
    }

    test("a 413 is explained as an upload size limit, not a raw gateway page", async () => {
        const { container } = await submitOneFile(
            new Response("<html>413 Request Entity Too Large</html>", {
                status: 413,
            }),
        );

        await waitFor(() => {
            expect(container.querySelector("p.error")?.textContent).toContain(
                "too large",
            );
        });
        expect(container.querySelector("p.error")?.textContent).not.toContain(
            "<html>",
        );
    });

    test("a 413 the backend explains shows its reason, not the canned advice", async () => {
        const { container } = await submitOneFile(
            json(
                {
                    detail:
                        "This upload is larger than the 512 MB one batch may " +
                        "carry. Nothing was queued — send the files in " +
                        "smaller batches.",
                },
                413,
            ),
        );

        await waitFor(() => {
            expect(container.querySelector("p.error")?.textContent).toContain(
                "smaller batches",
            );
        });
        expect(container.querySelector("p.error")?.textContent).not.toContain(
            "ask an administrator",
        );
    });

    test("a queued batch is reported and re-arms the poll", async () => {
        const { container } = await submitOneFile(
            json({
                queued: 2,
                already_queued: 0,
                already_parsed: 0,
                rejected: [],
            }),
        );

        await waitFor(() => {
            expect(container.querySelector("p.success")?.textContent).toContain(
                "2 queued for parsing",
            );
        });

        // Poll, upload, then the poll restarted for the new jobs.
        await settle();
        expect(fetchMock.mock.calls.length).toBeGreaterThanOrEqual(3);
        expect(fetchMock.mock.calls[2][0]).toBe("/api/projects/3/pdf-jobs");
    });

    test("an upload that lands after the manager leaves re-arms nothing", async () => {
        // Any poll armed from here on would see a running batch and keep going.
        fetchMock.mockResolvedValue(json([job(1, "pending")]));

        let land!: (res: Response) => void;
        const { unmount } = await submitOneFile(
            new Promise<Response>((resolve) => {
                land = resolve;
            }),
        );
        const reads = fetchMock.mock.calls.length;

        unmount();
        land(
            json({
                queued: 1,
                already_queued: 0,
                already_parsed: 0,
                rejected: [],
            }),
        );
        await vi.advanceTimersByTimeAsync(10_000);

        expect(fetchMock).toHaveBeenCalledTimes(reads);
    });
});

describe("PDF import — user guide", () => {
    const routes = resolve(
        dirname(fileURLToPath(import.meta.url)),
        "../../routes",
    );
    // Collapsed: the page is hard-wrapped, so a sentence spans lines.
    const guide = readFileSync(
        resolve(routes, "docs/management/+page.svx"),
        "utf-8",
    ).replace(/\s+/g, " ");

    test("the management guide documents the import workflow", () => {
        expect(guide).toContain("## Importing PDFs ");
        // The four things the section owes a manager, each pinned by the word
        // a reader would search for rather than by a sentence.
        expect(guide).toMatch(/annotation queue as its own document finishes/);
        expect(guide).toMatch(/does not interrupt/);
        expect(guide).toMatch(/named with the file you uploaded/);
        expect(guide).toMatch(/Uploading the same file again/);
        expect(guide).toMatch(/too large/);
    });

    test("the guide separates the two refusals an oversized upload gets", () => {
        // One is the manager's to fix by splitting; the other is a deployment
        // setting only an administrator can raise. Advising the second for
        // both is what this pins against.
        expect(guide).toMatch(/refused whole: nothing in the batch is queued/);
        expect(guide).toMatch(/split the files into smaller batches/);
        expect(guide).toMatch(/ask an administrator to raise it/);
    });

    test("the page the guide sends a manager to is in the sidebar", () => {
        const layout = readFileSync(resolve(routes, "+layout.svelte"), "utf-8");
        expect(guide).toContain("**Import PDFs**");
        expect(layout).toContain("Import PDFs");
        expect(layout).toContain("/pdfs");
    });
});
