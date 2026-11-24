<script lang="ts">
    import type { Snippet } from "svelte";
    import {
        computeOverallPct,
        type ImportStep,
    } from "$lib/utils/importProgress";

    interface Props {
        steps: ImportStep[];
        /** Extra markup per step, rendered after its label. */
        detail?: Snippet<[ImportStep]>;
        /**
         * Replace the one shared bar at the top with a bar inline on each
         * active, non-binary step instead — for a queue of independent items
         * (each PDF in an import batch) rather than one pipeline's stages
         * (an ontology import's parse/store steps), where a single blended
         * percentage means nothing. A step's own bar exists only while it is
         * `active` and disappears the moment it settles.
         */
        perStepBar?: boolean;
    }

    let { steps, detail, perStepBar = false }: Props = $props();

    let overallPct = $derived(computeOverallPct(steps));

    function pct(s: ImportStep): number {
        return s.counts.total > 0
            ? Math.round((s.counts.loaded / s.counts.total) * 100)
            : 0;
    }
</script>

{#if steps.length > 0}
    {#if !perStepBar}
        <div class="import-progress">
            <progress value={overallPct} max={100}></progress>
            <span class="pct">{overallPct}%</span>
        </div>
    {/if}
    <div class="import-steps">
        {#each steps as s (s.step)}
            <div class="import-step {s.status}">
                <span class="step-icon">
                    {#if s.status === "done"}✓
                    {:else if s.status === "error"}✗
                    {:else if s.status === "active"}…
                    {:else}·{/if}
                </span>
                <span class="step-label">{s.label}</span>
                {#if detail}{@render detail(s)}{/if}
                {#if s.status === "active" && !s.isBinary}
                    {#if perStepBar && s.counts.total > 0}
                        <span class="step-progress">
                            <progress value={pct(s)} max={100}></progress>
                            <span class="pct">{pct(s)}%</span>
                        </span>
                    {:else if s.counts.total > 0}
                        <span class="step-count">
                            {s.counts.loaded.toLocaleString()}/{s.counts.total.toLocaleString()}
                        </span>
                    {:else if s.counts.loaded > 0}
                        <span class="step-count">
                            {s.counts.loaded.toLocaleString()}
                        </span>
                    {/if}
                {/if}
            </div>
        {/each}
    </div>
{/if}

<style>
    .import-progress {
        display: flex;
        align-items: center;
        gap: 0.5rem;
        margin-top: 0.25rem;
    }

    .import-progress progress {
        flex: 1;
        height: 6px;
    }

    .import-progress .pct {
        font-size: 0.8rem;
        color: #888;
        min-width: 2.5rem;
        text-align: right;
    }

    .import-steps {
        display: flex;
        flex-direction: column;
        gap: 0.25rem;
        font-size: 0.825rem;
    }

    .import-step {
        display: flex;
        align-items: center;
        gap: 0.5rem;
        color: #bbb;
    }

    .import-step.active {
        color: #333;
        font-weight: 600;
    }

    .import-step.done {
        color: #080;
    }

    .import-step.error {
        color: #c00;
    }

    .step-icon {
        width: 1rem;
        text-align: center;
    }

    .step-count {
        margin-left: auto;
        font-variant-numeric: tabular-nums;
        color: #888;
        font-weight: 400;
    }

    .step-progress {
        display: flex;
        align-items: center;
        gap: 0.4rem;
        margin-left: auto;
        min-width: 6rem;
    }

    .step-progress progress {
        flex: 1;
        height: 6px;
    }

    .step-progress .pct {
        font-size: 0.8rem;
        color: #888;
        font-weight: 400;
        min-width: 2.5rem;
        text-align: right;
    }
</style>
