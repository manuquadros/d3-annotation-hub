import type { AxeMatchers } from "vitest-axe";

// vitest-axe ships its augmentation for the old global `Vi` namespace, which
// Vitest 4 no longer reads; the matchers are registered in vitest.setup.ts.
// The type parameter and its default must match Vitest's own declaration for
// the interfaces to merge, which is what the suppressions below cover.
declare module "vitest" {
    /* eslint-disable @typescript-eslint/no-explicit-any, @typescript-eslint/no-unused-vars, @typescript-eslint/no-empty-object-type */
    interface Matchers<T = any> extends AxeMatchers {}
    /* eslint-enable @typescript-eslint/no-explicit-any, @typescript-eslint/no-unused-vars, @typescript-eslint/no-empty-object-type */
}
