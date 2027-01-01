import { useCallback, useEffect, useState } from "react";
import { cloudCacheApi, type CloudCacheSummary } from "../../api";

export function useCacheSummary(enabled = true) {
  const [cache, setCache] = useState<CloudCacheSummary | null>(null);
  const reload = useCallback(async () => {
    if (!enabled) return;
    try {
      setCache(await cloudCacheApi.get());
    } catch {
      /* keep what we have */
    }
  }, [enabled]);
  useEffect(() => {
    void reload();
  }, [reload]);
  return { cache, setCache, reload };
}
