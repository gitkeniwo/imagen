import { type FormEvent, useCallback, useEffect, useRef, useState } from "react";
import { ApiError, cloudAuthApi, remoteApi } from "../api";
import { useI18n } from "../i18n";
import appIcon from "../assets/app-icon.png";
import Icon from "../components/ui/Icon";
import { Button } from "../components/ui/Button";
import {
  getPasskeyAssertion,
  isUserCancelError,
  isWebAuthnSupported,
  type WebAuthnRequestOptionsJSON,
} from "../webauthn";

const CODE_LEN = 5;
const OPTIONS_MAX_AGE_MS = 240_000;

function guessDeviceName(): string {
  const ua = navigator.userAgent;
  // iPadOS Safari reports a Mac UA; touch points tell them apart.
  const ipad = /iPad/.test(ua) || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1);
  const device = ipad
    ? "iPad"
    : /iPhone/.test(ua)
      ? "iPhone"
      : /Android/.test(ua)
        ? "Android"
        : /Macintosh/.test(ua)
          ? "Mac"
          : "Device";
  const browser = /Edg\//.test(ua)
    ? "Edge"
    : /Chrome\//.test(ua)
      ? "Chrome"
      : /Firefox\//.test(ua)
        ? "Firefox"
        : "Safari";
  return `${device} · ${browser}`;
}

function mmss(secs: number) {
  return `${Math.floor(secs / 60)}:${String(secs % 60).padStart(2, "0")}`;
}

function extractRetryAfter(err: ApiError): number {
  const raw = (err.data as { retry_after?: unknown } | null)?.retry_after;
  const num = Number(raw);
  return Number.isFinite(num) && num > 0 ? Math.ceil(num) : 60;
}

function LegacyLogin() {
  const { t } = useI18n();
  const [hostName, setHostName] = useState("");
  const [requireCode, setRequireCode] = useState(true);
  // Docker server mode: no Mac, no device list; the code is set by env var.
  const [server, setServer] = useState(false);
  const [code, setCode] = useState("");
  const [name, setName] = useState(guessDeviceName);
  const [editing, setEditing] = useState(false);
  const [remember, setRemember] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<"wrong" | "network" | null>(null);
  const [remaining, setRemaining] = useState(0);
  const [lockedUntil, setLockedUntil] = useState(0);
  const [now, setNow] = useState(Date.now());
  const input = useRef<HTMLInputElement>(null);

  useEffect(() => {
    remoteApi
      .hello()
      .then((h) => {
        setHostName(h.host_name);
        setRequireCode(h.require_code);
        setServer(!!h.server);
      })
      .catch(() => {});
  }, []);

  const locked = lockedUntil > now;
  useEffect(() => {
    if (!locked) return;
    const id = window.setInterval(() => setNow(Date.now()), 500);
    return () => window.clearInterval(id);
  }, [locked]);
  // The field is disabled while a request is in flight, which drops focus.
  useEffect(() => {
    if (!locked && !busy) input.current?.focus();
  }, [locked, busy]);

  const submit = async (e?: FormEvent) => {
    e?.preventDefault();
    if (busy || locked || (requireCode && code.length !== CODE_LEN)) return;
    setBusy(true);
    setError(null);
    const res = await remoteApi.login(code, name.trim() || guessDeviceName(), remember);
    setBusy(false);
    if (res.ok) {
      location.replace("/");
    } else if (res.error === "wrong_code") {
      setError("wrong");
      setRemaining(res.remaining);
    } else if (res.error === "locked") {
      setNow(Date.now());
      setLockedUntil(Date.now() + res.retryAfter * 1000);
    } else {
      setError("network");
    }
  };

  const onCode = (v: string) => {
    // After a wrong code the digits stay on screen; typing starts a fresh code.
    const typed = error === "wrong" && v.length > code.length ? v.slice(code.length) : v;
    setError(null);
    setCode(typed.replace(/\D/g, "").slice(0, CODE_LEN));
  };

  const secsLeft = Math.max(0, Math.ceil((lockedUntil - now) / 1000));
  const cells = Array.from({ length: CODE_LEN }, (_, i) => {
    const cls = locked ? "dis" : error === "wrong" ? "err" : i === code.length ? "cur" : "";
    return (
      <span key={i} className={`rm-cell ${cls}`}>
        {code[i] ?? ""}
      </span>
    );
  });

  return (
    <div className="rm-login">
      <form className="rm-login-card" onSubmit={submit} aria-label={t("login_title")}>
        <div className="rm-login-brand">
          <img className="brand-icon" src={appIcon} alt="" />
          <b>Imagen</b>
          {hostName && (
            <span className="rm-chip neutral">
              <Icon name="laptop" size="sm" />
              {hostName}
            </span>
          )}
        </div>
        <div className="rm-login-head">
          <h1>{t("login_title")}</h1>
          <p className="muted small m-0">{t(server ? "login_sub_server" : "login_sub")}</p>
        </div>

        {requireCode && (
          <div className="rm-cells-wrap">
            <div className="rm-cells" role="group" aria-label={t("login_code_aria")}>
              {cells}
            </div>
            <input
              ref={input}
              className="rm-cells-input"
              inputMode="numeric"
              pattern="[0-9]*"
              autoComplete="one-time-code"
              aria-label={t("login_code_aria")}
              value={code}
              disabled={locked || busy}
              autoFocus
              onChange={(e) => onCode(e.target.value)}
            />
          </div>
        )}

        {error === "wrong" && (
          <div className="rm-login-msg err" role="alert">
            <Icon name="warning" size="sm" />
            <span>{remaining > 1 ? t("login_wrong", { n: remaining }) : t("login_wrong_last")}</span>
          </div>
        )}
        {error === "network" && (
          <div className="rm-login-msg err" role="alert">
            <Icon name="wifiOff" size="sm" />
            <span>{t(server ? "login_network_server" : "login_network")}</span>
          </div>
        )}
        {locked && (
          <div className="rm-login-msg warn" role="alert">
            <Icon name="lock" size="sm" />
            <span>{t("login_locked", { time: mmss(secsLeft) })}</span>
          </div>
        )}

        {server ? null : editing ? (
          <div>
            <label className="rm-lbl" htmlFor="dev-name">
              {t("login_device_label")}{" "}
              <span className="muted" style={{ fontWeight: 400 }}>
                {t("login_device_hint")}
              </span>
            </label>
            <input
              id="dev-name"
              className="rm-name"
              value={name}
              maxLength={40}
              autoComplete="off"
              onChange={(e) => setName(e.target.value)}
            />
          </div>
        ) : (
          <div className="rm-devname">
            <Icon name="tablet" size="sm" />
            <span>{t("login_device_line", { name })}</span>
            <Button variant="link" size="sm" onClick={() => setEditing(true)}>
              {t("login_rename")}
            </Button>
          </div>
        )}
        <label className="rm-check">
          <input type="checkbox" checked={remember} onChange={(e) => setRemember(e.target.checked)} />
          {t("login_remember")}
        </label>
        <Button
          type="submit"
          variant="primary"
          className="rm-go"
          disabled={busy || locked || (requireCode && code.length !== CODE_LEN)}
        >
          {t("login_connect")}
        </Button>
      </form>
      {!server && (
        <p className="rm-login-foot">
          <Icon name="radio" size="sm" />
          {t("login_foot")}
        </p>
      )}
    </div>
  );
}

interface PrefetchedLoginOptions {
  challenge_id: string;
  options: WebAuthnRequestOptionsJSON;
  fetchedAt: number;
}

function CloudLogin({ libraryName }: { libraryName: string }) {
  const { t } = useI18n();
  const webauthnOk = isWebAuthnSupported();
  const [mode, setMode] = useState<"passkey" | "recovery">("passkey");
  const [remember, setRemember] = useState(true);
  const [busy, setBusy] = useState(false);
  const [recoveryCode, setRecoveryCode] = useState("");
  const [error, setError] = useState<
    "passkey_failed" | "recovery_invalid" | "network" | null
  >(null);
  const [lockedUntil, setLockedUntil] = useState(0);
  const [now, setNow] = useState(Date.now());

  const prefetchedRef = useRef<PrefetchedLoginOptions | null>(null);
  const inFlightRef = useRef<Promise<PrefetchedLoginOptions | null> | null>(null);

  const locked = lockedUntil > now;
  const secsLeft = Math.max(0, Math.ceil((lockedUntil - now) / 1000));

  useEffect(() => {
    if (!locked) return;
    const id = window.setInterval(() => setNow(Date.now()), 500);
    return () => window.clearInterval(id);
  }, [locked]);

  const prefetchOptions = useCallback(async (): Promise<PrefetchedLoginOptions | null> => {
    if (!webauthnOk) return null;
    if (inFlightRef.current) return inFlightRef.current;
    const promise = (async () => {
      try {
        const res = await cloudAuthApi.loginOptions();
        const entry: PrefetchedLoginOptions = {
          challenge_id: res.challenge_id,
          options: res.options,
          fetchedAt: Date.now(),
        };
        prefetchedRef.current = entry;
        return entry;
      } catch (err) {
        prefetchedRef.current = null;
        if (err instanceof ApiError) {
          if (err.status === 409 && err.detail === "setup_required") {
            location.replace("/setup");
            return null;
          }
          if (err.status === 429) {
            const retryAfter = extractRetryAfter(err);
            setNow(Date.now());
            setLockedUntil(Date.now() + retryAfter * 1000);
            return null;
          }
        }
        return null;
      } finally {
        inFlightRef.current = null;
      }
    })();
    inFlightRef.current = promise;
    return promise;
  }, [webauthnOk]);

  // Pre-fetch WebAuthn options on mount and periodically before 5-min expiry so
  // clicking "Continue with passkey" invokes navigator.credentials.get directly
  // in the user gesture (required by Safari).
  useEffect(() => {
    if (!webauthnOk || locked) return;
    void prefetchOptions();
    const id = window.setInterval(() => {
      void prefetchOptions();
    }, OPTIONS_MAX_AGE_MS);
    return () => window.clearInterval(id);
  }, [webauthnOk, locked, prefetchOptions]);

  const handlePasskeySignIn = async () => {
    if (busy || locked || !webauthnOk) return;
    setError(null);

    const cached = prefetchedRef.current;
    const fresh =
      cached && Date.now() - cached.fetchedAt < OPTIONS_MAX_AGE_MS ? cached : null;
    prefetchedRef.current = null;

    setBusy(true);
    try {
      let opts = fresh;
      if (!opts) {
        opts = await prefetchOptions();
        if (!opts) {
          setError("network");
          return;
        }
        prefetchedRef.current = null;
      }
      const credential = await getPasskeyAssertion(opts.options);
      await cloudAuthApi.loginVerify(opts.challenge_id, credential, remember);
      location.replace("/");
    } catch (err) {
      if (isUserCancelError(err)) {
        // Quiet cancel: return cleanly without an error banner.
        void prefetchOptions();
        return;
      }
      if (err instanceof ApiError) {
        if (err.status === 409 && err.detail === "setup_required") {
          location.replace("/setup");
          return;
        }
        if (err.status === 429) {
          const retryAfter = extractRetryAfter(err);
          setNow(Date.now());
          setLockedUntil(Date.now() + retryAfter * 1000);
          return;
        }
        setError("passkey_failed");
      } else {
        setError("network");
      }
      void prefetchOptions();
    } finally {
      setBusy(false);
    }
  };

  const handleRecoverySubmit = async (e: FormEvent) => {
    e.preventDefault();
    const trimmed = recoveryCode.trim();
    if (busy || locked || !trimmed) return;
    setBusy(true);
    setError(null);
    try {
      await cloudAuthApi.recoveryLogin(trimmed, remember);
      location.replace("/");
    } catch (err) {
      if (err instanceof ApiError) {
        if (err.status === 429) {
          const retryAfter = extractRetryAfter(err);
          setNow(Date.now());
          setLockedUntil(Date.now() + retryAfter * 1000);
          return;
        }
        if (err.status === 401) {
          setError("recovery_invalid");
          return;
        }
      }
      setError("network");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="rm-login cloud-login">
      <div className="rm-login-card" role="main" aria-label={t("cloud_signin_title")}>
        <div className="rm-login-brand">
          <img className="brand-icon" src={appIcon} alt="" />
          <b>Imagen</b>
          <span className="rm-chip neutral">
            <Icon name="cloud" size="sm" />
            {libraryName}
          </span>
        </div>

        {mode === "passkey" ? (
          <>
            <div className="rm-login-head">
              <h1>{t("cloud_signin_title")}</h1>
              <p className="muted small m-0">{t("cloud_signin_sub")}</p>
            </div>

            {!webauthnOk && (
              <div className="rm-login-msg warn" role="alert">
                <Icon name="warning" size="sm" />
                <span>{t("cloud_webauthn_unsupported")}</span>
              </div>
            )}

            {error === "passkey_failed" && (
              <div className="rm-login-msg err" role="alert">
                <Icon name="warning" size="sm" />
                <span>{t("cloud_signin_passkey_error")}</span>
              </div>
            )}
            {error === "network" && (
              <div className="rm-login-msg err" role="alert">
                <Icon name="wifiOff" size="sm" />
                <span>{t("cloud_signin_network")}</span>
              </div>
            )}
            {locked && (
              <div className="rm-login-msg warn" role="alert">
                <Icon name="lock" size="sm" />
                <span>{t("login_locked", { time: mmss(secsLeft) })}</span>
              </div>
            )}

            <Button
              type="button"
              variant="primary"
              className="rm-go"
              icon="fingerprint"
              disabled={!webauthnOk || busy || locked}
              onClick={() => void handlePasskeySignIn()}
            >
              {busy ? t("cloud_signin_verifying") : t("cloud_signin_passkey_btn")}
            </Button>

            <label className="rm-check">
              <input
                type="checkbox"
                checked={remember}
                onChange={(e) => setRemember(e.target.checked)}
              />
              {t("cloud_signin_remember")}
            </label>

            <div className="cloud-login-divider">
              <Button
                variant="link"
                onClick={() => {
                  setError(null);
                  setMode("recovery");
                }}
              >
                {t("cloud_signin_use_recovery")}
              </Button>
            </div>
          </>
        ) : (
          <form className="cloud-login-form" onSubmit={handleRecoverySubmit}>
            <div className="rm-login-head">
              <h1>{t("cloud_recovery_title")}</h1>
              <p className="muted small m-0">{t("cloud_recovery_sub")}</p>
            </div>

            <div>
              <label className="rm-lbl" htmlFor="recovery-code">
                {t("cloud_recovery_label")}
              </label>
              <input
                id="recovery-code"
                className="rm-name cloud-mono-input"
                value={recoveryCode}
                placeholder="XXXX-XXXX-XXXX-XXXX-XXXX-XXXX"
                autoComplete="off"
                autoCapitalize="characters"
                spellCheck={false}
                autoFocus
                disabled={busy || locked}
                onChange={(e) => {
                  setError(null);
                  setRecoveryCode(e.target.value);
                }}
              />
            </div>

            {error === "recovery_invalid" && (
              <div className="rm-login-msg err" role="alert">
                <Icon name="warning" size="sm" />
                <span>{t("cloud_recovery_invalid")}</span>
              </div>
            )}
            {error === "network" && (
              <div className="rm-login-msg err" role="alert">
                <Icon name="wifiOff" size="sm" />
                <span>{t("cloud_signin_network")}</span>
              </div>
            )}
            {locked && (
              <div className="rm-login-msg warn" role="alert">
                <Icon name="lock" size="sm" />
                <span>{t("login_locked", { time: mmss(secsLeft) })}</span>
              </div>
            )}

            <label className="rm-check">
              <input
                type="checkbox"
                checked={remember}
                onChange={(e) => setRemember(e.target.checked)}
              />
              {t("cloud_signin_remember")}
            </label>

            <Button
              type="submit"
              variant="primary"
              className="rm-go"
              disabled={busy || locked || !recoveryCode.trim()}
            >
              {busy ? t("cloud_signin_verifying") : t("cloud_recovery_submit")}
            </Button>

            <div className="cloud-login-divider">
              <Button
                variant="link"
                onClick={() => {
                  setError(null);
                  setMode("passkey");
                }}
              >
                {t("cloud_signin_back_passkey")}
              </Button>
            </div>
          </form>
        )}
      </div>

      <p className="rm-login-foot">
        <Icon name="lock" size="sm" />
        {t("cloud_signin_foot")}
      </p>
    </div>
  );
}

// Served at /login: chooses cloud passkey login (with /setup redirect when
// uninitialized) or falls back to the 5-digit access code page when /api/auth/state 404s.
export default function Login() {
  const { t } = useI18n();
  const [kind, setKind] = useState<"loading" | "cloud" | "legacy" | "error">("loading");
  const [libraryName, setLibraryName] = useState("Imagen");

  const probe = useCallback(async () => {
    setKind("loading");
    try {
      const state = await cloudAuthApi.state();
      if (state.setup_required) {
        location.replace("/setup");
        return;
      }
      setLibraryName(state.library_name || "Imagen");
      setKind("cloud");
    } catch (err) {
      if (err instanceof ApiError && err.status === 404) {
        setKind("legacy");
        return;
      }
      setKind("error");
    }
  }, []);

  useEffect(() => {
    void probe();
  }, [probe]);

  if (kind === "loading") return null;
  if (kind === "legacy") return <LegacyLogin />;
  if (kind === "error") {
    return (
      <div className="rm-login cloud-login">
        <div className="rm-login-card">
          <div className="rm-login-brand">
            <img className="brand-icon" src={appIcon} alt="" />
            <b>Imagen</b>
          </div>
          <div className="rm-login-msg err" role="alert">
            <Icon name="wifiOff" size="sm" />
            <span>{t("cloud_signin_network")}</span>
          </div>
          <Button variant="primary" className="rm-go" onClick={() => void probe()}>
            {t("remote_retry")}
          </Button>
        </div>
      </div>
    );
  }
  return <CloudLogin libraryName={libraryName} />;
}
