import { useEffect, useState } from "react";
import { api, type CloudStorageInfo, storageApi } from "../../api";
import { useI18n } from "../../i18n";
import { useRemote } from "../../remote";
import { shellAction } from "../../shell";
import { backupChip } from "../CloudStorageSettings";
import { Button } from "../ui/Button";
import Icon from "../ui/Icon";
import { cacheUsage, formatSize } from "./format";
import UploadSource from "./UploadSource";
import { useCacheSummary } from "./useCacheSummary";

// Settings › Storage in the Mac app with a cloud library: what this Mac keeps
// and what the server holds. Server settings are changed in the browser.
export default function CloudAppStorageSettings({ onManageCache }: { onManageCache: () => void }) {
  const { t, lang } = useI18n();
  const { session, connState, cloudIssue } = useRemote();
  const [info, setInfo] = useState<CloudStorageInfo | null>(null);
  const [history, setHistory] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const { cache } = useCacheSummary();

  useEffect(() => {
    storageApi
      .get()
      .then((next) => next.kind === "cloud" && setInfo(next))
      .catch((e) => setError((e as Error).message));
    api.getLibrary().then((lib) => setHistory(lib.history)).catch(() => {});
  }, []);

  const name = info?.library_name || session?.library_name || "";
  const url = info?.public_url || session?.public_url || "";
  const connected = connState === "ok" && !cloudIssue && !error;
  const backup = info ? backupChip(t, info.backup) : null;
  const since = info?.backup.last_backup_at ? new Date(info.backup.last_backup_at) : null;

  return (
    <div className="settings-body">
      <div className="settings-lib-card">
        <span className="settings-lib-icon"><Icon name="cloud" /></span>
        <div className="settings-lib-text">
          <span className="settings-lib-name">
            {name}
            <span className={`rm-chip ${connected ? "ok" : "warn"}`}>
              <span className={`rm-dot${connected ? "" : " warn"}`} />
              {connected ? t("remote_connected") : t("cloud_status_offline")}
            </span>
          </span>
          <span className="settings-mono">{url}</span>
          {info && (
            <span className="muted small">
              {[
                t("cloud_storage_count_images", { n: info.originals.count.toLocaleString() }),
                history === null ? null : t("cloud_storage_count_history", { n: history.toLocaleString() }),
                formatSize(info.originals.bytes + info.thumbs.bytes + info.db_bytes),
              ]
                .filter(Boolean)
                .join(" · ")}
            </span>
          )}
        </div>
        <Button size="sm" icon="openSeries" onClick={() => shellAction("open-cloud-web")}>
          {t("storage_open_browser")}
        </Button>
      </div>

      <div className="settings-group">
        <h4>{t("storage_on_mac")}</h4>
        <div className="rm-rows">
          <div className="rm-row">
            <Icon name="hardDrive" size="sm" />
            <div className="rm-row-text">
              <b>{t("storage_cached")}</b>
              <span>
                {cache
                  ? t("storage_cached_faster", { usage: cacheUsage(t, cache.total_bytes, cache.settings.limit_gb) })
                  : "—"}
              </span>
            </div>
            <Button size="sm" onClick={onManageCache}>{t("storage_manage")}</Button>
          </div>
        </div>
      </div>

      {error && (
        <div className="rm-callout warn"><Icon name="warning" size="sm" /><span>{t("storage_server_unavailable")}</span></div>
      )}
      {info?.upload_source && <UploadSource initial={info.upload_source} />}
      {info && (
        <div className="settings-group">
          <h4>{t("cloud_storage_on_server")}</h4>
          <div className="rm-rows">
            <div className="rm-row">
              <Icon name="cloud" size="sm" />
              <div className="rm-row-text">
                <b>{t("cloud_storage_images")}</b>
                <span>{t("storage_bucket", { bucket: info.bucket })}</span>
              </div>
              <span className="cl-value">{formatSize(info.originals.bytes + info.thumbs.bytes)}</span>
            </div>
            <div className="rm-row">
              <Icon name="hardDrive" size="sm" />
              <div className="rm-row-text">
                <b>{t("cloud_storage_db")}</b>
                <span>{t("storage_db_b")}</span>
              </div>
              {backup && (
                <span className={`rm-chip ${backup.tone}`}>
                  {backup.tone !== "neutral" && <span className={`rm-dot${backup.tone === "warn" ? " warn" : ""}`} />}
                  {backup.text}
                </span>
              )}
            </div>
            <div className="rm-row">
              <Icon name="history" size="sm" />
              <div className="rm-row-text">
                <b>{t("cloud_storage_restore_t")}</b>
                <span>{t("cloud_storage_restore_b")}</span>
              </div>
              <span className="small muted">
                {since && !Number.isNaN(since.getTime())
                  ? t("cloud_storage_since", {
                      date: since.toLocaleDateString(lang === "zh" ? "zh-CN" : "en-US", { month: "short", day: "numeric" }),
                    })
                  : t("cloud_storage_7days")}
              </span>
            </div>
            <div className="rm-row">
              <Icon name="delete" size="sm" />
              <div className="rm-row-text">
                <b>{t("cloud_storage_deleted_t")}</b>
                <span>{t("cloud_storage_deleted_b")}</span>
              </div>
              <span className="small muted">
                {t("cloud_storage_deleted_val", {
                  count: info.pending_deletes.count,
                  size: formatSize(info.pending_deletes.bytes),
                })}
              </span>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
