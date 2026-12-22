/** The spec as text, without the node positions that a drag saves. */
export function withoutLayout<Spec extends { metadata?: unknown }>(spec: Spec): string {
  return JSON.stringify({ ...spec, metadata: { ...(spec.metadata as object), canvas: undefined } });
}
