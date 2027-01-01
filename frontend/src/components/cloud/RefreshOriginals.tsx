import { useRef, useState } from "react";
import { type OriginalFile, originalsApi } from "../../api";
import { useI18n } from "../../i18n";
import { useToast } from "../Toast";
import { Button } from "../ui/Button";
import Dialog from "./Dialog";
import Icon from "../ui/Icon";

type Phase =
  | { step: "scanning"; done: number; total: number }
  | { step: "found"; changed: OriginalFile[]; broken: OriginalFile[] }
  | { step: "refreshing" }
  | { step: "done"; refreshed: number; duplicates: number }
  | { step: "failed"; message: string };

function Files({ files }: { files: OriginalFile[] }) {
  return (
    <div className="cu-skipped">
      <ul>
        {files.map((f) => (
          <li key={f.id}>
            <span title={`${f.name}\n${f.file}`}>
              {f.name}
              <small>{f.file}</small>
            </span>
          </li>
        ))}
      </ul>
    </div>
  );
}

// Settings › Storage: originals edited on disk after they were stored.
export default function RefreshOriginals() {
  const { t } = useI18n();
  const toast = useToast();
  const [phase, setPhase] = useState<Phase | null>(null);
  // Closing the dialog abandons the scan it started.
  const run = useRef(0);

  const scan = async () => {
    const id = ++run.current;
    const changed: OriginalFile[] = [];
    const broken: OriginalFile[] = [];
    let after: number | null = 0;
    let done = 0;
    setPhase({ step: "scanning", done: 0, total: 0 });
    try {
      while (after !== null) {
        const batch: Awaited<ReturnType<typeof originalsApi.scan>> = await originalsApi.scan(after);
        if (id !== run.current) return;
        changed.push(...batch.changed);
        broken.push(...batch.broken);
        done += batch.checked;
        after = batch.next;
        setPhase({ step: "scanning", done, total: batch.total });
      }
      setPhase({ step: "found", changed, broken });
    } catch (e) {
      if (id === run.current) setPhase({ step: "failed", message: (e as Error).message });
    }
  };

  const refresh = async (files: OriginalFile[]) => {
    setPhase({ step: "refreshing" });
    try {
      setPhase({ step: "done", ...(await originalsApi.refresh(files.map((f) => f.id))) });
    } catch (e) {
      toast((e as Error).message);
      setPhase(null);
    }
  };

  const close = () => {
    run.current += 1;
    // Thumbnails and sizes on screen are the old ones until a reload.
    if (phase?.step === "done" && phase.refreshed) window.location.reload();
    setPhase(null);
  };

  return (
    <>
      <div className="rm-row">
        <Icon name="warning" size="sm" />
        <div className="rm-row-text">
          <b>{t("or_row_t")}</b>
          <span>{t("or_row_b")}</span>
        </div>
        <Button size="sm" onClick={() => void scan()}>{t("or_check")}</Button>
      </div>
      {phase && (
        <Dialog
          title={t("or_row_t")}
          onClose={phase.step === "refreshing" ? () => {} : close}
          className="cu-dialog"
          onSubmit={() => {}}
        >
          {phase.step === "scanning" && (
            <div className="settings-status" role="status">
              <span className="spinner" />
              {t("or_scanning", { done: phase.done, total: phase.total })}
            </div>
          )}
          {phase.step === "refreshing" && (
            <div className="settings-status" role="status">
              <span className="spinner" />
              {t("or_refreshing")}
            </div>
          )}
          {phase.step === "found" && (
            <>
              <p>
                {phase.changed.length
                  ? t("or_changed", { n: phase.changed.length })
                  : t("or_none")}
              </p>
              {phase.changed.length > 0 && <Files files={phase.changed} />}
              {phase.changed.length > 0 && <p>{t("or_explain")}</p>}
              {phase.broken.length > 0 && (
                <>
                  <p>{t("or_broken", { n: phase.broken.length })}</p>
                  <Files files={phase.broken} />
                </>
              )}
            </>
          )}
          {phase.step === "done" && (
            <>
              <p>{t("or_done", { n: phase.refreshed })}</p>
              {phase.duplicates > 0 && <p>{t("or_duplicates", { n: phase.duplicates })}</p>}
            </>
          )}
          {phase.step === "failed" && <p role="alert">{phase.message}</p>}
          {phase.step !== "refreshing" && (
            <div className="modal-actions">
              <Button onClick={close}>
                {t(phase.step === "found" && phase.changed.length ? "cancel" : "close")}
              </Button>
              {phase.step === "found" && phase.changed.length > 0 && (
                <Button variant="primary" onClick={() => void refresh(phase.changed)}>
                  {t("or_refresh", { n: phase.changed.length })}
                </Button>
              )}
            </div>
          )}
        </Dialog>
      )}
    </>
  );
}
