import { type FormEvent, useCallback, useEffect, useState } from "react";
import {
  api,
  ApiError,
  storageApi,
  type CloudStorageInfo,
} from "../api";
import { useI18n } from "../i18n";
import { useRemote } from "../remote";
import UploadSource from "./cloud/UploadSource";
import { formatRelativeBackup } from "./CloudIndicator";
import { useToast } from "./Toast";
import { Button } from "./ui/Button";
import Icon from "./ui/Icon";

function fmtBytes(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${Math.round(n / 1024)} KB`;
  if (n < 1024 * 1024 * 1024) return `${(n / 1024 / 1024).toFixed(1)} MB`;
  return `${(n / 1024 / 1024 / 1024).toFixed(2)} GB`;
}

function formatShortDate(iso: string | null | undefined): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

export function backupChip(
  t: (key: string, vars?: Record<string, string | number>) => string,
  backup: CloudStorageInfo["backup"],
): { tone: "ok" | "warn" | "neutral"; text: string } {
  const rel = formatRelativeBackup(t, backup.last_backup_at);
  if (backup.status === "up_to_date") {
    return { tone: "ok", text: rel ? t("cloud_backup_ago", { rel }) : t("cloud_backup_up_to_date") };
  }
  if (backup.status === "lagging") {
    return { tone: "warn", text: rel ? t("cloud_backup_lagging_rel", { rel }) : t("cloud_backup_lagging") };
  }
  if (backup.status === "unavailable") {
    return { tone: "warn", text: t("cloud_backup_unavailable") };
  }
  return { tone: "neutral", text: rel || t("cloud_backup_unknown") };
}

export default function CloudStorageSettings() {
  const { t } = useI18n();
  const toast = useToast();
  const { session, refreshSession } = useRemote();

  const [info, setInfo] = useState<CloudStorageInfo | null>(null);
  const [historyCount, setHistoryCount] = useState<number | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);

  const [renameOpen, setRenameOpen] = useState(false);
  const [renameText, setRenameText] = useState("");
  const [renameBusy, setRenameBusy] = useState(false);
  const [renameError, setRenameError] = useState<string | null>(null);

  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<{ ok: true; latency_ms: number } | null>(null);
  const [testError, setTestError] = useState<string | null>(null);

  const canTest = session?.auth?.type === "passkey";

  const loadStorage = useCallback(async () => {
    setLoadError(null);
    try {
      const [st, lib] = await Promise.allSettled([storageApi.get(), api.getLibrary()]);
      if (st.status === "rejected") {
        throw st.reason;
      }
      if (st.value.kind !== "cloud") {
        throw new Error("Expected cloud storage info");
      }
      setInfo(st.value);
      if (lib.status === "fulfilled") {
        setHistoryCount(lib.value.history);
      }
    } catch (err) {
      setLoadError((err as Error).message || t("cloud_signin_network"));
    } finally {
      setLoading(false);
    }
  }, [t]);

  useEffect(() => {
    void loadStorage();
  }, [loadStorage]);

  useEffect(() => {
    if (!renameOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !renameBusy) {
        e.preventDefault();
        e.stopPropagation();
        setRenameOpen(false);
      }
    };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [renameOpen, renameBusy]);

  const openRename = () => {
    if (!info) return;
    setRenameText(info.library_name);
    setRenameError(null);
    setRenameOpen(true);
  };

  const submitRename = async (e: FormEvent) => {
    e.preventDefault();
    const cleaned = renameText.trim();
    if (!cleaned || renameBusy) return;
    setRenameBusy(true);
    setRenameError(null);
    try {
      const updated = await storageApi.setName(cleaned);
      setInfo((prev) => (prev ? { ...prev, library_name: updated.library_name } : prev));
      setRenameOpen(false);
      toast(t("cloud_storage_renamed"), "success");
      await refreshSession();
    } catch (err) {
      setRenameError((err as Error).message);
    } finally {
      setRenameBusy(false);
    }
  };

  const runTest = async () => {
    if (testing || !canTest) return;
    setTesting(true);
    setTestResult(null);
    setTestError(null);
    try {
      const res = await storageApi.test();
      setTestResult(res);
    } catch (err) {
      if (err instanceof ApiError) {
        if (err.status === 429) {
          setTestError(t("cloud_storage_test_rate_limited"));
        } else if (err.status === 503 || err.detail === "storage_unavailable") {
          setTestError(t("cloud_storage_test_unavailable"));
        } else if (err.status === 403) {
          setTestError(t("cloud_storage_test_passkey_only"));
        } else {
          setTestError(err.message);
        }
      } else {
        setTestError((err as Error).message || t("cloud_signin_network"));
      }
    } finally {
      setTesting(false);
    }
  };

  if (loading) {
    return (
      <div className="settings-body">
        <div className="settings-status" role="status">
          <span className="spinner" />
          {t("loading")}
        </div>
      </div>
    );
  }

  if (loadError || !info) {
    return (
      <div className="settings-body">
        <div className="rm-callout warn">
          <Icon name="warning" size="sm" />
          <span>{loadError || t("cloud_signin_network")}</span>
        </div>
        <div className="settings-actions">
          <Button onClick={() => void loadStorage()}>{t("remote_retry")}</Button>
        </div>
      </div>
    );
  }

  const totalBytes = info.originals.bytes + info.thumbs.bytes + info.db_bytes;
  const mediaBytes = info.originals.bytes + info.thumbs.bytes;
  const summaryParts = [
    t("cloud_storage_count_images", { n: info.originals.count }),
    ...(historyCount !== null ? [t("cloud_storage_count_history", { n: historyCount })] : []),
    fmtBytes(totalBytes),
  ];

  const backup = backupChip(t, info.backup);

  const lastBackupDate = formatShortDate(info.backup.last_backup_at);

  return (
    <div className="settings-body">
      <div className="rm-card">
        <span className="rm-card-icon">
          <Icon name="cloud" />
        </span>
        <div className="rm-card-text">
          <span className="rm-card-title">{info.library_name}</span>
          <span className="muted small">{summaryParts.join(" · ")}</span>
        </div>
        <Button size="sm" onClick={openRename}>
          {t("cloud_storage_rename")}
        </Button>
      </div>

      {info.upload_source && <UploadSource initial={info.upload_source} />}

      <div className="settings-group">
        <h4>{t("cloud_storage_on_server")}</h4>
        <div className="rm-rows">
          <div className="rm-row cloud-row">
            <Icon name="cloud" size="sm" />
            <div className="rm-row-text">
              <b>{t("cloud_storage_images")}</b>
              <span>
                {t("cloud_storage_images_sub", {
                  bucket: info.bucket,
                  originals: info.originals.count,
                  origSize: fmtBytes(info.originals.bytes),
                  thumbs: info.thumbs.count,
                  thumbSize: fmtBytes(info.thumbs.bytes),
                })}
              </span>
            </div>
            <span className="cloud-row-value">{fmtBytes(mediaBytes)}</span>
          </div>

          <div className="rm-row cloud-row">
            <Icon name="hardDrive" size="sm" />
            <div className="rm-row-text">
              <b>{t("cloud_storage_db")}</b>
              <span>{t("cloud_storage_db_sub", { size: fmtBytes(info.db_bytes) })}</span>
            </div>
            <span className={`rm-chip ${backup.tone}`}>
              {(info.backup.status === "up_to_date" || info.backup.status === "lagging") && (
                <span className={`rm-dot${info.backup.status === "lagging" ? " warn" : ""}`} />
              )}
              {backup.text}
            </span>
          </div>

          <div className="rm-row cloud-row">
            <Icon name="history" size="sm" />
            <div className="rm-row-text">
              <b>{t("cloud_storage_restore_t")}</b>
              <span>{t("cloud_storage_restore_b")}</span>
            </div>
            <span className="small muted">
              {lastBackupDate
                ? t("cloud_storage_since", { date: lastBackupDate })
                : t("cloud_storage_7days")}
            </span>
          </div>

          <div className="rm-row cloud-row">
            <Icon name="delete" size="sm" />
            <div className="rm-row-text">
              <b>{t("cloud_storage_deleted_t")}</b>
              <span>{t("cloud_storage_deleted_b")}</span>
            </div>
            <span className="small muted">
              {t("cloud_storage_deleted_val", {
                count: info.pending_deletes.count,
                size: fmtBytes(info.pending_deletes.bytes),
              })}
            </span>
          </div>
        </div>
      </div>

      <div className="settings-group rm-group">
        <h4>
          {t("cloud_storage_config_t")}
          <span className="rm-chip neutral">
            <Icon name="lock" size="sm" />
            {t("cloud_storage_set_at_deploy")}
          </span>
        </h4>
        <div className="rm-rows">
          <div className="rm-row cloud-kv-row">
            <span className="cloud-kv-label">{t("cloud_storage_endpoint")}</span>
            <span className="rm-mono cloud-kv-val">{info.endpoint}</span>
          </div>
          <div className="rm-row cloud-kv-row">
            <span className="cloud-kv-label">{t("cloud_storage_region")}</span>
            <span className="rm-mono cloud-kv-val">{info.region}</span>
          </div>
          <div className="rm-row cloud-kv-row">
            <span className="cloud-kv-label">{t("cloud_storage_bucket")}</span>
            <span className="rm-mono cloud-kv-val">{info.bucket}</span>
          </div>
          <div className="rm-row cloud-kv-row">
            <span className="cloud-kv-label">{t("cloud_storage_file_path")}</span>
            <span className="rm-mono cloud-kv-val">{"images/{sha256}.{ext}"}</span>
          </div>
          <div className="rm-row cloud-kv-row">
            <span className="cloud-kv-label">{t("cloud_storage_access_key")}</span>
            <span className="rm-mono cloud-kv-val">{`•••• ${info.access_key_last4}`}</span>
          </div>
          <div className="rm-row cloud-row">
            <Icon
              name={testResult?.ok ? "check" : testError ? "warning" : "refresh"}
              size="sm"
              className={testResult?.ok ? "cloud-ic-ok" : testError ? "cloud-ic-warn" : undefined}
            />
            <div className="rm-row-text">
              {testResult?.ok ? (
                <>
                  <b>{t("cloud_storage_test_ok")}</b>
                  <span>{t("cloud_storage_test_ok_sub", { ms: testResult.latency_ms })}</span>
                </>
              ) : testError ? (
                <>
                  <b>{t("cloud_storage_test_fail")}</b>
                  <span>{testError}</span>
                </>
              ) : (
                <>
                  <b>{t("cloud_storage_test_idle_t")}</b>
                  <span>{t("cloud_storage_test_idle_b")}</span>
                </>
              )}
            </div>
            <Button
              size="sm"
              disabled={testing || !canTest}
              title={!canTest ? t("cloud_storage_test_passkey_only") : undefined}
              onClick={() => void runTest()}
            >
              {testing ? t("checking_connection") : t("cloud_storage_test_btn")}
            </Button>
          </div>
        </div>
      </div>

      <p className="muted small m-0 settings-note">
        {t("cloud_storage_footer_prefix")}{" "}
        {info.separate_backup_bucket
          ? t("cloud_storage_backup_separate")
          : t("cloud_storage_backup_same")}
      </p>

      {renameOpen && (
        <div
          className="overlay"
          role="dialog"
          aria-modal="true"
          aria-label={t("cloud_storage_rename_t")}
          onClick={() => {
            if (!renameBusy) setRenameOpen(false);
          }}
        >
          <form
            className="modal cloud-dialog"
            onSubmit={submitRename}
            onClick={(e) => e.stopPropagation()}
          >
            <h3 className="mt-0">{t("cloud_storage_rename_t")}</h3>
            <div>
              <label className="cloud-field-lbl" htmlFor="cloud-library-name-input">
                {t("cloud_passkey_name_label")}
              </label>
              <input
                id="cloud-library-name-input"
                className="cloud-field"
                value={renameText}
                maxLength={80}
                autoFocus
                disabled={renameBusy}
                onChange={(e) => {
                  setRenameError(null);
                  setRenameText(e.target.value);
                }}
              />
            </div>
            {renameError && (
              <div className="rm-login-msg err" role="alert">
                <Icon name="warning" size="sm" />
                <span>{renameError}</span>
              </div>
            )}
            <div className="modal-actions">
              <Button disabled={renameBusy} onClick={() => setRenameOpen(false)}>
                {t("cancel")}
              </Button>
              <Button
                type="submit"
                variant="primary"
                disabled={renameBusy || !renameText.trim()}
              >
                {renameBusy ? t("saving") : t("save")}
              </Button>
            </div>
          </form>
        </div>
      )}
    </div>
  );
}
