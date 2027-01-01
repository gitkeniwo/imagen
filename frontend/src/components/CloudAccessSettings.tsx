import { type FormEvent, useCallback, useEffect, useRef, useState } from "react";
import {
  ApiError,
  cloudAuthApi,
  type CloudAccessInfo,
  type CloudPasskey,
  type CloudSessionItem,
  type CloudTokenItem,
  type CreatedCloudToken,
} from "../api";
import { copyText } from "../clipboard";
import { useI18n } from "../i18n";
import { useRemote } from "../remote";
import {
  createPasskeyCredential,
  isUserCancelError,
  isWebAuthnSupported,
  type WebAuthnCreationOptionsJSON,
} from "../webauthn";
import { useConfirm } from "./ConfirmDialog";
import { useToast } from "./Toast";
import { Button } from "./ui/Button";
import Icon, { type IconName } from "./ui/Icon";

const OPTIONS_MAX_AGE_MS = 240_000;

function defaultPasskeyName(): string {
  const ua = navigator.userAgent;
  const ipad = /iPad/.test(ua) || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1);
  if (ipad) return "iPad";
  if (/iPhone/.test(ua)) return "iPhone";
  if (/Android/.test(ua)) return "Android";
  if (/Macintosh/.test(ua)) return "Mac";
  if (/Windows/.test(ua)) return "Windows PC";
  return "Passkey";
}

function formatDate(iso: string | null | undefined): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

function formatRelative(t: ReturnType<typeof useI18n>["t"], iso: string | null | undefined): string {
  if (!iso) return "";
  const ms = Date.now() - new Date(iso).getTime();
  if (!Number.isFinite(ms)) return "";
  const mins = Math.max(0, Math.floor(ms / 60_000));
  if (mins < 2) return t("remote_seen_now");
  if (mins < 60) return t("remote_seen_min", { n: mins });
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return t("remote_seen_h", { n: hrs });
  const days = Math.floor(hrs / 24);
  if (days === 1) return t("when_yesterday");
  if (days < 7) return t("remote_seen_d", { n: days });
  return formatDate(iso);
}

function passkeyIcon(pk: CloudPasskey): IconName {
  if (pk.transports?.includes("internal") || pk.transports?.includes("hybrid")) {
    return "fingerprint";
  }
  if (pk.transports && pk.transports.length > 0) {
    return "key";
  }
  return "fingerprint";
}

function sessionIcon(name: string | null): IconName {
  const n = (name ?? "").toLowerCase();
  if (n.includes("iphone") || n.includes("ios") || n.includes("android")) return "phone";
  if (n.includes("ipad")) return "tablet";
  return "laptop";
}

function tokenIcon(name: string): IconName {
  const n = name.toLowerCase();
  if (n.includes("script") || n.includes("cli") || n.includes("backup") || n.includes("ci")) {
    return "terminal";
  }
  return "laptop";
}

function formatRecoveryLines(code: string): string[] {
  const groups = code.split("-");
  if (groups.length === 6) {
    return [groups.slice(0, 3).join("-"), groups.slice(3).join("-")];
  }
  return [code];
}

interface PrefetchedRegOptions {
  challenge_id: string;
  options: WebAuthnCreationOptionsJSON;
  fetchedAt: number;
}

export default function CloudAccessSettings() {
  const { t } = useI18n();
  const { session, signOut } = useRemote();
  const askConfirm = useConfirm();
  const toast = useToast();
  const webauthnOk = isWebAuthnSupported();

  const [access, setAccess] = useState<CloudAccessInfo | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);

  // Add passkey modal
  const [addOpen, setAddOpen] = useState(false);
  const [addName, setAddName] = useState("");
  const [addBusy, setAddBusy] = useState(false);
  const [addError, setAddError] = useState<string | null>(null);
  const regOptionsRef = useRef<PrefetchedRegOptions | null>(null);
  const regInFlightRef = useRef<Promise<PrefetchedRegOptions | null> | null>(null);

  // Rename passkey modal
  const [renaming, setRenaming] = useState<CloudPasskey | null>(null);
  const [renameText, setRenameText] = useState("");
  const [renameBusy, setRenameBusy] = useState(false);

  // One-time recovery reveal modal
  const [revealedRecovery, setRevealedRecovery] = useState<string | null>(null);

  // New token modal & one-time reveal
  const [newTokenOpen, setNewTokenOpen] = useState(false);
  const [tokenName, setTokenName] = useState("");
  const [tokenExpires, setTokenExpires] = useState<"never" | "90" | "365">("never");
  const [tokenBusy, setTokenBusy] = useState(false);
  const [tokenError, setTokenError] = useState<string | null>(null);
  const [createdToken, setCreatedToken] = useState<CreatedCloudToken | null>(null);

  const isRecovery = session?.auth?.type === "recovery";
  const publicUrl = session?.public_url ?? "";

  const loadAccess = useCallback(async () => {
    setLoadError(null);
    try {
      setAccess(await cloudAuthApi.getAccess());
    } catch (err) {
      setLoadError((err as Error).message || "Failed to load");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadAccess();
  }, [loadAccess]);

  const prefetchRegOptions = useCallback(async (): Promise<PrefetchedRegOptions | null> => {
    if (!webauthnOk) return null;
    if (regInFlightRef.current) return regInFlightRef.current;
    const promise = (async () => {
      try {
        const res = await cloudAuthApi.registerOptions();
        const entry: PrefetchedRegOptions = {
          challenge_id: res.challenge_id,
          options: res.options,
          fetchedAt: Date.now(),
        };
        regOptionsRef.current = entry;
        return entry;
      } catch {
        regOptionsRef.current = null;
        return null;
      } finally {
        regInFlightRef.current = null;
      }
    })();
    regInFlightRef.current = promise;
    return promise;
  }, [webauthnOk]);

  const anySubModal = addOpen || !!renaming || !!revealedRecovery || newTokenOpen || !!createdToken;
  useEffect(() => {
    if (!anySubModal) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      e.preventDefault();
      e.stopPropagation();
      if (createdToken) {
        setCreatedToken(null);
      } else if (newTokenOpen && !tokenBusy) {
        setNewTokenOpen(false);
      } else if (revealedRecovery) {
        setRevealedRecovery(null);
      } else if (renaming && !renameBusy) {
        setRenaming(null);
      } else if (addOpen && !addBusy) {
        setAddOpen(false);
      }
    };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [anySubModal, addOpen, addBusy, renaming, renameBusy, revealedRecovery, newTokenOpen, tokenBusy, createdToken]);

  const copy = async (text: string) => {
    toast((await copyText(text)) ? t("copied") : t("copy_failed"), "info");
  };

  const openAddPasskey = () => {
    setAddName(defaultPasskeyName());
    setAddError(null);
    setAddOpen(true);
    regOptionsRef.current = null;
    void prefetchRegOptions();
  };

  const submitAddPasskey = async (e: FormEvent) => {
    e.preventDefault();
    if (addBusy || !webauthnOk) return;
    setAddError(null);

    const cached = regOptionsRef.current;
    const fresh =
      cached && Date.now() - cached.fetchedAt < OPTIONS_MAX_AGE_MS ? cached : null;
    regOptionsRef.current = null;

    setAddBusy(true);
    try {
      let opts = fresh;
      if (!opts) {
        opts = await prefetchRegOptions();
        if (!opts) {
          setAddError(t("cloud_signin_network"));
          return;
        }
        regOptionsRef.current = null;
      }
      const credential = await createPasskeyCredential(opts.options);
      await cloudAuthApi.registerVerify(
        opts.challenge_id,
        credential,
        addName.trim() || defaultPasskeyName(),
      );
      setAddOpen(false);
      toast(t("cloud_passkey_added"), "success");
      await loadAccess();
    } catch (err) {
      if (isUserCancelError(err)) {
        void prefetchRegOptions();
        return;
      }
      if (err instanceof ApiError && err.detail === "passkey_already_exists") {
        setAddError(t("cloud_passkey_duplicate"));
      } else {
        setAddError(t("cloud_passkey_register_error"));
      }
      void prefetchRegOptions();
    } finally {
      setAddBusy(false);
    }
  };

  const submitRenamePasskey = async (e: FormEvent) => {
    e.preventDefault();
    if (!renaming || renameBusy) return;
    const cleaned = renameText.trim();
    if (!cleaned) return;
    setRenameBusy(true);
    try {
      await cloudAuthApi.renamePasskey(renaming.id, cleaned);
      setRenaming(null);
      await loadAccess();
    } catch (err) {
      toast(t("cloud_access_action_error", { msg: (err as Error).message }), "error");
    } finally {
      setRenameBusy(false);
    }
  };

  const removePasskey = async (pk: CloudPasskey) => {
    if (!access || access.passkeys.length <= 1) return;
    const ok = await askConfirm({
      title: t("cloud_passkey_remove_t", { name: pk.name }),
      message: t("cloud_passkey_remove_b"),
      confirmLabel: t("cloud_passkey_remove"),
      danger: true,
    });
    if (!ok) return;
    try {
      await cloudAuthApi.deletePasskey(pk.id);
      await loadAccess();
    } catch (err) {
      toast(t("cloud_access_action_error", { msg: (err as Error).message }), "error");
      void loadAccess();
    }
  };

  const regenerateRecovery = async () => {
    const ok = await askConfirm({
      title: t("cloud_recovery_regen_t"),
      message: t("cloud_recovery_regen_b"),
      confirmLabel: t("cloud_recovery_regen_ok"),
      danger: true,
    });
    if (!ok) return;
    try {
      const res = await cloudAuthApi.regenerateRecovery();
      setRevealedRecovery(res.code);
      await loadAccess();
    } catch (err) {
      toast(t("cloud_access_action_error", { msg: (err as Error).message }), "error");
    }
  };

  const revokeSession = async (s: CloudSessionItem) => {
    if (s.is_current) {
      const ok = await askConfirm({
        title: t("cloud_session_signout_this_t"),
        message: t("cloud_session_signout_this_b"),
        confirmLabel: t("remote_sign_out"),
      });
      if (!ok) return;
      await signOut();
      return;
    }
    try {
      await cloudAuthApi.revokeSession(s.id);
      await loadAccess();
    } catch (err) {
      toast(t("cloud_access_action_error", { msg: (err as Error).message }), "error");
    }
  };

  const revokeOtherSessions = async () => {
    try {
      await cloudAuthApi.revokeOtherSessions();
      await loadAccess();
    } catch (err) {
      toast(t("cloud_access_action_error", { msg: (err as Error).message }), "error");
    }
  };

  const openNewToken = () => {
    setTokenName("");
    setTokenExpires("never");
    setTokenError(null);
    setNewTokenOpen(true);
  };

  const submitNewToken = async (e: FormEvent) => {
    e.preventDefault();
    const cleaned = tokenName.trim();
    if (!cleaned || tokenBusy) return;
    setTokenBusy(true);
    setTokenError(null);
    const days = tokenExpires === "90" ? 90 : tokenExpires === "365" ? 365 : null;
    try {
      const created = await cloudAuthApi.createToken(cleaned, days);
      setNewTokenOpen(false);
      setCreatedToken(created);
      await loadAccess();
    } catch (err) {
      setTokenError((err as Error).message);
    } finally {
      setTokenBusy(false);
    }
  };

  const revokeToken = async (tk: CloudTokenItem) => {
    const ok = await askConfirm({
      title: t("cloud_token_revoke_t", { name: tk.name }),
      message: t("cloud_token_revoke_b"),
      confirmLabel: t("cloud_token_revoke"),
      danger: true,
    });
    if (!ok) return;
    try {
      await cloudAuthApi.revokeToken(tk.id);
      await loadAccess();
    } catch (err) {
      toast(t("cloud_access_action_error", { msg: (err as Error).message }), "error");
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

  if (loadError || !access) {
    return (
      <div className="settings-body">
        <div className="rm-callout warn">
          <Icon name="warning" size="sm" />
          <span>{loadError || t("cloud_signin_network")}</span>
        </div>
        <div className="settings-actions">
          <Button onClick={() => void loadAccess()}>{t("remote_retry")}</Button>
        </div>
      </div>
    );
  }

  const onlyOnePasskey = access.passkeys.length <= 1;
  const otherSessionsCount = access.sessions.filter((s) => !s.is_current).length;

  const passkeySubtitle = (pk: CloudPasskey) => {
    const parts: string[] = [];
    if (pk.backed_up) parts.push(t("cloud_passkey_synced"));
    parts.push(t("cloud_added_on", { date: formatDate(pk.created_at) }));
    parts.push(
      pk.last_used_at
        ? t("cloud_used_rel", { rel: formatRelative(t, pk.last_used_at) })
        : t("cloud_never_used"),
    );
    return parts.join(" · ");
  };

  const sessionSubtitle = (s: CloudSessionItem) => {
    const signed = t("cloud_signed_in_on", { date: formatDate(s.created_at) });
    if (s.is_current) {
      return `${t("cloud_this_browser")} · ${signed}`;
    }
    const active = s.last_seen_at
      ? t("cloud_active_rel", { rel: formatRelative(t, s.last_seen_at) })
      : t("remote_active");
    return `${active} · ${signed}`;
  };

  const tokenSubtitle = (tk: CloudTokenItem) => {
    const parts = [
      `img_…${tk.last4}`,
      t("cloud_created_on", { date: formatDate(tk.created_at) }),
      tk.expires_at
        ? t("cloud_expires_on", { date: formatDate(tk.expires_at) })
        : t("cloud_never_expires"),
      tk.last_used_at
        ? t("cloud_last_used_rel", { rel: formatRelative(t, tk.last_used_at) })
        : t("cloud_never_used"),
    ];
    return parts.join(" · ");
  };

  return (
    <div className="settings-body">
      <div className="rm-card">
        <span className="rm-card-icon">
          <Icon name="shield" />
        </span>
        <div className="rm-card-text">
          <span className="rm-card-title">
            {t("cloud_access_title")}
            <span className="rm-chip ok">
              <span className="rm-dot" />
              {t("cloud_access_protected")}
            </span>
          </span>
          <span className="muted small">{t("cloud_access_desc")}</span>
        </div>
      </div>

      {isRecovery && (
        <div className="rm-callout warn" role="status">
          <Icon name="warning" size="sm" />
          <div className="cloud-recovery-banner">
            <b>{t("cloud_recovery_banner_t")}</b>
            <span>{t("cloud_recovery_banner_b")}</span>
          </div>
        </div>
      )}

      {publicUrl && (
        <div className="settings-group">
          <h4>{t("cloud_address")}</h4>
          <div className="rm-rows">
            <div className="rm-row">
              <Icon name="globe" size="sm" />
              <div className="rm-row-text">
                <span className="rm-mono">{publicUrl}</span>
                <span>{t("cloud_address_hint")}</span>
              </div>
              <Button size="sm" icon="copy" onClick={() => void copy(publicUrl)}>
                {t("remote_copy")}
              </Button>
            </div>
          </div>
        </div>
      )}

      <div className="settings-group rm-group">
        <h4>
          {t("cloud_passkeys")}
          <Button
            size="sm"
            variant="link"
            disabled={!webauthnOk}
            title={!webauthnOk ? t("cloud_webauthn_unsupported") : undefined}
            onClick={openAddPasskey}
          >
            {t("cloud_add_passkey")}
          </Button>
        </h4>
        <div className="rm-rows">
          {access.passkeys.map((pk) => (
            <div key={pk.id} className="rm-row cloud-row">
              <Icon name={passkeyIcon(pk)} size="sm" />
              <div className="rm-row-text">
                <span className="cloud-row-title">
                  <b>{pk.name}</b>
                  {pk.backed_up && (
                    <span className="rm-chip neutral">{t("cloud_passkey_synced")}</span>
                  )}
                </span>
                <span>{passkeySubtitle(pk)}</span>
              </div>
              <div className="cloud-row-actions">
                <Button
                  size="sm"
                  onClick={() => {
                    setRenaming(pk);
                    setRenameText(pk.name);
                  }}
                >
                  {t("login_rename")}
                </Button>
                <Button
                  size="sm"
                  disabled={onlyOnePasskey}
                  title={onlyOnePasskey ? t("cloud_last_passkey_hint") : undefined}
                  onClick={() => void removePasskey(pk)}
                >
                  {t("cloud_passkey_remove")}
                </Button>
              </div>
            </div>
          ))}
          <div className="rm-row cloud-row">
            <Icon name="lock" size="sm" />
            <div className="rm-row-text">
              <b>{t("cloud_recovery_code")}</b>
              <span>
                {access.recovery_configured
                  ? t("cloud_recovery_configured")
                  : t("cloud_recovery_missing")}
              </span>
            </div>
            <Button size="sm" onClick={() => void regenerateRecovery()}>
              {t("cloud_recovery_new_btn")}
            </Button>
          </div>
        </div>
        {onlyOnePasskey && (
          <p className="muted small m-0 settings-note">{t("cloud_last_passkey_hint")}</p>
        )}
      </div>

      <div className="settings-group rm-group">
        <h4>
          {t("cloud_browsers")}
          {otherSessionsCount > 0 && (
            <Button
              size="sm"
              variant="link"
              className="rm-danger"
              onClick={() => void revokeOtherSessions()}
            >
              {t("cloud_sign_out_others")}
            </Button>
          )}
        </h4>
        <div className="rm-rows">
          {access.sessions.map((s) => (
            <div key={s.id} className="rm-row cloud-row">
              <Icon name={sessionIcon(s.name)} size="sm" />
              <div className="rm-row-text">
                <span className="cloud-row-title">
                  <b>{s.name || t("cloud_browser_fallback")}</b>
                  {s.kind === "recovery" && (
                    <span className="rm-chip warn">{t("cloud_session_recovery_badge")}</span>
                  )}
                </span>
                <span>{sessionSubtitle(s)}</span>
              </div>
              <div className="cloud-row-actions">
                {s.is_current && (
                  <span className="rm-chip neutral">{t("cloud_this_browser")}</span>
                )}
                <Button size="sm" onClick={() => void revokeSession(s)}>
                  {t("remote_sign_out")}
                </Button>
              </div>
            </div>
          ))}
        </div>
      </div>

      <div className="settings-group rm-group">
        <h4>
          {t("cloud_tokens")}
          <Button
            size="sm"
            variant="link"
            disabled={isRecovery}
            title={isRecovery ? t("cloud_tokens_recovery_note") : undefined}
            onClick={openNewToken}
          >
            {t("cloud_new_token")}
          </Button>
        </h4>
        {isRecovery && (
          <div className="rm-callout lock">
            <Icon name="lock" size="sm" />
            <span>{t("cloud_tokens_recovery_note")}</span>
          </div>
        )}
        <div className="rm-rows">
          {access.tokens.length === 0 ? (
            <div className="rm-row">
              <span className="muted small">{t("cloud_tokens_empty")}</span>
            </div>
          ) : (
            access.tokens.map((tk) => (
              <div key={tk.id} className="rm-row cloud-row">
                <Icon name={tokenIcon(tk.name)} size="sm" />
                <div className="rm-row-text">
                  <b>{tk.name}</b>
                  <span>{tokenSubtitle(tk)}</span>
                </div>
                <Button
                  size="sm"
                  disabled={isRecovery}
                  title={isRecovery ? t("cloud_tokens_recovery_note") : undefined}
                  onClick={() => void revokeToken(tk)}
                >
                  {t("cloud_token_revoke")}
                </Button>
              </div>
            ))
          )}
        </div>
        <p className="muted small m-0 settings-note">{t("cloud_tokens_footer")}</p>
      </div>

      {addOpen && (
        <div
          className="overlay"
          role="dialog"
          aria-modal="true"
          aria-label={t("cloud_add_passkey")}
          onClick={() => {
            if (!addBusy) setAddOpen(false);
          }}
        >
          <form
            className="modal cloud-dialog"
            onSubmit={submitAddPasskey}
            onClick={(e) => e.stopPropagation()}
          >
            <h3 className="mt-0">{t("cloud_add_passkey")}</h3>
            <p className="muted small m-0">{t("cloud_add_passkey_desc")}</p>
            <div>
              <label className="cloud-field-lbl" htmlFor="new-passkey-name">
                {t("cloud_passkey_name_label")}
              </label>
              <input
                id="new-passkey-name"
                className="cloud-field"
                value={addName}
                maxLength={80}
                autoFocus
                disabled={addBusy}
                onChange={(e) => setAddName(e.target.value)}
              />
            </div>
            {addError && (
              <div className="rm-login-msg err" role="alert">
                <Icon name="warning" size="sm" />
                <span>{addError}</span>
              </div>
            )}
            <div className="modal-actions">
              <Button disabled={addBusy} onClick={() => setAddOpen(false)}>
                {t("cancel")}
              </Button>
              <Button type="submit" variant="primary" disabled={addBusy || !webauthnOk}>
                {addBusy ? t("cloud_passkey_adding") : t("cloud_add_passkey")}
              </Button>
            </div>
          </form>
        </div>
      )}

      {renaming && (
        <div
          className="overlay"
          role="dialog"
          aria-modal="true"
          aria-label={t("cloud_rename_passkey_t")}
          onClick={() => {
            if (!renameBusy) setRenaming(null);
          }}
        >
          <form
            className="modal cloud-dialog"
            onSubmit={submitRenamePasskey}
            onClick={(e) => e.stopPropagation()}
          >
            <h3 className="mt-0">{t("cloud_rename_passkey_t")}</h3>
            <div>
              <label className="cloud-field-lbl" htmlFor="rename-passkey-input">
                {t("cloud_passkey_name_label")}
              </label>
              <input
                id="rename-passkey-input"
                className="cloud-field"
                value={renameText}
                maxLength={80}
                autoFocus
                disabled={renameBusy}
                onChange={(e) => setRenameText(e.target.value)}
              />
            </div>
            <div className="modal-actions">
              <Button disabled={renameBusy} onClick={() => setRenaming(null)}>
                {t("cancel")}
              </Button>
              <Button type="submit" variant="primary" disabled={renameBusy || !renameText.trim()}>
                {t("save")}
              </Button>
            </div>
          </form>
        </div>
      )}

      {revealedRecovery && (
        <div
          className="overlay"
          role="dialog"
          aria-modal="true"
          aria-label={t("cloud_recovery_reveal_t")}
          onClick={() => setRevealedRecovery(null)}
        >
          <div className="modal cloud-dialog" onClick={(e) => e.stopPropagation()}>
            <h3 className="mt-0">{t("cloud_recovery_reveal_t")}</h3>
            <p className="muted small m-0">{t("cloud_recovery_reveal_b")}</p>
            <div className="rm-codebox cloud-codebox">
              <span className="cloud-code-lines">
                {formatRecoveryLines(revealedRecovery).map((line, idx) => (
                  <span key={idx}>{line}</span>
                ))}
              </span>
              <Button size="sm" icon="copy" onClick={() => void copy(revealedRecovery)}>
                {t("remote_copy")}
              </Button>
            </div>
            <div className="rm-callout warn">
              <Icon name="warning" size="sm" />
              <span>{t("cloud_once_warning")}</span>
            </div>
            <div className="modal-actions">
              <Button variant="primary" onClick={() => setRevealedRecovery(null)}>
                {t("cloud_done")}
              </Button>
            </div>
          </div>
        </div>
      )}

      {newTokenOpen && (
        <div
          className="overlay"
          role="dialog"
          aria-modal="true"
          aria-label={t("cloud_token_new_t")}
          onClick={() => {
            if (!tokenBusy) setNewTokenOpen(false);
          }}
        >
          <form
            className="modal cloud-dialog"
            onSubmit={submitNewToken}
            onClick={(e) => e.stopPropagation()}
          >
            <h3 className="mt-0">{t("cloud_token_new_t")}</h3>
            <p className="muted small m-0">{t("cloud_token_new_b")}</p>
            <div>
              <label className="cloud-field-lbl" htmlFor="new-token-name">
                {t("cloud_token_name")}
              </label>
              <input
                id="new-token-name"
                className="cloud-field"
                placeholder={t("cloud_token_name_placeholder")}
                value={tokenName}
                maxLength={80}
                autoFocus
                disabled={tokenBusy}
                onChange={(e) => setTokenName(e.target.value)}
              />
            </div>
            <div>
              <label className="cloud-field-lbl" htmlFor="new-token-expires">
                {t("cloud_token_expires")}
              </label>
              <select
                id="new-token-expires"
                className="cloud-field"
                value={tokenExpires}
                disabled={tokenBusy}
                onChange={(e) =>
                  setTokenExpires(e.target.value as "never" | "90" | "365")
                }
              >
                <option value="never">{t("cloud_token_exp_never")}</option>
                <option value="90">{t("cloud_token_exp_90")}</option>
                <option value="365">{t("cloud_token_exp_365")}</option>
              </select>
            </div>
            {tokenError && (
              <div className="rm-login-msg err" role="alert">
                <Icon name="warning" size="sm" />
                <span>{tokenError}</span>
              </div>
            )}
            <div className="modal-actions">
              <Button disabled={tokenBusy} onClick={() => setNewTokenOpen(false)}>
                {t("cancel")}
              </Button>
              <Button
                type="submit"
                variant="primary"
                disabled={tokenBusy || !tokenName.trim()}
              >
                {t("cloud_token_create")}
              </Button>
            </div>
          </form>
        </div>
      )}

      {createdToken && (
        <div
          className="overlay"
          role="dialog"
          aria-modal="true"
          aria-label={t("cloud_token_reveal_t")}
          onClick={() => setCreatedToken(null)}
        >
          <div className="modal cloud-dialog" onClick={(e) => e.stopPropagation()}>
            <h3 className="mt-0">{t("cloud_token_reveal_t")}</h3>
            <p className="muted small m-0">{t("cloud_token_reveal_b")}</p>
            <div className="cloud-token-box">
              <span className="cloud-token-value">{createdToken.token}</span>
              <Button size="sm" icon="copy" onClick={() => void copy(createdToken.token)}>
                {t("remote_copy")}
              </Button>
            </div>
            <div className="rm-callout lock">
              <Icon name="warning" size="sm" />
              <span>{t("cloud_token_reveal_warn")}</span>
            </div>
            <div className="modal-actions">
              <Button variant="primary" onClick={() => setCreatedToken(null)}>
                {t("cloud_done")}
              </Button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
