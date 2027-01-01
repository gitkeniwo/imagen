import { useEffect, useState } from "react";
import {
  type CacheIdleDays,
  type CacheKind,
  type CacheLimitGb,
  cloudCacheApi,
  cloudLibraryApi,
  type CloudLibrary,
} from "../../api";
import { useI18n } from "../../i18n";
import { useRemote } from "../../remote";
import { useToast } from "../Toast";
import { Button } from "../ui/Button";
import Segmented from "../ui/Segmented";
import Icon from "../ui/Icon";
import { formatSize } from "./format";
import { useCacheSummary } from "./useCacheSummary";

const LIMITS: CacheLimitGb[] = [1, 2, 5, 10, null];
const KINDS: CacheKind[] = ["originals", "thumbs"];

// Settings › Storage › Cached images. Everything here can be downloaded again,
// so clearing never asks first.
export default function CacheSettings() {
  const { t, lang } = useI18n();
  const toast = useToast();
  const { cloudApp, session } = useRemote();
  const { cache, setCache, reload } = useCacheSummary();
  const [libraries, setLibraries] = useState<CloudLibrary[]>([]);
  const [checked, setChecked] = useState<Record<CacheKind, boolean>>({ originals: true, thumbs: true });
  const [busy, setBusy] = useState(false);
  // Slider position while dragging; saved on release, so passing a small
  // value on the way never evicts anything.
  const [drag, setDrag] = useState<number | null>(null);

  useEffect(() => {
    cloudLibraryApi.list().then(setLibraries).catch(() => {});
  }, []);

  if (!cache) {
    return (
      <div className="settings-body">
        <div className="settings-status" role="status">
          <span className="spinner" />
          {t("loading")}
        </div>
      </div>
    );
  }

  const total = cache.total_bytes;
  const share = (bytes: number) => (total > 0 ? Math.round((bytes / total) * 100) : 0);
  const diskPercent = cache.disk.total_bytes > 0 ? (total / cache.disk.total_bytes) * 100 : 0;
  const selected = KINDS.filter((kind) => checked[kind]);
  const selectedBytes = selected.reduce((sum, kind) => sum + cache.by_kind[kind].bytes, 0);

  const act = async (work: () => Promise<number>) => {
    if (busy) return;
    setBusy(true);
    try {
      const freed = await work();
      if (freed > 0) toast(t("cache_freed", { size: formatSize(freed) }), "success");
    } catch (e) {
      toast(t("cache_failed", { msg: (e as Error).message }));
    } finally {
      await reload();
      setBusy(false);
    }
  };

  const clear = (target: Parameters<typeof cloudCacheApi.clear>[0]) =>
    act(async () => (await cloudCacheApi.clear(target)).freed_bytes);

  const configure = (patch: Parameters<typeof cloudCacheApi.update>[0]) =>
    act(async () => {
      const next = await cloudCacheApi.update(patch);
      setCache(next);
      return Math.max(0, total - next.total_bytes);
    });

  const savedIndex = LIMITS.indexOf(cache.settings.limit_gb);
  const index = drag ?? savedIndex;
  const limitLabel = (limit: CacheLimitGb) => (limit === null ? t("cache_no_limit") : `${limit} GB`);
  const commitLimit = () => {
    if (drag === null) return;
    setDrag(null);
    if (drag !== savedIndex) void configure({ limit_gb: LIMITS[drag] });
  };

  const openedLabel = (id: string) => {
    if (cloudApp && id === session?.library_id) return t("cache_open_now");
    const opened = libraries.find((library) => library.id === id)?.opened_at;
    if (!opened) return "";
    const date = new Date(typeof opened === "number" ? opened * 1000 : opened);
    if (Number.isNaN(date.getTime())) return "";
    return t("cache_last_opened", {
      date: date.toLocaleDateString(lang === "zh" ? "zh-CN" : "en-US", { month: "short", day: "numeric" }),
    });
  };

  return (
    <div className="settings-body">
      <div className="cl-cache-total">
        <div>
          <b>{formatSize(total)}</b>
          <span className="muted small">
            {diskPercent > 0 && diskPercent < 0.1
              ? t("cache_disk_tiny")
              : t("cache_disk", { percent: diskPercent.toFixed(1) })}
          </span>
        </div>
        <div className="cl-cache-bar" aria-hidden="true">
          {KINDS.map((kind) =>
            cache.by_kind[kind].bytes > 0 ? (
              <span key={kind} className={kind} style={{ flexGrow: cache.by_kind[kind].bytes }} />
            ) : null,
          )}
        </div>
      </div>

      <div className="rm-rows">
        {KINDS.map((kind) => (
          <label key={kind} className="rm-row cl-check-row">
            <input
              type="checkbox"
              className={kind}
              checked={checked[kind]}
              onChange={(e) => setChecked((c) => ({ ...c, [kind]: e.target.checked }))}
            />
            <span className="rm-row-text">
              <b>
                {t(`cache_${kind}`)} <span className="muted">{share(cache.by_kind[kind].bytes)}%</span>
              </b>
            </span>
            <span className="cl-value">{formatSize(cache.by_kind[kind].bytes, 2)}</span>
          </label>
        ))}
        <div className="rm-row">
          <div className="rm-row-text">
            <span>{t("cache_note")}</span>
          </div>
          <Button
            size="sm"
            icon="clear"
            disabled={busy || selectedBytes === 0}
            onClick={() => void clear({ kinds: selected })}
          >
            {t("cache_clear_size", { size: formatSize(selectedBytes) })}
          </Button>
        </div>
      </div>

      {cache.by_library.length > 0 && (
        <div className="settings-group">
          <h4>{t("cache_by_library")}</h4>
          <div className="rm-rows">
            {cache.by_library.map((item) => (
              <div key={item.library_id} className="rm-row">
                <Icon name="cloud" size="sm" />
                <div className="rm-row-text">
                  <b>{item.name}</b>
                  <span>{openedLabel(item.library_id)}</span>
                </div>
                <span className="cl-value">{formatSize(item.total_bytes)}</span>
                <Button
                  size="sm"
                  disabled={busy}
                  aria-label={t("cache_clear_library", { name: item.name })}
                  onClick={() => void clear({ library: item.library_id })}
                >
                  {t("cache_clear")}
                </Button>
              </div>
            ))}
          </div>
        </div>
      )}

      <div className="settings-group">
        <h4 id="cache-limit-title">{t("cache_limit_t")}</h4>
        <div className="cl-slider">
          <div className="cl-slider-labels" aria-hidden="true">
            {LIMITS.map((limit, i) => (
              <span key={String(limit)} className={i === index ? "on" : ""}>{limitLabel(limit)}</span>
            ))}
          </div>
          <div className="cl-slider-track">
            <div className="cl-slider-rail">
              <span style={{ width: `${(index / (LIMITS.length - 1)) * 100}%` }} />
              {LIMITS.map((limit, i) => (
                <i
                  key={String(limit)}
                  className={i <= index ? "on" : ""}
                  style={{ left: `${(i / (LIMITS.length - 1)) * 100}%` }}
                />
              ))}
            </div>
            <input
              type="range"
              min={0}
              max={LIMITS.length - 1}
              step={1}
              value={index}
              aria-labelledby="cache-limit-title"
              aria-valuetext={limitLabel(LIMITS[index])}
              onChange={(e) => setDrag(Number(e.target.value))}
              onPointerUp={commitLimit}
              onKeyUp={commitLimit}
              onBlur={commitLimit}
            />
          </div>
        </div>
        <p className="muted small m-0 settings-note">{t("cache_limit_b")}</p>
      </div>

      <div className="settings-group">
        <h4>{t("cache_idle_t")}</h4>
        <Segmented
          className="cl-idle"
          value={cache.settings.max_idle_days ?? 0}
          disabled={busy}
          onChange={(days) => void configure({ max_idle_days: (days || null) as CacheIdleDays })}
          options={[
            { value: 7, label: t("cache_idle_week") },
            { value: 30, label: t("cache_idle_month") },
            { value: 90, label: t("cache_idle_quarter") },
            { value: 0, label: t("cache_idle_never") },
          ]}
        />
      </div>
    </div>
  );
}
