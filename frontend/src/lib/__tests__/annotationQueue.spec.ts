import { describe, test, expect, vi } from "vitest";
import { render, fireEvent, waitFor } from "@testing-library/svelte";
import AnnotationQueue from "../components/AnnotationQueue.svelte";
import type { QueueItem } from "$lib/api";

vi.mock("$app/stores", async () => {
    const { readable } = await import("svelte/store");
    return {
        page: readable({ url: new URL("http://localhost/?project=3") }),
    };
});

vi.mock("$app/navigation", () => ({
    goto: vi.fn(() => Promise.resolve()),
    invalidateAll: vi.fn(() => Promise.resolve()),
}));

function item(ref: string, citation: string): QueueItem {
    return { ref, citation, completed: false };
}

describe("sidebar annotation queue", () => {
    test("an article added to the layout data joins the queue in place", async () => {
        const { container, rerender } = render(AnnotationQueue, {
            props: {
                projectId: 3,
                items: [item("ref:1", "Smith et al. 2004")],
            },
        });

        // A PDF the worker finished mid-session reaches the sidebar through a
        // rerun of the layout load, with no remount to refetch on.
        await rerender({
            projectId: 3,
            items: [
                item("ref:1", "Smith et al. 2004"),
                item("ref:2", "Okafor et al. 2019"),
            ],
        });

        await waitFor(() =>
            expect(container.textContent).toContain("Okafor et al. 2019"),
        );
    });

    test("marking an item complete moves it without waiting on the server", async () => {
        const fetchMock = vi.fn(() =>
            Promise.resolve(new Response(null, { status: 204 })),
        );
        vi.stubGlobal("fetch", fetchMock);

        const { container, getByTitle } = render(AnnotationQueue, {
            props: {
                projectId: 3,
                items: [item("ref:1", "Smith et al. 2004")],
            },
        });

        await fireEvent.click(getByTitle("Mark as complete"));

        await waitFor(() =>
            expect(container.textContent).toContain("Completed"),
        );
        expect(fetchMock).toHaveBeenCalled();
        vi.unstubAllGlobals();
    });

    test("a queue the layout could not read is reported, not shown empty", () => {
        const { container } = render(AnnotationQueue, {
            props: { projectId: 3, items: null },
        });

        expect(container.textContent).toContain("Failed to load queue");
        expect(container.textContent).not.toContain("Queue is empty");
    });
});
