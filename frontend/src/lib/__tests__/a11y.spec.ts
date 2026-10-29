import { describe, test, expect, vi } from "vitest";
import { render } from "@testing-library/svelte";
import { axe } from "vitest-axe";
import CurieEditor from "$lib/components/CurieEditor.svelte";

describe("accessibility", () => {
    test("CurieEditor has no axe violations", async () => {
        const { container } = render(CurieEditor, {
            props: { curie: "PROP:1", save: vi.fn() },
        });
        expect(await axe(container)).toHaveNoViolations();
    });
});
