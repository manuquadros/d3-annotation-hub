/**
 * A reference with no year carries 0: `year` is a non-null column, so the PDF
 * ingest stores that placeholder where the other unknown fields get "".
 */
export function formatYear(year: number | null | undefined): string {
    return year ? String(year) : "";
}

/** Authors and year on one line, dropping the separator when either is absent. */
export function formatReferenceMeta(
    authors: string,
    year: number | null | undefined,
): string {
    return [authors, formatYear(year)].filter(Boolean).join(" · ");
}
