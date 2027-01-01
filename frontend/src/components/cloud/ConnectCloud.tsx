import { useRef, useState } from "react";
import { ApiError, cloudLibraryApi, type CloudCheck, type CloudLibrary } from "../../api";
import { copyText } from "../../clipboard";
import { useI18n } from "../../i18n";
import { useToast } from "../Toast";
import { Button } from "../ui/Button";
import Icon from "../ui/Icon";
import Dialog from "./Dialog";

// The webview cannot open external pages and the shell has no action for it,
// so the link is handed over through the clipboard.
const DOWNLOAD_URL = "https://github.com/gitkeniwo/imagen/releases/latest";

export default function ConnectCloud({
  onCancel,
  onSaved,
  onOpen,
}: {
  onCancel: () => void;
  /** "Save for later": the library is stored, nothing is switched. */
  onSaved: (library: CloudLibrary) => void;
  /** "Open library": ask if needed, then tell the shell. */
  onOpen: (library: CloudLibrary) => void;
}) {
  const { t } = useI18n();
  const toast = useToast();
  const [url, setUrl] = useState("");
  const [token, setToken] = useState("");
  const [check, setCheck] = useState<CloudCheck | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // Drops the answer for fields that were edited while the request ran.
  const generation = useRef(0);

  const edit = (set: (value: string) => void) => (value: string) => {
    generation.current += 1;
    set(value);
    setCheck(null);
    setError(null);
  };

  const runCheck = async () => {
    if (busy || !url.trim() || !token.trim()) return;
    const mine = ++generation.current;
    setBusy(true);
    setCheck(null);
    setError(null);
    try {
      const result = await cloudLibraryApi.check(url.trim(), token.trim());
      if (generation.current === mine) setCheck(result);
    } catch (e) {
      if (generation.current === mine) {
        setError(
          e instanceof ApiError && e.status === 400
            ? t("connect_bad_url")
            : t("connect_failed", { msg: (e as Error).message }),
        );
      }
    } finally {
      setBusy(false);
    }
  };

  const save = async (then: (library: CloudLibrary) => void) => {
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      then(await cloudLibraryApi.add(url.trim(), token.trim()));
    } catch (e) {
      setCheck(null);
      setError(t("connect_failed", { msg: (e as Error).message }));
    } finally {
      setBusy(false);
    }
  };

  const ok = check?.status === "ok";
  const tooOld = check?.status === "app_too_old";

  return (
    <Dialog
      title={t("connect_title")}
      onClose={onCancel}
      busy={busy}
      onSubmit={() => void (ok ? save(onOpen) : runCheck())}
    >
      <label className="cl-field">
        <span>{t("connect_address")}</span>
        <input
          value={url}
          type="url"
          inputMode="url"
          placeholder="https://imagen.example.com"
          spellCheck={false}
          autoCapitalize="off"
          autoCorrect="off"
          autoComplete="off"
          autoFocus
          aria-describedby="connect-address-hint"
          onChange={(e) => edit(setUrl)(e.target.value)}
        />
      </label>
      <p className="cl-hint" id="connect-address-hint">{t("connect_address_hint")}</p>

      <label className="cl-field">
        <span>{t("connect_token")}</span>
        <input
          value={token}
          type="password"
          spellCheck={false}
          autoComplete="off"
          aria-describedby="connect-token-hint"
          onChange={(e) => edit(setToken)(e.target.value)}
        />
      </label>
      <p className="cl-hint" id="connect-token-hint">{t("connect_token_hint")}</p>

      <div aria-live="polite">
        {ok && (
          <div className="cl-result ok">
            <Icon name="check" size="sm" />
            <span>
              <b>{check.library_name}</b>
              {check.images !== undefined && ` · ${t("cloud_storage_count_images", { n: check.images.toLocaleString() })}`}
              {check.history !== undefined && ` · ${t("cloud_storage_count_history", { n: check.history.toLocaleString() })}`}
            </span>
          </div>
        )}
        {(error || (check && !ok)) && (
          <div className="cl-result err">
            <Icon name="warning" size="sm" />
            <span>
              {error ? (
                error
              ) : tooOld ? (
                <>
                  <b>{t("connect_app_old_t")}</b>{" "}
                  {t("connect_app_old_b", {
                    server: check!.server_api_version ?? "?",
                    app: check!.api_version,
                  })}
                </>
              ) : check!.status === "server_too_old" ? (
                <>
                  <b>{t("connect_server_old_t")}</b>{" "}
                  {t("connect_server_old_b", {
                    server: check!.server_api_version ?? "?",
                    app: check!.api_version,
                  })}
                </>
              ) : (
                t(`connect_${check!.status}`)
              )}
            </span>
          </div>
        )}
      </div>

      <div className="modal-actions">
        {ok ? (
          <>
            <Button disabled={busy} onClick={() => void save(onSaved)}>{t("connect_save_later")}</Button>
            <Button type="submit" variant="primary" disabled={busy}>{t("connect_open")}</Button>
          </>
        ) : (
          <>
            <Button onClick={onCancel}>{t("cancel")}</Button>
            {tooOld ? (
              <Button
                variant="primary"
                onClick={async () => {
                  toast((await copyText(DOWNLOAD_URL)) ? t("connect_download_copied") : t("copy_failed"), "info");
                }}
              >
                {t("connect_copy_download")}
              </Button>
            ) : (
              <Button type="submit" variant="primary" disabled={busy || !url.trim() || !token.trim()}>
                {busy ? t("checking_connection") : check || error ? t("connect_check_again") : t("connect_check")}
              </Button>
            )}
          </>
        )}
      </div>
    </Dialog>
  );
}
