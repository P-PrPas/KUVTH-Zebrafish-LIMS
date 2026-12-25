export function donorBatchLabel(batch: Record<string, unknown> | undefined, fallback = ""): string {
  if (!batch) return fallback;
  const parts = [batch.strain, batch.preparation, batch.batchCode]
    .filter((part): part is string => typeof part === "string" && Boolean(part.trim()))
    .map((part) => part.trim());
  return parts.join(" · ") || String(batch.name ?? batch.id ?? fallback);
}
