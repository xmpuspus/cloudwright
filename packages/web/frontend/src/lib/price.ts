/** True if the total leaves out a component or a transfer whose price is unknown. */
export function isSubtotal(
  estimate?: { unpriced_components?: string[]; omitted_transfer_connections?: number[] } | null,
): boolean {
  return Boolean(estimate?.unpriced_components?.length || estimate?.omitted_transfer_connections?.length);
}
