import { useState } from "react";
import { ApiError, cloudLibraryApi } from "../../api";
import { useI18n } from "../../i18n";
import { Button } from "../ui/Button";
import Icon from "../ui/Icon";
import Dialog from "./Dialog";

export default function ReplaceTokenDialog({
  libraryId,
  name,
  onClose,
  onReplaced,
}: {
  libraryId: string;
  name: string;
  onClose: () => void;
  onReplaced: () => void;
}) {
  const { t } = useI18n();
  const [token, setToken] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const save = async () => {
    if (busy || !token.trim()) return;
    setBusy(true);
    setError(null);
    try {
      await cloudLibraryApi.replaceToken(libraryId, token.trim());
      onReplaced();
    } catch (e) {
      const detail = e instanceof ApiError ? e.detail : "";
      const known = ["unauthorized", "unreachable", "not_imagen"].includes(detail);
      setError(
        detail === "cloud_library_mismatch"
          ? t("token_other_library")
          : known
            ? t(`connect_${detail}`)
            : t("connect_failed", { msg: (e as Error).message }),
      );
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog title={t("token_replace_title", { name })} onClose={onClose} busy={busy} onSubmit={() => void save()}>
      <label className="cl-field">
        <span>{t("connect_token")}</span>
        <input
          value={token}
          type="password"
          spellCheck={false}
          autoComplete="off"
          autoFocus
          onChange={(e) => {
            setToken(e.target.value);
            setError(null);
          }}
        />
      </label>
      <p className="cl-hint">{t("connect_token_hint")}</p>
      {error && (
        <div className="cl-result err" role="alert">
          <Icon name="warning" size="sm" />
          <span>{error}</span>
        </div>
      )}
      <div className="modal-actions">
        <Button disabled={busy} onClick={onClose}>{t("cancel")}</Button>
        <Button type="submit" variant="primary" disabled={busy || !token.trim()}>
          {busy ? t("checking_connection") : t("token_replace_ok")}
        </Button>
      </div>
    </Dialog>
  );
}
