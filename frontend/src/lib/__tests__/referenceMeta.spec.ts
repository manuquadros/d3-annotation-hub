import { describe, test, expect } from "vitest";
import type { ComponentProps } from "svelte";
import { render } from "@testing-library/svelte";
import { formatYear, formatReferenceMeta } from "$lib/utils/referenceMeta";
import DocumentsPage from "../../routes/projects/[id]/documents/+page.svelte";

describe("formatYear", () => {
    test("renders a real year", () => {
        expect(formatYear(2020)).toBe("2020");
    });

    test("renders the placeholder year as nothing", () => {
        expect(formatYear(0)).toBe("");
    });

    test("renders a missing year as nothing", () => {
        expect(formatYear(null)).toBe("");
    });
});

describe("formatReferenceMeta", () => {
    test("joins authors and year", () => {
        expect(formatReferenceMeta("Doe, J.", 2020)).toBe("Doe, J. · 2020");
    });

    test("drops the year and its separator when the year is 0", () => {
        expect(formatReferenceMeta("Doe, J.", 0)).toBe("Doe, J.");
    });
});

/** The table reads only these fields of the page's load data. */
function pageProps(): ComponentProps<typeof DocumentsPage> {
    return {
        data: {
            projectId: 1,
            progress: {
                required_annotators: 2,
                documents: [
                    {
                        ref: "10.1/x",
                        reference_id: 7,
                        pubmed_id: null,
                        doi: "10.1/x",
                        citation: "Doe 2020",
                        completed_by: ["a@x.org"],
                        in_progress_by: [],
                        status: "in_progress",
                    },
                ],
            },
        },
    } as unknown as ComponentProps<typeof DocumentsPage>;
}

describe("project documents table", () => {
    test("links each document to its read-only view", () => {
        const { container } = render(DocumentsPage, pageProps());
        expect(
            container.querySelector("td.title a")?.getAttribute("href"),
        ).toBe("/projects/1/documents/view?ref=10.1%2Fx");
    });

    test("shows completions against the required count", () => {
        const { container } = render(DocumentsPage, pageProps());
        const row = container.querySelector("tbody tr")!;
        expect(row.textContent).toContain("1/2");
        expect(row.textContent).toContain("In progress");
    });
});
