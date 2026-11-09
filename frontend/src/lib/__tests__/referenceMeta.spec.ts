import { describe, test, expect } from "vitest";
import type { ComponentProps } from "svelte";
import { render } from "@testing-library/svelte";
import { formatYear, formatReferenceMeta } from "$lib/utils/referenceMeta";
import DocumentsPage from "../../routes/projects/[id]/documents/+page.svelte";

function reference(year: number) {
    return {
        reference_id: 1,
        pubmed_id: null,
        doi: null,
        title: "A PDF with no year",
        authors: "Doe, J.",
        year,
    };
}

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

/** The table reads only these two fields of the page's load data. */
function pageProps(year: number): ComponentProps<typeof DocumentsPage> {
    return {
        data: { projectId: 1, references: [reference(year)] },
    } as unknown as ComponentProps<typeof DocumentsPage>;
}

describe("project documents table", () => {
    test("shows the year of a reference that has one", () => {
        const { container } = render(DocumentsPage, pageProps(2020));
        expect(container.querySelector("td.year")?.textContent).toBe("2020");
    });

    test("leaves the year cell empty for a PDF with no year", () => {
        const { container } = render(DocumentsPage, pageProps(0));
        expect(container.querySelector("td.year")?.textContent).toBe("");
    });
});
