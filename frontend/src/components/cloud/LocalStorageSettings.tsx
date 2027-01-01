import { useEffect, useState } from "react";
import { type CloudLibrary, cloudLibraryApi, type LocalStorageInfo, storageApi } from "../../api";
import { useI18n } from "../../i18n";
import { useRemote } from "../../remote";
import { shellAction } from "../../shell";
import { Button } from "../ui/Button";
import Icon from "../ui/Icon";
import { cacheUsage, formatSize } from "./format";
import RefreshOriginals from "./RefreshOriginals";
import UploadToCloud from "./UploadToCloud";
import { useCacheSummary } from "./useCacheSummary";
import type { QueueCounts } from "./useSwitchConfirm";

// Settings › Storage for a folder on this Mac.
export default function LocalStorageSettings({
  queue,
  onManageCache,
}: {
  queue: QueueCounts;
  onManageCache: () => void;
}) {
  const { t } = useI18n();
  const { session } = useRemote();
  const canUpload = session?.capabilities?.includes("upload_to_cloud") ?? false;
  const [info, setInfo] = useState<LocalStorageInfo | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [clouds, setClouds] = useState<CloudLibrary[]>([]);
  const { cache } = useCacheSummary();

  useEffect(() => {
    storageApi
      .get()
      .then((next) => next.kind === "local" && setInfo(next))
      .catch((e) => setError((e as Error).message));
    cloudLibraryApi.list().then(setClouds).catch(() => {});
  }, []);

  if (!info) {
    return (
      <div className="settings-body">
        {error ? (
          <div className="rm-callout warn"><Icon name="warning" size="sm" /><span>{error}</span></div>
        ) : (
          <div className="settings-status" role="status"><span className="spinner" />{t("loading")}</div>
        )}
      </div>
    );
  }

  const showUpload = canUpload && clouds.length > 0;
  const showCache = cache && (clouds.length > 0 || cache.total_bytes > 0);

  return (
    <div className="settings-body">
      <div className="settings-lib-card">
        <span className="settings-lib-icon"><Icon name="laptop" /></span>
        <div className="settings-lib-text">
          <span className="settings-lib-name">{t("storage_on_mac")}</span>
          <span className="settings-mono" title={info.path}>{info.path}</span>
          <span className="muted small">{t("storage_on_mac_b")}</span>
        </div>
        <Button size="sm" onClick={() => shellAction("reveal-library")}>{t("settings_reveal_library")}</Button>
      </div>

      <div className="settings-group">
        <h4>{t("storage_space")}</h4>
        <div className="rm-rows">
          <div className="rm-row">
            <Icon name="library" size="sm" />
            <div className="rm-row-text">
              <b>{t("storage_originals")}</b>
              <span>{t("storage_files", { n: info.originals.count.toLocaleString() })}</span>
            </div>
            <span className="cl-value">{formatSize(info.originals.bytes)}</span>
          </div>
          {/* Same condition as uploading: the Mac's own window only. */}
          {canUpload && <RefreshOriginals />}
          <div className="rm-row">
            <Icon name="columnSettings" size="sm" />
            <div className="rm-row-text">
              <b>{t("storage_thumbs")}</b>
              <span>{t("storage_thumbs_b")}</span>
            </div>
            <span className="cl-value">{formatSize(info.thumbs.bytes)}</span>
          </div>
          <div className="rm-row">
            <Icon name="history" size="sm" />
            <div className="rm-row-text">
              <b>{t("storage_backups")}</b>
              <span>{t("storage_backups_b")}</span>
            </div>
            <span className="cl-value">{formatSize(info.backups.bytes)}</span>
          </div>
        </div>
      </div>

      {(showUpload || showCache) && (
        <div className="settings-group">
          <h4>{t("storage_cloud")}</h4>
          <div className="rm-rows">
            {showUpload && <UploadToCloud clouds={clouds} queue={queue} />}
            {showCache && <div className="rm-row">
              <Icon name="hardDrive" size="sm" />
              <div className="rm-row-text">
                <b>{t("storage_cached_cloud")}</b>
                <span>{t("storage_cached_on_mac", { usage: cacheUsage(t, cache.total_bytes, cache.settings.limit_gb) })}</span>
              </div>
              <Button size="sm" onClick={onManageCache}>{t("storage_manage")}</Button>
            </div>}
          </div>
        </div>
      )}
    </div>
  );
}
