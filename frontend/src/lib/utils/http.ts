/**
 * The `detail` a backend error carries (the FastAPI convention), or `null`
 * when the body is not JSON — a gateway page, a bare status line, nothing.
 *
 * For a status a gateway can raise on its own behalf, where only the JSON
 * form is the application talking and the raw body is never worth showing.
 * Consumes the body.
 */
export async function jsonDetail(res: Response): Promise<string | null> {
    const text = await res.text().catch(() => "");
    return detailOf(text);
}

function detailOf(text: string): string | null {
    try {
        const body: unknown = JSON.parse(text);
        if (
            typeof body === "object" &&
            body !== null &&
            "detail" in body &&
            typeof body.detail === "string"
        ) {
            return body.detail;
        }
    } catch {
        // Not JSON.
    }
    return null;
}

/**
 * Extract a human-readable error message from a failed `fetch` Response.
 *
 * Reads the body once as text, then prefers a JSON `detail` field (the
 * FastAPI convention). Falls back to the raw body text when it isn't JSON —
 * so a 502/HTML gateway page or a SvelteKit proxy failure is surfaced rather
 * than swallowed into a generic status message — and finally to the status
 * line when the body is empty.
 */
export async function errorDetail(res: Response): Promise<string> {
    const text = await res.text().catch(() => "");
    if (text) {
        return detailOf(text) ?? text;
    }
    return res.statusText || `Request failed (${res.status})`;
}
