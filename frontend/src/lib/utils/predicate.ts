/** Human-readable label for a predicate CURIE or IRI local name. */
export function displayPredicate(predicate: string): string {
    const local = predicate.includes(":")
        ? predicate.slice(predicate.lastIndexOf(":") + 1)
        : predicate;
    return local
        .replace(/([A-Z])/g, " $1")
        .replace(/[-_]/g, " ")
        .toLowerCase()
        .trim();
}
