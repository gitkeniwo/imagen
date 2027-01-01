import { useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { imgThumbUrl } from "../api";
import { useBackLayer } from "../backStack";
import { useI18n } from "../i18n";
import { useIsPhone } from "../useIsPhone";
import {
  cancelUploads,
  dismissFailed,
  retryUploads,
  useUploadQueue,
  type UploadItemView,
  type UploadSnapshot,
} from "../uploadQueue";
import { Button, IconButton } from "./ui/Button";
import Icon from "./ui/Icon";

// Progress of the upload queue: a card at the bottom left of the window; on a
// phone, a bar above the tab bar that opens a bottom sheet.
export default function UploadTray() {
  const queue = useUploadQueue();
  const isPhone = useIsPhone();
  const [open, setOpen] = useState(false);
  const shown = queue.visible;
  // The next run starts collapsed again.
  useEffect(() => {
    if (!shown) setOpen(false);
  }, [shown]);
  useBackLayer(isPhone && shown && open, () => setOpen(false));
  const { t } = useI18n();

  if (!shown) return null;

  const head = <Head queue={queue} open={open} onToggle={() => setOpen((v) => !v)} />;
  const bar = <Bar queue={queue} />;
  const list = (
    <ul className="upload-list">
      {queue.items.map((item) => (
        <Row key={item.id} item={item} />
      ))}
    </ul>
  );

  return createPortal(
    isPhone ? (
      <>
        {!open && (
          <section className="upload-tray phone" aria-label={t("up_sheet")}>
            {head}
            {bar}
          </section>
        )}
        {open && (
          <>
            <div className="upload-scrim" onClick={() => setOpen(false)} />
            <section className="upload-tray upload-sheet" role="dialog" aria-label={t("up_sheet")}>
              {head}
              {queue.pending > 0 && <p className="upload-note">{t("up_keep_open")}</p>}
              {bar}
              {list}
            </section>
          </>
        )}
      </>
    ) : (
      <section className="upload-tray" aria-label={t("up_sheet")}>
        {head}
        {bar}
        {open && list}
      </section>
    ),
    document.body,
  );
}

function useSummary(queue: UploadSnapshot): string {
  const { t } = useI18n();
  const count = (status: string, kind?: string) =>
    queue.items.filter((i) => i.status === status && (!kind || i.kind === kind)).length;
  return (
    [
      ["up_n_imported", count("done", "import")],
      ["up_n_uploaded", count("done", "library")],
      ["up_n_skipped", count("skipped")],
      ["up_n_failed", queue.failed],
      ["up_n_cancelled", queue.cancelled],
    ] as const
  )
    .filter(([, n]) => n > 0)
    .map(([key, n]) => t(key, { n }))
    .join(" · ");
}

function Head({
  queue,
  open,
  onToggle,
}: {
  queue: UploadSnapshot;
  open: boolean;
  onToggle: () => void;
}) {
  const { t } = useI18n();
  const summary = useSummary(queue);
  const busy = queue.pending > 0;
  const eta = queue.etaSeconds;
  const title = busy
    ? t("up_title", { done: queue.items.length - queue.pending, total: queue.items.length })
    : summary;
  // The finished, successful line has nothing left to act on or look through.
  const plain = !busy && queue.failed === 0;
  return (
    <header className="upload-head">
      <Icon
        name={busy ? "upload" : queue.failed ? "warning" : "check"}
        size="sm"
        className={busy ? undefined : queue.failed ? "upload-bad" : "upload-ok"}
      />
      <span className="upload-title" role="status" onClick={plain ? undefined : onToggle}>
        <strong>{title}</strong>
        {busy && eta !== null && (
          <span className="upload-eta">
            {eta < 60 ? t("up_eta_soon") : t("up_eta_min", { n: Math.round(eta / 60) })}
          </span>
        )}
      </span>
      {busy && (
        <Button size="sm" variant="ghost" onClick={cancelUploads}>
          {t("up_cancel")}
        </Button>
      )}
      {!busy && queue.failed > 0 && (
        <>
          <Button size="sm" variant="ghost" onClick={() => retryUploads()}>
            {t("up_retry_all")}
          </Button>
          <Button size="sm" variant="ghost" onClick={dismissFailed}>
            {t("up_dismiss")}
          </Button>
        </>
      )}
      {!plain && (
        <IconButton
          icon={open ? "chevronDown" : "chevronUp"}
          label={t(open ? "up_collapse" : "up_expand")}
          aria-expanded={open}
          onClick={onToggle}
        />
      )}
    </header>
  );
}

function Bar({ queue }: { queue: UploadSnapshot }) {
  if (queue.pending === 0) return null;
  const percent = Math.round(queue.progress * 100);
  return (
    <div
      className="upload-bar"
      role="progressbar"
      aria-valuemin={0}
      aria-valuemax={100}
      aria-valuenow={percent}
    >
      <span style={{ width: `${percent}%` }} />
    </div>
  );
}

function Row({ item }: { item: UploadItemView }) {
  const { t } = useI18n();
  const percent = Math.round(item.progress * 100);
  const why =
    item.error === "network" || item.error === "cloud_unreachable"
      ? t("up_err_network")
      : item.error === "unreadable"
        ? t("up_err_unreadable")
        : item.error ?? undefined;
  return (
    <li className={`upload-row ${item.status}`}>
      <Thumb item={item} />
      <span className="upload-name" title={item.file.name}>
        {item.file.name}
      </span>
      {item.status === "failed" ? (
        <span className="upload-state" title={why}>
          {t("up_failed")} ·{" "}
          <button type="button" className="link-btn" onClick={() => retryUploads(item.id)}>
            {t("up_retry")}
          </button>
        </span>
      ) : item.status === "uploading" ? (
        <span className="upload-state">
          {percent}%
          <span className="upload-bar upload-row-bar">
            <span style={{ width: `${percent}%` }} />
          </span>
        </span>
      ) : (
        <span className="upload-state">{t(`up_${item.status}`)}</span>
      )}
    </li>
  );
}

function Thumb({ item }: { item: UploadItemView }) {
  const [local, setLocal] = useState<string>();
  const row = item.row;
  useEffect(() => {
    if (row) return;
    const url = URL.createObjectURL(item.file);
    setLocal(url);
    return () => URL.revokeObjectURL(url);
  }, [item.file, row]);
  const src = row ? imgThumbUrl(row) : local;
  return <img className="upload-thumb" src={src} alt="" loading="lazy" decoding="async" />;
}
