import { useCallback, useEffect, useState } from "react";
import {
  api,
  type CloudLimits,
  isProviderId,
  limitsApi,
  ProviderCheck,
  ProviderId,
  ProviderInfo,
} from "../api";
import { useI18n } from "../i18n";
import { useProviders } from "../useProviders";
import { useRemote } from "../remote";
import { useConfirm } from "./ConfirmDialog";
import { useToast } from "./Toast";
import { Button, IconButton } from "./ui/Button";
import Icon from "./ui/Icon";

function statusOf(provider: ProviderInfo): "ready" | "setup" | "off" {
  if (!provider.enabled) return "off";
  return provider.configured ? "ready" : "setup";
}

function statusLabel(
  t: (key: string) => string,
  status: ReturnType<typeof statusOf>,
) {
  if (status === "ready") return t("provider_ready");
  if (status === "off") return t("provider_off");
  return t("provider_not_set_up");
}

const errorKey = (message: string) =>
  ["last_provider", "key_from_env", "key_env_only"].includes(message)
    ? `provider_error_${message}`
    : null;

function formatResetTime(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

export default function ProvidersSettings({
  initialProvider,
  onSaved,
}: {
  initialProvider?: ProviderId;
  onSaved: () => void;
}) {
  const { t } = useI18n();
  const toast = useToast();
  const { providers, enabled, anyReady, loading, reload } = useProviders();
  const { role, session } = useRemote();
  const isCloud = session?.kind === "cloud";
  const canEditLimits = session?.capabilities?.includes("edit_limits") ?? false;
  const locked = role === "member";
  const askConfirm = useConfirm();
  const [selected, setSelected] = useState<ProviderId>(
    initialProvider && isProviderId(initialProvider) ? initialProvider : "vertex",
  );
  const [limits, setLimits] = useState<CloudLimits | null>(null);
  const [limitsLoading, setLimitsLoading] = useState(isCloud);
  const [limitsError, setLimitsError] = useState<string | null>(null);
  const [limitInput, setLimitInput] = useState("100");
  const [limitSaving, setLimitSaving] = useState(false);
  const [project, setProject] = useState("");
  const [location, setLocation] = useState("global");
  const [keyInput, setKeyInput] = useState("");
  const [replacingKey, setReplacingKey] = useState(false);
  const [saving, setSaving] = useState(false);
  const [checking, setChecking] = useState(false);
  const [check, setCheck] = useState<ProviderCheck | null>(null);
  const [err, setErr] = useState<string | null>(null);

  const info = providers.find((provider) => provider.id === selected);
  const detail = info?.detail;

  const loadLimits = useCallback(async () => {
    if (!isCloud) return;
    setLimitsError(null);
    try {
      const next = await limitsApi.get();
      setLimits(next);
      setLimitInput(String(next.daily_limit));
    } catch (cause) {
      setLimitsError((cause as Error).message);
    } finally {
      setLimitsLoading(false);
    }
  }, [isCloud]);

  useEffect(() => {
    if (isCloud) void loadLimits();
  }, [isCloud, loadLimits]);

  const saveDailyLimit = async (rawVal: number) => {
    if (!isCloud || !canEditLimits || limitSaving) return;
    const clamped = Math.min(1000, Math.max(1, Math.round(rawVal)));
    setLimitInput(String(clamped));
    if (limits && clamped === limits.daily_limit) return;
    setLimitSaving(true);
    setLimitsError(null);
    try {
      const next = await limitsApi.setDailyLimit(clamped);
      setLimits(next);
      setLimitInput(String(next.daily_limit));
      toast(t("cloud_limits_saved"), "success");
    } catch (cause) {
      setLimitsError((cause as Error).message);
      if (limits) setLimitInput(String(limits.daily_limit));
    } finally {
      setLimitSaving(false);
    }
  };

  useEffect(() => {
    if (initialProvider && isProviderId(initialProvider)) {
      setSelected(initialProvider);
    }
  }, [initialProvider]);

  useEffect(() => {
    if (!info) return;
    setProject(info.detail.project ?? "");
    setLocation(info.detail.location || "global");
    setKeyInput("");
    setReplacingKey(false);
    setCheck(null);
    setErr(null);
  }, [
    selected,
    info?.detail.project,
    info?.detail.location,
    info?.detail.keySource,
    info?.detail.keyLast4,
  ]);

  const shownError = (cause: unknown) => {
    const message = (cause as Error).message;
    const key = errorKey(message);
    setErr(key ? t(key) : message);
  };

  const toggleProvider = async (provider: ProviderInfo) => {
    if (locked || (provider.enabled && enabled.length === 1)) return;
    setErr(null);
    try {
      const next = await api.setProviderEnabled(provider.id, !provider.enabled);
      await reload(next.providers);
      onSaved();
    } catch (cause) {
      shownError(cause);
    }
  };

  const save = async () => {
    if (!info || locked) return;
    setSaving(true);
    setErr(null);
    try {
      if (selected === "vertex") {
        await api.setVertex(project.trim(), location.trim() || "global");
      } else {
        const next = await api.setGeminiKey(keyInput.trim());
        await reload(next.providers);
      }
      const latest = await api.getProviders();
      await reload(latest.providers);
      onSaved();
      setKeyInput("");
      setReplacingKey(false);
    } catch (cause) {
      shownError(cause);
    } finally {
      setSaving(false);
    }
  };

  const removeKey = async () => {
    const ok = await askConfirm({
      title: t("gemini_remove_title"),
      message: t("gemini_remove_confirm"),
      confirmLabel: t("gemini_key_remove"),
      danger: true,
    });
    if (!ok) return;
    setSaving(true);
    setErr(null);
    try {
      const next = await api.deleteGeminiKey();
      await reload(next.providers);
      onSaved();
    } catch (cause) {
      shownError(cause);
    } finally {
      setSaving(false);
    }
  };

  const runCheck = async () => {
    if (!info || locked) return;
    setChecking(true);
    setErr(null);
    setCheck(null);
    try {
      setCheck(await api.checkProvider(info.id));
    } catch (cause) {
      shownError(cause);
    } finally {
      setChecking(false);
    }
  };

  if (loading && providers.length === 0) {
    return <div className="settings-body muted">{t("loading")}</div>;
  }

  const source = detail?.keySource ?? null;
  const keyStorage = detail?.keyStorage;
  const last4 = detail?.keyLast4;
  const showKeyInput =
    selected === "gemini" &&
    keyStorage !== "env" &&
    keyStorage !== "env_only" &&
    (!source || replacingKey);

  // Unsaved edits: Save needs some, and Check waits until they're saved
  // (it tests the stored settings, not the fields).
  const dirty =
    selected === "vertex"
      ? project.trim() !== (detail?.project ?? "") ||
        (location.trim() || "global") !== (detail?.location || "global")
      : !!keyInput.trim();

  const canSave =
    !locked &&
    !saving &&
    !!info &&
    dirty &&
    (selected === "vertex"
      ? !!project.trim()
      : keyStorage !== "env" &&
        keyStorage !== "env_only" &&
        (!source || replacingKey) &&
        !!keyInput.trim());

  const expectedMissing =
    check?.expected?.filter((model) => !model.found).map((model) => model.wireId) ?? [];

  return (
    <div className={`settings-body providers-settings${isCloud ? " cloud" : ""}`}>
      {isCloud && (
        <div className="cloud-limits-block">
          <div className="settings-group">
            <h4>{t("cloud_limits_title")}</h4>
            {limitsLoading && !limits ? (
              <div className="settings-status" role="status">
                <span className="spinner" />
                {t("loading")}
              </div>
            ) : limits ? (
              <div className="rm-rows">
                <div className="rm-row cloud-row">
                  <Icon name="gauge" size="sm" />
                  <div className="rm-row-text">
                    <b>{t("cloud_limits_daily_t")}</b>
                    <span>
                      {t("cloud_limits_daily_b", {
                        used: limits.used_today,
                        limit: limits.daily_limit,
                        reset: formatResetTime(limits.resets_at),
                      })}
                    </span>
                  </div>
                  {canEditLimits ? (
                    <div className="settings-stepper">
                      <IconButton
                        icon="remove"
                        label={t("cloud_limits_fewer")}
                        disabled={limitSaving || limits.daily_limit <= 1}
                        onClick={() => void saveDailyLimit(limits.daily_limit - 1)}
                      />
                      <input
                        type="number"
                        min={1}
                        max={1000}
                        aria-label={t("cloud_limits_daily_t")}
                        value={limitInput}
                        disabled={limitSaving}
                        onChange={(e) => setLimitInput(e.target.value)}
                        onBlur={() => {
                          const v = Number(limitInput);
                          if (Number.isFinite(v)) void saveDailyLimit(v);
                          else setLimitInput(String(limits.daily_limit));
                        }}
                        onKeyDown={(e) => {
                          if (e.key === "Enter") {
                            e.preventDefault();
                            const v = Number(limitInput);
                            if (Number.isFinite(v)) void saveDailyLimit(v);
                          }
                        }}
                      />
                      <IconButton
                        icon="add"
                        label={t("cloud_limits_more")}
                        disabled={limitSaving || limits.daily_limit >= 1000}
                        onClick={() => void saveDailyLimit(limits.daily_limit + 1)}
                      />
                    </div>
                  ) : (
                    <span className="cloud-row-value">{limits.daily_limit}</span>
                  )}
                </div>

                <div className="rm-row cloud-row">
                  <Icon name="series" size="sm" />
                  <div className="rm-row-text">
                    <b>{t("cloud_limits_conc_t")}</b>
                    <span>
                      {t("cloud_limits_conc_b", {
                        running: limits.running,
                        waiting: limits.waiting,
                      })}
                    </span>
                  </div>
                  <span className="cloud-row-value">{limits.concurrency}</span>
                </div>
              </div>
            ) : null}

            {limitsError && (
              <div className="notice error small">{limitsError}</div>
            )}

            <div className="rm-callout info">
              <Icon name="info" size="sm" />
              <span>{t("cloud_limits_queue_note")}</span>
            </div>

            {!canEditLimits && (
              <div className="rm-callout lock">
                <Icon name="lock" size="sm" />
                <span>{t("cloud_limits_token_readonly")}</span>
              </div>
            )}

            {anyReady === false && (
              <div className="rm-callout lock">
                <Icon name="info" size="sm" />
                <span>{t("cloud_no_credentials_settings")}</span>
              </div>
            )}
          </div>
        </div>
      )}

      {locked && (
        <div className="rm-callout lock">
          <Icon name="lock" size="sm" />
          <span>{t("providers_lan_lock")}</span>
        </div>
      )}

      <div className="providers-layout">
        <aside className="providers-list">
          {providers.map((provider) => {
            const status = statusOf(provider);
            const lastOn = provider.enabled && enabled.length === 1;
            return (
              <div
                key={provider.id}
                className={`provider-row${selected === provider.id ? " selected" : ""}`}
              >
                <button
                  type="button"
                  className="provider-row-select"
                  aria-pressed={selected === provider.id}
                  onClick={() => setSelected(provider.id)}
                >
                  <span className="provider-row-icon">
                    <Icon name={provider.id === "vertex" ? "cloud" : "key"} size="sm" />
                  </span>
                  <span className="provider-row-copy">
                    <span className="provider-row-name">{provider.label}</span>
                    <span className={`provider-row-status ${status}`}>
                      <span className="provider-status-dot" />
                      {statusLabel(t, status)}
                    </span>
                  </span>
                </button>
                <button
                  type="button"
                  role="switch"
                  className={`provider-switch${provider.enabled ? " on" : ""}`}
                  aria-checked={provider.enabled}
                  aria-label={t("provider_use", { provider: provider.label })}
                  title={lastOn ? t("provider_keep_one") : undefined}
                  disabled={locked || lastOn}
                  onClick={() => void toggleProvider(provider)}
                >
                  <span />
                </button>
              </div>
            );
          })}
          <p className="providers-list-note">{t("providers_off_note")}</p>
        </aside>

        {info && (
          <section className="provider-detail">
            <header className="provider-detail-head">
              <div>
                <h4>{info.label}</h4>
                <p>
                  {info.id === "vertex"
                    ? t("provider_vertex_subtitle")
                    : t("provider_gemini_subtitle")}
                </p>
              </div>
              <span className={`provider-pill ${statusOf(info)}`}>
                <span className="provider-status-dot" />
                {statusLabel(t, statusOf(info))}
              </span>
            </header>

            {!info.enabled && (
              <div className="provider-off-note">{t("provider_off_banner")}</div>
            )}

            {info.id === "vertex" ? (
              <div className="provider-fields">
                <div className="settings-vertex-grid">
                  <div>
                    <label htmlFor="settings-project">{t("settings_project")}</label>
                    <input
                      id="settings-project"
                      value={project}
                      placeholder="my-gcp-project-id"
                      readOnly={locked}
                      onChange={(e) => setProject(e.target.value)}
                    />
                  </div>
                  <div>
                    <label htmlFor="settings-location">{t("settings_location")}</label>
                    <input
                      id="settings-location"
                      value={location}
                      placeholder="global"
                      readOnly={locked}
                      onChange={(e) => setLocation(e.target.value)}
                    />
                  </div>
                </div>
                {isCloud ? (
                  <div className="settings-callout">{t("cloud_vertex_env_note")}</div>
                ) : statusOf(info) === "ready" ? (
                  <details className="settings-disclosure">
                    <summary>{t("settings_adc_setup")}</summary>
                    <div className="settings-callout">{t("settings_adc_hint")}</div>
                  </details>
                ) : (
                  <div className="settings-callout">{t("settings_adc_hint")}</div>
                )}
              </div>
            ) : (
              <div className="provider-fields">
                <div className="provider-key-field">
                  {showKeyInput ? (
                    <label htmlFor="settings-gemini-key" className="provider-field-label">
                      {t("gemini_api_key")}
                    </label>
                  ) : (
                    <span className="provider-field-label">{t("gemini_api_key")}</span>
                  )}
                  {source === "env" ? (
                    <div className="provider-key-env">
                      <Icon name="check" size="sm" />
                      {t("gemini_key_set_by_env")}
                    </div>
                  ) : keyStorage === "env_only" ? (
                    <div className="provider-key-env provider-key-locked">
                      <Icon name="lock" size="sm" />
                      {isCloud ? t("cloud_gemini_key_env_note") : t("gemini_key_env_only_note")}
                    </div>
                  ) : source === "saved" && !replacingKey ? (
                    <div className="provider-key-saved">
                      <Icon name="check" size="sm" />
                      <span>
                        {last4
                          ? t("gemini_key_saved", { last4 })
                          : t("gemini_key_saved_plain")}
                      </span>
                      {!locked && (
                        <>
                          <Button size="sm" onClick={() => setReplacingKey(true)}>
                            {t("gemini_key_replace")}
                          </Button>
                          <Button
                            size="sm"
                            variant="ghost"
                            className="provider-key-remove"
                            disabled={saving}
                            onClick={() => void removeKey()}
                          >
                            {t("gemini_key_remove")}
                          </Button>
                        </>
                      )}
                    </div>
                  ) : (
                    <input
                      id="settings-gemini-key"
                      type="password"
                      value={keyInput}
                      placeholder={t("gemini_key_placeholder")}
                      autoFocus={replacingKey}
                      readOnly={locked || keyStorage === "env_only"}
                      autoComplete="off"
                      spellCheck={false}
                      onChange={(e) => setKeyInput(e.target.value)}
                    />
                  )}
                  {showKeyInput && replacingKey && (
                    <button
                      type="button"
                      className="link-btn provider-key-cancel"
                      onClick={() => {
                        setReplacingKey(false);
                        setKeyInput("");
                      }}
                    >
                      {t("cancel")}
                    </button>
                  )}
                </div>
                {keyStorage === "memory" && (
                  <div className="settings-callout">{t("gemini_key_memory_note")}</div>
                )}
                <div className="settings-callout">
                  {keyStorage === "file" && <>{t("gemini_storage_file")} </>}
                  {t("gemini_jpg_note")}
                </div>
              </div>
            )}

            {err && <div className="notice error small">{err}</div>}

            {!locked && (
              <footer className="provider-detail-actions">
                <div className="provider-check-result" aria-live="polite">
                  {dirty && !check && (
                    <span className="muted">{t("provider_check_saved_note")}</span>
                  )}
                  {check && (
                    <span
                      className={
                        check.ok && expectedMissing.length === 0 ? "ok" : "warn"
                      }
                    >
                      <Icon
                        name={check.ok && expectedMissing.length === 0 ? "check" : "warning"}
                        size="sm"
                      />
                      {expectedMissing.length > 0
                        ? t("provider_check_missing", {
                            models: expectedMissing.join(", "),
                          })
                        : check.ok
                          ? t("provider_check_ok")
                          : t("provider_check_failed", { message: check.message })}
                    </span>
                  )}
                </div>
                <Button
                  disabled={checking || dirty}
                  title={dirty ? t("provider_check_saved_note") : undefined}
                  onClick={() => void runCheck()}
                >
                  {checking ? t("checking_connection") : t("check_connection")}
                </Button>
                <Button
                  variant="primary"
                  disabled={!canSave}
                  onClick={() => void save()}
                >
                  {saving ? t("saving") : t("save")}
                </Button>
              </footer>
            )}
          </section>
        )}
      </div>
    </div>
  );
}
