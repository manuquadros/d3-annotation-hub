import { afterEach, describe, expect, it, vi } from "vitest";
import type { RequestEvent } from "@sveltejs/kit";
import { API_BASE_URL } from "$lib/config";

import { DELETE as proposedDelete } from "../../routes/api/admin/proposed/[curie]/+server";
import { POST as queueComplete } from "../../routes/api/projects/[id]/queue/+server";
import { GET as entitySearch } from "../../routes/api/entity/+server";
import { PUT as lastProject } from "../../routes/api/me/last-project/+server";
import { DELETE as memberRole } from "../../routes/api/projects/[id]/members/[userId]/[role]/+server";
import { GET as pdfAsset } from "../../routes/api/pdf-assets/[sha]/[asset]/+server";
import { POST as pdfUpload } from "../../routes/api/projects/[id]/pdfs/+server";
import { GET as pdfJobs } from "../../routes/api/projects/[id]/pdf-jobs/+server";

function ev(
    params: Record<string, string>,
    urlStr: string,
    request?: Request,
): RequestEvent {
    return {
        cookies: { get: () => "tok" },
        params,
        url: new URL(urlStr),
        request: request ?? new Request(urlStr),
    } as unknown as RequestEvent;
}

describe("migrated route wiring", () => {
    let lastCall: [string, RequestInit];
    afterEach(() => vi.unstubAllGlobals());

    function stub() {
        vi.stubGlobal(
            "fetch",
            vi.fn((url: string, init: RequestInit) => {
                lastCall = [url, init];
                return Promise.resolve(new Response("ok"));
            }),
        );
    }

    it("proposed-entity DELETE cannot cross into the ontologies endpoint (TICKET-21 repro)", async () => {
        stub();
        await proposedDelete(
            ev(
                { curie: "../ontologies/5" },
                "http://localhost/api/admin/proposed/x",
            ),
        );
        expect(lastCall[0]).toBe(
            `${API_BASE_URL}/admin/entities/..%2Fontologies%2F5`,
        );
        expect(lastCall[1].method).toBe("DELETE");
    });

    it("queue complete POST targets the complete sub-path with an encoded ref", async () => {
        stub();
        await queueComplete(
            ev({ id: "7" }, "http://localhost/api/projects/7/queue?ref=PMC 1"),
        );
        expect(lastCall[0]).toBe(
            `${API_BASE_URL}/projects/7/queue/complete?ref=PMC+1`,
        );
        expect(lastCall[1].method).toBe("POST");
    });

    it("entity search forwards q to /entity/search", async () => {
        stub();
        await entitySearch(
            ev({}, "http://localhost/api/entity?q=coli&limit=5"),
        );
        expect(lastCall[0]).toBe(
            `${API_BASE_URL}/entity/search?q=coli&limit=5`,
        );
    });

    it("last-project PUT encodes project_id in the query", async () => {
        stub();
        await lastProject(
            ev({}, "http://localhost/api/me/last-project?project_id=a/b"),
        );
        expect(lastCall[0]).toBe(
            `${API_BASE_URL}/me/last-project?project_id=a%2Fb`,
        );
        expect(lastCall[1].method).toBe("PUT");
    });

    it("pdf-asset GET cannot be steered out of the asset endpoint", async () => {
        stub();
        await pdfAsset(
            ev(
                { sha: "../../token", asset: "../config.toml" },
                "http://localhost/api/pdf-assets/x/y",
            ),
        );
        expect(lastCall[0]).toBe(
            `${API_BASE_URL}/pdf-assets/..%2F..%2Ftoken/..%2Fconfig.toml`,
        );
    });

    it("pdf-jobs GET encodes the project id", async () => {
        stub();
        await pdfJobs(
            ev({ id: "1/2" }, "http://localhost/api/projects/1/pdf-jobs"),
        );
        expect(lastCall[0]).toBe(`${API_BASE_URL}/projects/1%2F2/pdf-jobs`);
    });

    it("forwards a conditional request only from the route that opted in", async () => {
        stub();
        const conditional = { "If-None-Match": '"abc"' };

        const assetUrl = "http://localhost/api/pdf-assets/x/001.png";
        await pdfAsset(
            ev(
                { sha: "b".repeat(64), asset: "001.png" },
                assetUrl,
                new Request(assetUrl, { headers: conditional }),
            ),
        );
        expect(lastCall[1].headers).toHaveProperty("if-none-match", '"abc"');

        const jobsUrl = "http://localhost/api/projects/1/pdf-jobs";
        await pdfJobs(
            ev(
                { id: "1" },
                jobsUrl,
                new Request(jobsUrl, { headers: conditional }),
            ),
        );
        expect(lastCall[1].headers).not.toHaveProperty("if-none-match");
    });

    it("pdf upload POST streams the multipart body instead of buffering it", async () => {
        stub();
        const contentType = "multipart/form-data; boundary=----abc123";
        const body =
            '------abc123\r\nContent-Disposition: form-data; name="files"; filename="paper.pdf"\r\n\r\n%PDF-bytes\r\n------abc123--\r\n';
        const request = new Request("http://localhost/api/projects/1/pdfs", {
            method: "POST",
            headers: {
                "Content-Type": contentType,
                "Content-Length": String(body.length),
            },
            body,
        });

        await pdfUpload(
            ev({ id: "1" }, "http://localhost/api/projects/1/pdfs", request),
        );

        expect(lastCall[0]).toBe(`${API_BASE_URL}/projects/1/pdfs`);
        expect(lastCall[1].method).toBe("POST");
        const headers = lastCall[1].headers as Record<string, string>;
        expect(headers["Content-Type"]).toBe(contentType);
        expect(headers["Content-Length"]).toBe(String(body.length));

        // The batch must reach the backend chunk by chunk: a buffered body
        // would be an ArrayBuffer here and would cost this process the whole
        // batch in memory before the backend saw a byte.
        expect(lastCall[1].body).toBeInstanceOf(ReadableStream);
        expect(lastCall[1].body).not.toBeInstanceOf(ArrayBuffer);
        expect((lastCall[1] as RequestInit & { duplex?: string }).duplex).toBe(
            "half",
        );

        // …and the bytes still arrive intact.
        const forwarded = await new Response(
            lastCall[1].body as ReadableStream,
        ).text();
        expect(forwarded).toBe(body);
    });

    it("member-role DELETE encodes every path param", async () => {
        stub();
        await memberRole(
            ev(
                { id: "1", userId: "u/2", role: "curator" },
                "http://localhost/api/projects/1/members/u/2/curator",
            ),
        );
        expect(lastCall[0]).toBe(
            `${API_BASE_URL}/projects/1/members/u%2F2/curator`,
        );
        expect(lastCall[1].method).toBe("DELETE");
    });
});
