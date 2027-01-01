import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import {
  limitsApi,
  storageApi,
  type CloudLimits,
  type CloudStorageInfo,
} from "../api";
import { copyText } from "../clipboard";
import { useI18n } from "../i18n";
import { useRemote } from "../remote";
import { useToast } from "./Toast";
import { Button } from "./ui/Button";
import Icon from "./ui/Icon";
import type { SettingsSection } from "./SettingsModal";
import { cacheUsage } from "./cloud/format";
import ReplaceTokenDialog from "./cloud/ReplaceTokenDialog";
import { useCacheSummary } from "./cloud/useCacheSummary";

type T = (key: string, vars?: Record<string, string | number>) => string;

function useFitCloudPopup(
  open: boolean,
  wrap: { current: HTMLDivElement | null },
  width: number,
  outset: number,
) {
  const pop = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    if (!open) return;
    const fit = () => {
      const el = pop.current;
      const w = wrap.current;
      if (!el || !w) return;
      const col = (w.closest(".main-col") ?? document.documentElement).getBoundingClientRect();
      const wr = w.getBoundingClientRect();
      const m = 8;
      const pw = Math.min(width, col.width - 2 * m);
      const edge = Math.max(Math.min(wr.right + outset, col.right - m), col.left + m + pw);
      const center = (wr.left + wr.right) / 2;
      el.style.setProperty("--rm-w", `${pw}px`);
      el.style.setProperty("--rm-right", `${wr.right - edge}px`);
      el.style.setProperty("--rm-arrow", `${Math.max(16, Math.min(edge - center - 8, pw - 32))}px`);
    };
    fit();
    window.addEventListener("resize", fit);
    return () => window.removeEventListener("resize", fit);
  }, [open, wrap, width, outset]);
  return pop;
}

export function formatRelativeBackup(t: T, iso: string | null | undefined): string {
  if (!iso) return "";
  const ts = new Date(iso).getTime();
  if (!Number.isFinite(ts)) return "";
  const s = Math.max(0, Math.floor((Date.now() - ts) / 1000));
  if (s < 60) return t("cloud_ago_sec", { n: s });
  if (s < 3600) return t("remote_seen_min", { n: Math.floor(s / 60) });
  if (s < 86400) return t("remote_seen_h", { n: Math.floor(s / 3600) });
  return t("remote_seen_d", { n: Math.floor(s / 86400) });
}

export function backupSummaryText(
  t: T,
  backup: CloudStorageInfo["backup"] | null | undefined,
): string {
  if (!backup) return "—";
  const rel = formatRelativeBackup(t, backup.last_backup_at);
  if (backup.status === "up_to_date") {
    return rel ? t("cloud_backup_ago", { rel }) : t("cloud_backup_up_to_date");
  }
  if (backup.status === "lagging") {
    return rel ? t("cloud_backup_lagging_rel", { rel }) : t("cloud_backup_lagging");
  }
  if (backup.status === "unavailable") {
    return t("cloud_backup_unavailable");
  }
  return rel || t("cloud_backup_unknown");
}

export default function CloudIndicator({
  runningCount = 0,
  waitingCount = 0,
  onOpenSettings,
}: {
  runningCount?: number;
  waitingCount?: number;
  onOpenSettings?: (section: SettingsSection) => void;
}) {
  const { t } = useI18n();
  const toast = useToast();
  const { session, connState, retry, signOut, cloudApp, cloudIssue } = useRemote();
  const { cache, reload: reloadCache } = useCacheSummary(cloudApp);
  const [replacing, setReplacing] = useState(false);
  const [open, setOpen] = useState(false);
  const [storageInfo, setStorageInfo] = useState<CloudStorageInfo | null>(null);
  const [limitsInfo, setLimitsInfo] = useState<CloudLimits | null>(null);
  const wrap = useRef<HTMLDivElement>(null);
  const pop = useFitCloudPopup(open, wrap, 400, 32);

  const loadSummary = useCallback(async () => {
    try {
      const [st, lim] = await Promise.allSettled([storageApi.get(), limitsApi.get()]);
      if (st.status === "fulfilled" && st.value.kind === "cloud") {
        setStorageInfo(st.value);
      }
      if (lim.status === "fulfilled") {
        setLimitsInfo(lim.value);
      }
    } catch {
      /* keep previous summary while offline */
    }
  }, []);

  useEffect(() => {
    if (!open) return;
    void loadSummary();
    void reloadCache();
    const onDown = (e: PointerEvent) => {
      if (!wrap.current?.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    document.addEventListener("pointerdown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("pointerdown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [open, loadSummary, reloadCache]);

  if (session?.kind !== "cloud") return null;

  const libraryName = storageInfo?.library_name || session.library_name || "Imagen";
  const publicUrl = storageInfo?.public_url || session.public_url || "";
  const canManageAccess = session.capabilities?.includes("manage_access") ?? false;
  const activeRunning = limitsInfo?.running ?? runningCount;
  const activeWaiting = limitsInfo?.waiting ?? waitingCount;
  const totalRunning = Math.max(runningCount, activeRunning);

  const copy = async (text: string) => {
    toast((await copyText(text)) ? t("copied") : t("copy_failed"), "info");
  };

  const openSection = (section: "storage" | "cloudAccess" | "remote" | "library") => {
    setOpen(false);
    if (onOpenSettings) {
      onOpenSettings(section);
    } else {
      window.dispatchEvent(new CustomEvent("imagen:open-settings", { detail: section }));
    }
  };

  const authType = session.auth?.type;
  const authLabel =
    authType === "passkey"
      ? t("cloud_auth_passkey")
      : authType === "recovery"
        ? t("cloud_auth_recovery")
        : authType === "token"
          ? t("cloud_auth_token")
          : t("cloud_auth_signed_in");

  const generatingText =
    activeRunning > 0 && activeWaiting > 0
      ? t("cloud_pop_generating_both", { running: activeRunning, waiting: activeWaiting })
      : activeRunning > 0
        ? t("cloud_pop_generating_running", { running: activeRunning })
        : activeWaiting > 0
          ? t("cloud_pop_generating_waiting", { waiting: activeWaiting })
          : t("cloud_pop_generating_none");

  const isOffline = connState === "lost";
  const isReconnecting = connState === "reconnecting";
  const pillClass =
    isOffline || isReconnecting || cloudIssue
      ? "warn"
      : totalRunning > 0
        ? "active"
        : "";

  return (
    <div className="rm-wrap" ref={wrap}>
      <button
        type="button"
        className={`rm-pill ${pillClass}${open && !isOffline ? " open" : ""}`}
        aria-haspopup={isOffline ? undefined : "dialog"}
        aria-expanded={isOffline || cloudIssue ? undefined : open}
        title={libraryName}
        onClick={() => {
          if (cloudIssue?.kind === "token") {
            setReplacing(true);
          } else if (isOffline) {
            retry();
          } else {
            setOpen((v) => !v);
          }
        }}
      >
        {cloudIssue ? (
          <>
            <Icon name={cloudIssue.kind === "token" ? "key" : "warning"} />
            <span className="rm-pill-label">
              {t(cloudIssue.kind === "token" ? "cloud_pill_sign_in" : "cloud_pill_update")}
            </span>
          </>
        ) : isOffline ? (
          <>
            <Icon name="cloudOff" />
            <span className="rm-pill-label">{t("cloud_pill_offline")}</span>
          </>
        ) : isReconnecting ? (
          <>
            <Icon name="refresh" />
            <span className="rm-pill-label">{t("cloud_pill_reconnecting")}</span>
          </>
        ) : totalRunning > 0 ? (
          <>
            <Icon name="cloud" />
            <span className="rm-pill-label">{libraryName}</span>
            <span className="rm-count">{totalRunning}</span>
          </>
        ) : (
          <>
            <Icon name="cloud" />
            <span className="rm-pill-label">{libraryName}</span>
            <span className="rm-dot" />
          </>
        )}
      </button>

      {open && cloudIssue?.kind === "version" && (
        <div className="rm-pop" ref={pop} role="dialog" aria-label={libraryName}>
          <div className="rm-pop-sec">
            <p className="m-0">
              {t("cloud_version_b", { app: cloudIssue.app ?? "?", server: cloudIssue.server ?? "?" })}
            </p>
          </div>
          <div className="rm-pop-foot">
            <Button size="sm" variant="link" onClick={() => openSection("library")}>
              {t("cloud_pop_switch")}
            </Button>
          </div>
        </div>
      )}

      {replacing && session.library_id && (
        <ReplaceTokenDialog
          libraryId={session.library_id}
          name={libraryName}
          onClose={() => setReplacing(false)}
          onReplaced={() => {
            setReplacing(false);
            toast(t("token_replaced"), "success");
            retry();
          }}
        />
      )}

      {open && !isOffline && !cloudIssue && (
        <div className="rm-pop" ref={pop} role="dialog" aria-label={libraryName}>
          <div className="rm-pop-head">
            <div className="rm-pop-title">
              <b>{libraryName}</b>
              <span className="muted small">
                {isReconnecting
                  ? t("cloud_pop_sub_reconnecting")
                  : t("cloud_pop_sub_connected")}
              </span>
            </div>
            <span className={`rm-chip ${isReconnecting ? "warn" : "ok"}`}>
              <span className={`rm-dot${isReconnecting ? " warn" : ""}`} />
              {isReconnecting ? t("cloud_status_reconnecting") : t("cloud_status_online")}
            </span>
          </div>

          {publicUrl && (
            <div className="rm-pop-sec">
              <div className="rm-pop-label">
                <span>{t("cloud_pop_open_other")}</span>
                <span className="rm-plain muted">{t("cloud_pop_passkey_hint")}</span>
              </div>
              <div className="rm-addr">
                <span className="rm-mono">{publicUrl}</span>
                <Button size="sm" icon="copy" onClick={() => void copy(publicUrl)}>
                  {t("remote_copy")}
                </Button>
              </div>
            </div>
          )}

          <div className="rm-pop-sec">
            <div className="rm-kv">
              <span>{t(cloudApp ? "cloud_pop_this_mac" : "cloud_pop_this_browser")}</span>
              <b>{cloudApp ? t("cloud_token_named", { name: session.auth?.name || "—" }) : authLabel}</b>
            </div>
            <div className="rm-kv">
              <span>{t("cloud_pop_generating")}</span>
              <b>{generatingText}</b>
            </div>
            <div className="rm-kv">
              <span>{t("cloud_pop_last_backup")}</span>
              <b>
                {cloudApp && storageInfo?.backup.last_backup_at
                  ? formatRelativeBackup(t, storageInfo.backup.last_backup_at)
                  : backupSummaryText(t, storageInfo?.backup)}
              </b>
            </div>
            {cloudApp && (
              <div className="rm-kv">
                <span>{t("cloud_pop_cached")}</span>
                <b>{cache ? cacheUsage(t, cache.total_bytes, cache.settings.limit_gb) : "—"}</b>
              </div>
            )}
          </div>

          {cloudApp && (
            <div className="rm-pop-sec cl-pop-note">
              <Icon name="radio" size="sm" />
              <span className="muted small">{t("cloud_pop_paused")}</span>
            </div>
          )}

          {cloudApp ? (
            <div className="rm-pop-foot cl-pop-foot">
              <Button size="sm" variant="link" onClick={() => openSection("remote")}>
                {t("cloud_pop_access_settings")}
              </Button>
              <Button size="sm" variant="link" onClick={() => openSection("library")}>
                {t("cloud_pop_switch")}
              </Button>
            </div>
          ) : (
          <div className="rm-pop-foot">
            <div className="cloud-pop-links">
              <Button size="sm" variant="link" onClick={() => openSection("storage")}>
                {t("settings_section_storage")}
              </Button>
              {canManageAccess && (
                <Button size="sm" variant="link" onClick={() => openSection("cloudAccess")}>
                  {t("cloud_pop_access_settings")}
                </Button>
              )}
            </div>
            <Button size="sm" variant="link" className="rm-danger" onClick={() => void signOut()}>
              {t("remote_sign_out")}
            </Button>
          </div>
          )}
        </div>
      )}
    </div>
  );
}
