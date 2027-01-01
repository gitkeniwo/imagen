import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, cloudLibraryApi, type CloudLibrary, remoteApi, type SessionInfo } from "../../api";
import { useI18n } from "../../i18n";
import { cloudIssueOf } from "../../remote";
import { shellAction } from "../../shell";
import { Button } from "../ui/Button";
import Icon from "../ui/Icon";
import { hostOf } from "./format";
import ReplaceTokenDialog from "./ReplaceTokenDialog";

const RETRY_S = 10;

// The Mac app loaded, but its cloud library can't be shown yet. Everything
// here comes from the local gateway, so it works while the server is away.
export default function CloudGate({
  initial,
  onOpened,
}: {
  initial: ApiError;
  onOpened: (session: SessionInfo) => void;
}) {
  const { t } = useI18n();
  const [error, setError] = useState(initial);
  const [library, setLibrary] = useState<CloudLibrary | null>(null);
  const [left, setLeft] = useState(RETRY_S);
  const [trying, setTrying] = useState(false);
  const [replacing, setReplacing] = useState(false);
  const busy = useRef(false);

  useEffect(() => {
    // The open library is the one with this address, most recent first.
    Promise.all([remoteApi.status(), cloudLibraryApi.list()])
      .then(([status, list]) => {
        const url = (status as { cloud_url?: string | null }).cloud_url;
        setLibrary(list.find((item) => item.url === url) ?? null);
      })
      .catch(() => {});
  }, []);

  const probe = useCallback(async () => {
    if (busy.current) return;
    busy.current = true;
    setTrying(true);
    try {
      onOpened(await remoteApi.session());
    } catch (e) {
      if (e instanceof ApiError) setError(e);
    } finally {
      busy.current = false;
      setTrying(false);
      setLeft(RETRY_S);
    }
  }, [onOpened]);

  useEffect(() => {
    const id = window.setInterval(() => setLeft((s) => Math.max(0, s - 1)), 1000);
    return () => window.clearInterval(id);
  }, []);
  useEffect(() => {
    if (left === 0) void probe();
  }, [left, probe]);

  const issue = cloudIssueOf(error);
  const name = library?.name ?? t("cloud_gate_library");
  const kind = issue?.kind ?? "unreachable";

  return (
    <main className="cl-gate">
      <section className="cl-gate-card">
        <header>
          <span className="cl-gate-icon">
            <Icon name={kind === "token" ? "key" : kind === "version" ? "warning" : "cloudOff"} />
          </span>
          <div>
            <h1>
              {kind === "token"
                ? t("cloud_gate_token_t", { name })
                : kind === "version"
                  ? t("cloud_pill_update")
                  : t("cloud_gate_t", { name })}
            </h1>
            {library && <span className="rm-mono muted">{hostOf(library.url)}</span>}
          </div>
        </header>
        <p>
          {issue?.kind === "token"
            ? t("cloud_gate_token_b")
            : issue?.kind === "version"
              ? t("cloud_version_b", { app: issue.app ?? "?", server: issue.server ?? "?" })
              : error.detail === "cloud_library_mismatch"
                ? t("cloud_gate_mismatch_b")
                : t("cloud_gate_b")}
        </p>
        <div className="cl-gate-status" role="status">
          <span className="rm-dot warn" />
          {trying ? t("cloud_gate_trying") : t("cloud_gate_retry_in", { s: left })}
        </div>
        <div className="modal-actions">
          <Button onClick={() => shellAction("change-library")}>{t("cloud_gate_other")}</Button>
          {kind === "token" && library ? (
            <Button variant="primary" onClick={() => setReplacing(true)}>{t("cloud_gate_new_token")}</Button>
          ) : (
            <Button variant="primary" disabled={trying} onClick={() => void probe()}>{t("cloud_gate_try")}</Button>
          )}
        </div>
      </section>
      {replacing && library && (
        <ReplaceTokenDialog
          libraryId={library.id}
          name={library.name}
          onClose={() => setReplacing(false)}
          onReplaced={() => {
            setReplacing(false);
            void probe();
          }}
        />
      )}
    </main>
  );
}
