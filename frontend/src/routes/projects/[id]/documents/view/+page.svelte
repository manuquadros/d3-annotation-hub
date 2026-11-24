<script lang="ts">
    import { setContext, untrack } from "svelte";
    import { AnnotationState } from "$lib/annotation.svelte";
    import ArticleSection from "$lib/components/ArticleSection.svelte";
    import EntityBadge from "$lib/components/EntityBadge.svelte";
    import type { components } from "$lib/api.generated";
    import type { EditorState, Pointer } from "$lib/types.ts";
    import { displayPredicate } from "$lib/utils/predicate";
    import { formatReferenceMeta } from "$lib/utils/referenceMeta";
    import type { PageData } from "./$types";

    type Provenance = components["schemas"]["ProvenanceOut"];

    interface Props {
        data: PageData;
    }

    let { data }: Props = $props();

    // Read-only: the state is never saved, so it is seeded once.
    const provenance = untrack(() => data.provenance);
    const annotationState = new AnnotationState(provenance.annotation);
    const reference = annotationState.reference;

    function pointerKey(p: Pointer): string {
        return `${p.entity_id}|${p.field}|${p.offset}|${p.length}`;
    }

    const pointerProvenance = new Map(
        provenance.annotation.pointers.map(
            (p, i) =>
                [pointerKey(p), provenance.pointer_provenance[i]] as const,
        ),
    );

    type Selection =
        | { kind: "pointer"; pointer: Pointer; provenance: Provenance }
        | { kind: "relation"; index: number };

    let selected = $state<Selection | null>(null);

    setContext("annotationState", annotationState);
    // Highlights ask to open the editor; here that opens the provenance panel
    // instead, and every other editor request (e.g. a text selection) is
    // dropped.
    setContext("editorState", {
        get value(): EditorState {
            return { mode: "closed" };
        },
        set value(s: EditorState) {
            if (s.mode !== "edit-pointer") return;
            const pointer = annotationState.pointer(s.pointerId);
            const prov = pointer && pointerProvenance.get(pointerKey(pointer));
            if (pointer && prov)
                selected = { kind: "pointer", pointer, provenance: prov };
        },
    });

    function entityName(curie: string): string {
        return annotationState.entity(curie)?.preferred_name ?? curie;
    }

    function entityKind(curie: string): string {
        return annotationState.entity(curie)?.kind ?? "";
    }
</script>

{#snippet people(label: string, emails: string[], none: string)}
    <dt>{label}</dt>
    <dd>{emails.length > 0 ? emails.join(", ") : none}</dd>
{/snippet}

{#snippet attribution(prov: Provenance)}
    <dl class="provenance">
        {@render people("Annotated by", prov.annotated_by, "No annotator")}
        {@render people("Approved by", prov.approved_by, "Not approved")}
        {#if prov.rejected_by.length > 0}
            {@render people("Rejected by", prov.rejected_by, "")}
        {/if}
    </dl>
{/snippet}

<p>
    <a href="/projects/{data.provenance.annotation.project_id}/documents"
        >← Documents</a
    >
</p>

<div id="container">
    <div id="chunk">
        <div class="reference-meta">
            <h1>{reference.title}</h1>
            <p class="meta-line">
                {formatReferenceMeta(reference.authors, reference.year)}
                {#if reference.pubmed_id}
                    · PMID {reference.pubmed_id}
                {/if}
            </p>
        </div>
        {#if reference.abstract}
            <ArticleSection html={reference.abstract} field="abstract" />
        {/if}
        <ArticleSection html={reference.body} field="body" />
    </div>

    <div id="sidebar-col">
        <div id="sidebar">
            <section>
                <h2>Provenance</h2>
                {#if selected?.kind === "pointer"}
                    <p>
                        <EntityBadge
                            preferredName={entityName(
                                selected.pointer.entity_id,
                            )}
                            kind={entityKind(selected.pointer.entity_id)}
                        />
                        <q>{selected.pointer.exact_text}</q>
                    </p>
                    {@render attribution(selected.provenance)}
                {:else if selected?.kind === "relation"}
                    {@const rel =
                        provenance.annotation.relations[selected.index]}
                    <p>
                        {entityName(rel.subject)}
                        <em>{displayPredicate(rel.predicate)}</em>
                        {entityName(rel.object)}
                    </p>
                    {@render attribution(
                        provenance.relation_provenance[selected.index],
                    )}
                {:else}
                    <p class="hint">
                        Click an annotation or a relation to see who made and
                        approved it.
                    </p>
                {/if}
            </section>

            <section>
                <h2>Relations</h2>
                {#if provenance.annotation.relations.length === 0}
                    <p class="hint">No relations.</p>
                {/if}
                <ul class="relations">
                    {#each provenance.annotation.relations as rel, index (rel.relation_id)}
                        <li>
                            <button
                                class="relation"
                                class:selected={selected?.kind === "relation" &&
                                    selected.index === index}
                                onclick={() =>
                                    (selected = { kind: "relation", index })}
                            >
                                <EntityBadge
                                    preferredName={entityName(rel.subject)}
                                    kind={entityKind(rel.subject)}
                                />
                                <span class="predicate"
                                    >{displayPredicate(rel.predicate)} →</span
                                >
                                <EntityBadge
                                    preferredName={entityName(rel.object)}
                                    kind={entityKind(rel.object)}
                                />
                            </button>
                        </li>
                    {/each}
                </ul>
            </section>
        </div>
    </div>
</div>

<style>
    .relations {
        list-style: none;
        margin: 0;
        padding: 0;
        display: flex;
        flex-direction: column;
        gap: 0.4rem;
    }

    .relation {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        gap: 0.4rem;
        width: 100%;
        padding: 0.3rem;
        border: 1px solid transparent;
        border-radius: 4px;
        background: none;
        cursor: pointer;
        text-align: left;
    }

    .relation:hover,
    .relation.selected {
        border-color: #ccc;
        background: #f6f6f6;
    }

    .predicate {
        color: #666;
    }

    .provenance dt {
        font-weight: 700;
    }

    .provenance dd {
        margin: 0 0 0.5rem;
    }
</style>
