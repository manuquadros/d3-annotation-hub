import { describe, test, expect } from "vitest";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { render } from "@testing-library/svelte";
import { flushSync } from "svelte";
import ArticleSection from "$lib/components/ArticleSection.svelte";
import { AnnotationState } from "$lib/annotation.svelte.ts";
import type { EditorState } from "$lib/types.ts";
import { findHardcodedColors, declaredRootTokens } from "../utils/cssAudit";

/*
 * The article body is injected as sanitized HTML, so it carries no Svelte
 * scoping hash and its rules have to live in the global stylesheet. The only
 * thing keeping them off the rest of the application is the `.chunk-body`
 * prefix on every selector — which is what these tests pin.
 *
 * jsdom performs no layout and vitest does not evaluate the stylesheet, so
 * nothing here asserts that a table *looks* different from prose. What is
 * proven is narrower and checkable: the rules are contained, they name the
 * elements both article sources actually produce, those elements survive the
 * real sanitizer, and the colours resolve to tokens Digidive declares.
 */

const srcDir = resolve(dirname(fileURLToPath(import.meta.url)), "../..");

function readSource(relPath: string): string {
    return readFileSync(resolve(srcDir, relPath), "utf-8");
}

interface Rule {
    selectors: string[];
    body: string;
}

/**
 * Every rule in `css`, as a selector list and its declarations. The stylesheet
 * has no at-rules, so innermost braces are the whole grammar.
 */
function rules(css: string): Rule[] {
    const stripped = css.replace(/\/\*[\s\S]*?\*\//g, " ");
    return [...stripped.matchAll(/([^{}]+)\{([^{}]*)\}/g)].map((match) => ({
        selectors: match[1].split(",").map((s) => s.trim()),
        body: match[2],
    }));
}

/**
 * The article-content block, located by what it is rather than by where it
 * sits: every rule whose selector list mentions the article container's class.
 * Reordering the sheet or renaming a comment cannot move this.
 */
function articleRules(): Rule[] {
    return rules(readSource("styles.css")).filter((rule) =>
        rule.selectors.some((selector) => selector.includes(".chunk-body")),
    );
}

function articleBlockCss(): string {
    return articleRules()
        .map((rule) => `${rule.selectors.join(",")}{${rule.body}}`)
        .join("\n");
}

describe("the article-content rules are contained to the article body", () => {
    test("the block exists and covers more than one rule", () => {
        expect(articleRules().length).toBeGreaterThan(5);
    });

    test("every selector in the block is prefixed with the container class", () => {
        const escaping = articleRules()
            .flatMap((rule) => rule.selectors)
            .filter((selector) => !selector.startsWith(".chunk-body"));

        expect(escaping).toEqual([]);
    });

    test("the container the block is prefixed with is the one rendered", () => {
        const { container } = renderArticle("<p>Plain prose.</p>");
        flushSync();

        const body = container.querySelector("#article-body");
        expect(body?.classList.contains("chunk-body")).toBe(true);
    });

    test("the rules live in the global sheet, not a scoped <style> block", () => {
        // A Svelte-scoped rule gains a hash class the injected markup lacks,
        // so such a block would never apply to the article at all.
        const source = readSource("lib/components/ArticleSection.svelte");

        expect(source).not.toContain("<style>");
    });
});

describe("the block styles the elements both article sources produce", () => {
    const required = [
        ["tables", /^\.chunk-body table$/],
        ["header and data cells", /^\.chunk-body t[hd]$/],
        ["table captions", /^\.chunk-body caption$/],
        ["figures", /^\.chunk-body figure$/],
        ["figure captions", /^\.chunk-body figcaption$/],
        ["manuscribe footnotes", /^\.chunk-body p\.footnote$/],
        ["JATS footnotes", /^\.chunk-body figure > p$/],
    ] as const;

    const selectors = articleRules().flatMap((rule) => rule.selectors);

    test.each(required)("declares a rule for %s", (_name, pattern) => {
        expect(selectors.filter((s) => pattern.test(s)).length).toBeGreaterThan(
            0,
        );
    });
});

describe("the block draws its colours from Digidive", () => {
    function digidiveTokens(): Set<string> {
        return declaredRootTokens(
            readSource("../static/digidive/css/digidive.css"),
        );
    }

    test("declares no hardcoded colour", () => {
        expect(findHardcodedColors(articleBlockCss())).toEqual([]);
    });

    test("names only tokens Digidive declares", () => {
        const tokens = digidiveTokens();
        const used = [
            ...articleBlockCss().matchAll(/var\(\s*(--[a-zA-Z0-9-]+)/g),
        ].map((match) => match[1]);

        expect(used.length).toBeGreaterThan(0);
        expect(used.filter((token) => !tokens.has(token))).toEqual([]);
    });

    test("uses no var() fallback, which would re-hide a literal", () => {
        // `var(--text-muted, #666)` renders #666 forever: Digidive has no
        // such token, so the fallback is the only value that ever applies.
        expect(articleBlockCss()).not.toMatch(/var\(\s*--[a-zA-Z0-9-]+\s*,/);
    });
});

/*
 * Post-XSL, pre-sanitize markup taken from the shapes `xmlparser`'s jats.xsl
 * actually emits: table-wrap becomes a <figure>, label a <span class="label">,
 * caption a <figcaption> wrapping a <p>, and table-wrap-foot/fn survive the
 * transform as unknown elements.
 */
const JATS_HTML = `
<figure id="tbl1">
  <span class="label">Table I.</span>
  <figcaption><p>Antibiotic sensitivity of the knockout</p></figcaption>
  <table frame="hsides">
    <thead><tr><th>Concentration</th><th>WT</th></tr></thead>
    <tbody><tr><td>Control</td><td>+++</td></tr></tbody>
  </table>
  <table-wrap-foot><fn><p>Growth recorded after 14 d.</p></fn></table-wrap-foot>
</figure>
<figure id="fig1">
  <span class="label">Figure 1.</span>
  <img src="https://example.invalid/fig1.jpg" alt="Figure 1." />
  <figcaption><p>Growth of the deletion strain.</p></figcaption>
</figure>
`;

/* manuscribe's assembly emits a bare table with a real caption child. */
const MANUSCRIBE_HTML = `
<table>
  <caption>TABLE 1 Kinetic parameters</caption>
  <thead><tr><th>Substrate</th><th>Km</th></tr></thead>
  <tbody><tr><td>Acetyl-CoA</td><td>0.4</td></tr></tbody>
</table>
<p class="footnote">Values are means of three replicates.</p>
<figure>
  <figcaption>FIG 1 Reaction scheme.</figcaption>
</figure>
`;

function renderArticle(html: string) {
    const state = new AnnotationState({
        user: {
            user_id: "550e8400-e29b-41d4-a716-446655440000",
            email: "test@example.com",
        },
        project_id: 1,
        reference: {
            reference_id: 1,
            pubmed_id: 12345678,
            pmc_id: 1234567,
            pmc_open: true,
            doi: "10.0000/test",
            authors: "Author A",
            title: "Test Article",
            journal: "Journal",
            volume: "1",
            number: null,
            pages: "1-10",
            year: 2020,
            abstract: null,
            body: html,
        },
        entities: [],
        pointers: [],
        relations: [],
        completed: false,
    });

    return render(ArticleSection, {
        props: { html, field: "body" as const },
        context: new Map<string, unknown>([
            ["annotationState", state],
            ["editorState", { value: null as unknown as EditorState }],
        ]),
    });
}

describe("the targeted elements survive the real sanitizer", () => {
    test("a JATS table-wrap keeps figure, label, figcaption and cells", () => {
        const { container } = renderArticle(JATS_HTML);
        flushSync();

        const figure = container.querySelector("#article-body figure#tbl1");
        expect(figure).not.toBeNull();
        expect(figure?.querySelector("span.label")?.textContent).toBe(
            "Table I.",
        );
        expect(figure?.querySelector("figcaption p")).not.toBeNull();
        expect(figure?.querySelector("table th")?.textContent).toBe(
            "Concentration",
        );
        expect(figure?.querySelector("table td")?.textContent).toBe("Control");
    });

    test("a JATS footnote lands as a bare <p> child of the figure", () => {
        // table-wrap-foot and fn are unknown elements: DOMPurify drops the
        // wrappers and keeps their content, which is why the footnote rule
        // targets `figure > p` rather than the JATS element names.
        const { container } = renderArticle(JATS_HTML);
        flushSync();

        const figure = container.querySelector("figure#tbl1")!;
        expect(figure.querySelector("table-wrap-foot")).toBeNull();
        expect(figure.querySelector("fn")).toBeNull();

        const direct = [...figure.children].filter(
            (child) => child.tagName === "P",
        );
        expect(direct.map((p) => p.textContent?.trim())).toEqual([
            "Growth recorded after 14 d.",
        ]);
    });

    test("a JATS fig keeps its image and caption", () => {
        const { container } = renderArticle(JATS_HTML);
        flushSync();

        const figure = container.querySelector("figure#fig1")!;
        expect(figure.querySelector("img")).not.toBeNull();
        expect(figure.querySelector("figcaption")?.textContent?.trim()).toBe(
            "Growth of the deletion strain.",
        );
    });

    test("a manuscribe table keeps its caption child and cells", () => {
        const { container } = renderArticle(MANUSCRIBE_HTML);
        flushSync();

        const table = container.querySelector("#article-body table")!;
        expect(table.querySelector("caption")?.textContent).toBe(
            "TABLE 1 Kinetic parameters",
        );
        expect(table.querySelector("th")?.textContent).toBe("Substrate");
        expect(table.querySelector("td")?.textContent).toBe("Acetyl-CoA");
    });

    test("a manuscribe footnote keeps the class its rule hangs on", () => {
        const { container } = renderArticle(MANUSCRIBE_HTML);
        flushSync();

        expect(container.querySelector("p.footnote")?.textContent).toBe(
            "Values are means of three replicates.",
        );
        expect(
            container.querySelector("figure > figcaption")?.textContent,
        ).toBe("FIG 1 Reaction scheme.");
    });
});

describe("no rule targets an element the sanitizer never emits", () => {
    test("`table-wrap` reaches neither the DOM nor the stylesheet", () => {
        const { container } = renderArticle(JATS_HTML);
        flushSync();

        expect(container.querySelector("table-wrap")).toBeNull();
        expect(
            rules(readSource("styles.css")).flatMap((rule) => rule.selectors),
        ).not.toContain("table-wrap");
    });
});
