/**
 * Whether the sidebar shows this user the project's annotation queue.
 *
 * Curators and superusers get sections of their own instead. The layout
 * template and the layout load share this so the queue is fetched exactly
 * when it is rendered: fetched but not rendered is a wasted request, and
 * rendered but not fetched reads as a failed load.
 */
export function showsAnnotationQueue(flags: {
    isSuperuser: boolean;
    isCurator: boolean;
    isAnnotator: boolean;
}): boolean {
    return flags.isAnnotator && !flags.isCurator && !flags.isSuperuser;
}
