export function formatSize(bytes: number, gbDigits = 1): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 ** 2) return `${Math.round(bytes / 1024)} KB`;
  if (bytes < 1024 ** 3) return `${Math.round(bytes / 1024 ** 2)} MB`;
  return `${(bytes / 1024 ** 3).toFixed(gbDigits)} GB`;
}

/** "1.2 of 2 GB", or just the size when there is no limit. */
export function cacheUsage(
  t: (key: string, vars?: Record<string, string | number>) => string,
  total: number,
  limitGb: number | null,
): string {
  if (limitGb === null) return t("cache_usage_no_limit", { used: formatSize(total) });
  const used = total < 1024 ** 3 ? formatSize(total) : (total / 1024 ** 3).toFixed(1);
  return t("cache_usage", { used, limit: limitGb });
}

export function hostOf(url: string): string {
  return url.replace(/^https?:\/\//, "").replace(/\/$/, "");
}
