import { type FormEvent, useCallback, useEffect, useRef, useState } from "react";
import { ApiError, cloudAuthApi, type CloudPasskey } from "../api";
import { copyText } from "../clipboard";
import { useI18n } from "../i18n";
import { useToast } from "../components/Toast";
import Icon from "../components/ui/Icon";
import { Button, IconButton } from "../components/ui/Button";
import appIcon from "../assets/app-icon.png";
import {
  createPasskeyCredential,
  isUserCancelError,
  isWebAuthnSupported,
  type WebAuthnCreationOptionsJSON,
} from "../webauthn";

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

function mmss(secs: number) {
  return `${Math.floor(secs / 60)}:${String(secs % 60).padStart(2, "0")}`;
}

function extractRetryAfter(err: ApiError): number {
  const raw = (err.data as { retry_after?: unknown } | null)?.retry_after;
  const num = Number(raw);
  return Number.isFinite(num) && num > 0 ? Math.ceil(num) : 60;
}

function formatRecoveryLines(code: string): [string, string] | [string] {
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

export default function Setup() {
  const { t } = useI18n();
  const toast = useToast();
  const webauthnOk = isWebAuthnSupported();

  const [loading, setLoading] = useState(true);
  const [libraryName, setLibraryName] = useState("Imagen");
  const [step, setStep] = useState<1 | 2 | 3>(1);

  // Step 1: setup code
  const [setupCode, setSetupCode] = useState("");
  const [showCode, setShowCode] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [lockedUntil, setLockedUntil] = useState(0);
  const [now, setNow] = useState(Date.now());

  // Step 2: passkeys
  const [passkeys, setPasskeys] = useState<CloudPasskey[]>([]);
  const [passkeyName, setPasskeyName] = useState(defaultPasskeyName);
  const [addingPasskey, setAddingPasskey] = useState(false);
  const regOptionsRef = useRef<PrefetchedRegOptions | null>(null);
  const regInFlightRef = useRef<Promise<PrefetchedRegOptions | null> | null>(null);

  // Step 3: recovery code
  const [recoveryCode, setRecoveryCode] = useState("");
  const [savedChecked, setSavedChecked] = useState(false);
  const [copied, setCopied] = useState(false);

  const locked = lockedUntil > now;
  const secsLeft = Math.max(0, Math.ceil((lockedUntil - now) / 1000));

  useEffect(() => {
    if (!locked) return;
    const id = window.setInterval(() => setNow(Date.now()), 500);
    return () => window.clearInterval(id);
  }, [locked]);

  // Verify cloud mode & whether setup is still required; resume at step 2 if a
  // setup session cookie is already active (e.g. page reload mid-setup).
  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const state = await cloudAuthApi.state();
        if (cancelled) return;
        if (!state.setup_required) {
          location.replace("/");
          return;
        }
        setLibraryName(state.library_name || "Imagen");
        // Probe session state without triggering redirects (see api.ts /setup guard).
        const res = await fetch("/api/session", { cache: "no-store" });
        if (cancelled) return;
        if (res.ok) {
          location.replace("/");
          return;
        }
        if (res.status === 403) {
          const body = (await res.json().catch(() => null)) as { detail?: string } | null;
          if (body?.detail === "setup_required") {
            setStep(2);
          }
        }
      } catch {
        location.replace("/");
        return;
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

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

  useEffect(() => {
    if (step !== 2 || !webauthnOk) return;
    void prefetchRegOptions();
    const id = window.setInterval(() => {
      void prefetchRegOptions();
    }, OPTIONS_MAX_AGE_MS);
    return () => window.clearInterval(id);
  }, [step, webauthnOk, prefetchRegOptions]);

  const submitSetupCode = async (e: FormEvent) => {
    e.preventDefault();
    const trimmed = setupCode.trim();
    if (busy || locked || !trimmed) return;
    setBusy(true);
    setError(null);
    try {
      await cloudAuthApi.setupBegin(trimmed);
      setStep(2);
    } catch (err) {
      if (err instanceof ApiError) {
        if (err.status === 409 && err.detail === "setup_complete") {
          location.replace("/");
          return;
        }
        if (err.status === 429) {
          const retryAfter = extractRetryAfter(err);
          setNow(Date.now());
          setLockedUntil(Date.now() + retryAfter * 1000);
          return;
        }
        if (err.status === 401) {
          setError(t("cloud_setup_invalid_code"));
          return;
        }
      }
      setError(t("cloud_signin_network"));
    } finally {
      setBusy(false);
    }
  };

  const handleAddPasskey = async () => {
    if (addingPasskey || !webauthnOk) return;
    setError(null);

    const cached = regOptionsRef.current;
    const fresh =
      cached && Date.now() - cached.fetchedAt < OPTIONS_MAX_AGE_MS ? cached : null;
    regOptionsRef.current = null;

    setAddingPasskey(true);
    try {
      let opts = fresh;
      if (!opts) {
        opts = await prefetchRegOptions();
        if (!opts) {
          setError(t("cloud_signin_network"));
          return;
        }
        regOptionsRef.current = null;
      }
      const credential = await createPasskeyCredential(opts.options);
      const label = passkeyName.trim() || defaultPasskeyName();
      const created = await cloudAuthApi.registerVerify(
        opts.challenge_id,
        credential,
        label,
      );
      setPasskeys((prev) => [...prev, created]);
      setPasskeyName("");
      void prefetchRegOptions();
    } catch (err) {
      if (isUserCancelError(err)) {
        void prefetchRegOptions();
        return;
      }
      if (err instanceof ApiError) {
        if (err.detail === "passkey_already_exists") {
          setError(t("cloud_passkey_duplicate"));
        } else if (err.status === 401 || err.status === 403) {
          setError(t("cloud_setup_session_expired"));
        } else {
          setError(t("cloud_passkey_register_error"));
        }
      } else {
        setError(t("cloud_passkey_register_error"));
      }
      void prefetchRegOptions();
    } finally {
      setAddingPasskey(false);
    }
  };

  const advanceToRecovery = async () => {
    if (busy || passkeys.length === 0) return;
    setBusy(true);
    setError(null);
    try {
      const res = await cloudAuthApi.regenerateRecovery();
      setRecoveryCode(res.code);
      setSavedChecked(false);
      setCopied(false);
      setStep(3);
    } catch (err) {
      if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
        setError(t("cloud_setup_session_expired"));
      } else {
        setError(t("cloud_signin_network"));
      }
    } finally {
      setBusy(false);
    }
  };

  const copyRecovery = async () => {
    const ok = await copyText(recoveryCode);
    if (ok) {
      setCopied(true);
      toast(t("copied"), "info");
    } else {
      toast(t("copy_failed"), "error");
    }
  };

  const finishSetup = async () => {
    if (busy || !savedChecked) return;
    setBusy(true);
    setError(null);
    try {
      await cloudAuthApi.setupFinish(true);
      location.replace("/");
    } catch (err) {
      if (err instanceof ApiError && err.detail === "setup_complete") {
        location.replace("/");
        return;
      }
      setError(t("cloud_signin_network"));
      setBusy(false);
    }
  };

  if (loading) return null;

  const lines = formatRecoveryLines(recoveryCode);

  return (
    <div className="rm-login cloud-login">
      <div className="rm-login-card cloud-setup-card" role="main" aria-label={t("cloud_setup_aria")}>
        <div className="rm-login-brand">
          <img className="brand-icon" src={appIcon} alt="" />
          <b>Imagen</b>
          <span className="rm-chip neutral">
            <Icon name="cloud" size="sm" />
            {libraryName}
          </span>
        </div>

        <span className="cloud-step-label">{t("cloud_setup_step", { step, total: 3 })}</span>

        {step === 1 && (
          <form className="cloud-setup-form" onSubmit={submitSetupCode}>
            <div className="rm-login-head">
              <h1>{t("cloud_setup_s1_title")}</h1>
              <p className="muted small m-0">{t("cloud_setup_s1_sub")}</p>
            </div>

            <div>
              <label className="rm-lbl" htmlFor="setup-code">
                {t("cloud_setup_s1_label")}
              </label>
              <div className="cloud-input-wrap">
                <input
                  id="setup-code"
                  type={showCode ? "text" : "password"}
                  className="rm-name cloud-mono-input"
                  value={setupCode}
                  autoComplete="off"
                  autoCapitalize="off"
                  spellCheck={false}
                  autoFocus
                  disabled={busy || locked}
                  onChange={(e) => {
                    setError(null);
                    setSetupCode(e.target.value);
                  }}
                />
                <IconButton
                  icon={showCode ? "hide" : "show"}
                  label={showCode ? t("remote_hide") : t("remote_show")}
                  onClick={() => setShowCode((v) => !v)}
                />
              </div>
            </div>

            {error && (
              <div className="rm-login-msg err" role="alert">
                <Icon name="warning" size="sm" />
                <span>{error}</span>
              </div>
            )}
            {locked && (
              <div className="rm-login-msg warn" role="alert">
                <Icon name="lock" size="sm" />
                <span>{t("login_locked", { time: mmss(secsLeft) })}</span>
              </div>
            )}

            <div className="cloud-setup-foot">
              <Button
                type="submit"
                variant="primary"
                disabled={busy || locked || !setupCode.trim()}
              >
                {t("cloud_setup_continue")}
              </Button>
            </div>
          </form>
        )}

        {step === 2 && (
          <div className="cloud-setup-form">
            <div className="rm-login-head">
              <h1>{t("cloud_setup_s2_title")}</h1>
              <p className="muted small m-0">{t("cloud_setup_s2_sub")}</p>
            </div>

            {!webauthnOk && (
              <div className="rm-login-msg warn" role="alert">
                <Icon name="warning" size="sm" />
                <span>{t("cloud_webauthn_unsupported")}</span>
              </div>
            )}

            <div>
              <label className="rm-lbl" htmlFor="setup-passkey-name">
                {t("cloud_passkey_name_label")}
              </label>
              <input
                id="setup-passkey-name"
                className="rm-name"
                value={passkeyName}
                maxLength={80}
                placeholder={
                  passkeys.length === 0
                    ? defaultPasskeyName()
                    : t("cloud_setup_s2_second_placeholder")
                }
                disabled={addingPasskey || !webauthnOk}
                onChange={(e) => setPasskeyName(e.target.value)}
              />
            </div>

            <div className="rm-rows">
              {passkeys.map((pk) => (
                <div key={pk.id} className="rm-row">
                  <Icon
                    name={pk.transports?.includes("internal") ? "fingerprint" : "key"}
                    size="sm"
                  />
                  <div className="rm-row-text">
                    <b>{pk.name}</b>
                    <span>
                      {pk.backed_up
                        ? `${t("cloud_passkey_synced")} · ${t("cloud_setup_added_now")}`
                        : t("cloud_setup_added_now")}
                    </span>
                  </div>
                  <span className="rm-chip ok">{t("cloud_setup_added")}</span>
                </div>
              ))}

              <div className="rm-row">
                <Icon name={passkeys.length === 0 ? "fingerprint" : "key"} size="sm" />
                <div className="rm-row-text">
                  <b>
                    {passkeys.length === 0
                      ? t("cloud_setup_s2_first_title")
                      : t("cloud_setup_s2_second_title")}
                  </b>
                  <span>
                    {passkeys.length === 0
                      ? t("cloud_setup_s2_first_desc")
                      : t("cloud_setup_s2_second_desc")}
                  </span>
                </div>
                <Button
                  size="sm"
                  variant={passkeys.length === 0 ? "primary" : "secondary"}
                  disabled={!webauthnOk || addingPasskey || busy}
                  onClick={() => void handleAddPasskey()}
                >
                  {addingPasskey ? t("cloud_passkey_adding") : t("cloud_setup_add")}
                </Button>
              </div>
            </div>

            {error && (
              <div className="rm-login-msg err" role="alert">
                <Icon name="warning" size="sm" />
                <span>{error}</span>
              </div>
            )}

            <div className="cloud-setup-foot">
              {passkeys.length >= 1 && (
                <Button
                  disabled={busy || addingPasskey}
                  onClick={() => void advanceToRecovery()}
                >
                  {t("cloud_setup_later")}
                </Button>
              )}
              <Button
                variant="primary"
                disabled={passkeys.length === 0 || busy || addingPasskey}
                onClick={() => void advanceToRecovery()}
              >
                {t("cloud_setup_continue")}
              </Button>
            </div>
          </div>
        )}

        {step === 3 && (
          <div className="cloud-setup-form">
            <div className="rm-login-head">
              <h1>{t("cloud_setup_s3_title")}</h1>
              <p className="muted small m-0">{t("cloud_setup_s3_sub")}</p>
            </div>

            <div className="rm-codebox cloud-codebox">
              <span className="cloud-code-lines">
                {lines.map((line, i) => (
                  <span key={i}>{line}</span>
                ))}
              </span>
              <Button size="sm" icon={copied ? "check" : "copy"} onClick={() => void copyRecovery()}>
                {copied ? t("cloud_copied") : t("remote_copy")}
              </Button>
            </div>

            <label className="rm-check">
              <input
                type="checkbox"
                checked={savedChecked}
                onChange={(e) => setSavedChecked(e.target.checked)}
              />
              {t("cloud_setup_s3_confirm")}
            </label>

            {error && (
              <div className="rm-login-msg err" role="alert">
                <Icon name="warning" size="sm" />
                <span>{error}</span>
              </div>
            )}

            <div className="cloud-setup-foot">
              <Button
                variant="primary"
                disabled={!savedChecked || busy}
                onClick={() => void finishSetup()}
              >
                {t("cloud_setup_finish")}
              </Button>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
