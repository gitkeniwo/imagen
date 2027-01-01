import { useCallback, useEffect, useState } from "react";
import {
  api,
  ApiError,
  type CloudLibrary,
  type CloudUploadCounts,
  cloudUploadApi,
  type CloudUploadPreview,
  type CloudUploadSkipped,
  type CloudUploadSkippedFile,
  type CloudUploadStatus,
} from "../../api";
import { useI18n } from "../../i18n";
import { shellAction } from "../../shell";
import { useConfirm } from "../ConfirmDialog";
import { useToast } from "../Toast";
import { Button } from "../ui/Button";
import Icon from "../ui/Icon";
import Dialog from "./Dialog";
import { formatSize } from "./format";
import { type QueueCounts, useSwitchConfirm } from "./useSwitchConfirm";

type T = ReturnType<typeof useI18n>["t"];
type Failure = NonNullable<CloudUploadStatus["error"]>;

const POLL_MS = 1000;

const openedAt = (library: CloudLibrary) => {
  const value = library.opened_at;
  return typeof value === "number" ? value : Date.parse(value ?? "") / 1000 || 0;
};

function failureOf(error: unknown): Failure {
  if (!(error instanceof ApiError)) return { code: "upload_failed" };
  const data = error.data as { update_side?: Failure["update_side"] } | null;
  return { code: error.detail, update_side: data?.update_side };
}

function failureText(t: T, failure: Failure): string {
  if (failure.code === "cloud_version_mismatch" || failure.code === "schema_version_mismatch") {
    return t(failure.update_side === "local" ? "cu_err_version_local" : "cu_err_version_cloud");
  }
  const key = `cu_err_${failure.code}`;
  const text = t(key);
  return text === key ? t("cu_err_upload_failed") : text;
}

function join(t: T, parts: string[]): string {
  return parts.length < 2
    ? (parts[0] ?? "")
    : parts.slice(0, -1).join(t("cu_join")) + t("cu_join_last") + parts[parts.length - 1];
}

const part = (t: T, key: string, n: number) => t(key, { count: n, n: n.toLocaleString() });

function countParts(t: T, counts: CloudUploadCounts, fresh = false): string {
  const parts = [
    [fresh ? "cu_new_images" : "cu_n_images", counts.images],
    [fresh ? "cu_new_records" : "cu_n_records", counts.generations],
    ["cu_n_drafts", counts.drafts],
    ["cu_n_tags", counts.tags],
    ["cu_n_series", counts.series],
  ] as const;
  return join(t, parts.filter(([, n]) => n > 0).map(([key, n]) => part(t, key, n)));
}

const total = (counts: CloudUploadCounts) =>
  counts.images + counts.generations + counts.drafts + counts.tags + counts.series;

// "96 of 148 MB": the unit is said once when both numbers share it.
function bytesOf(done: number, all: number): { done: string; total: string } {
  const first = formatSize(done);
  const second = formatSize(all);
  const [value, unit] = first.split(" ");
  return { done: second.endsWith(` ${unit}`) ? value : first, total: second };
}

function skippedText(t: T, skipped: CloudUploadSkipped, icloud: boolean): string | null {
  if (!skipped.images && !skipped.generations && !skipped.drafts) return null;
  return [
    skipped.images ? part(t, "cu_skipped_images", skipped.images) : "",
    skipped.images && icloud ? t("cu_skipped_icloud") : "",
    skipped.generations || skipped.drafts
      ? t("cu_skipped_related", { records: skipped.generations, drafts: skipped.drafts })
      : "",
  ]
    .filter(Boolean)
    .join(t("sentence_join"));
}

// Names and reasons only, folded away so the warning above stays short.
function SkippedList({ files, total }: { files?: CloudUploadSkippedFile[]; total: number }) {
  const { t } = useI18n();
  const toast = useToast();
  const [open, setOpen] = useState(false);
  if (!files?.length) return null;
  const more = total - files.length;
  const copy = () =>
    void navigator.clipboard
      .writeText(files.map((f) => `${f.name}\t${f.file}\t${t(`cu_reason_${f.reason}`)}`).join("\n"))
      .then(() => toast(t("cu_list_copied"), "success"), () => toast(t("cu_list_copy_failed")));
  return (
    <div className="cu-skipped">
      <div className="cu-skipped-bar">
        <Button size="sm" aria-expanded={open} onClick={() => setOpen(!open)}>
          {t(open ? "cu_list_hide" : "cu_list_show", { n: total })}
        </Button>
        {open && <Button size="sm" onClick={copy}>{t("cu_list_copy")}</Button>}
      </div>
      {open && (
        <ul>
          {files.map((f) => (
            <li key={f.id}>
              <span title={`${f.name}\n${f.file}`}>
                {f.name}
                <small>{f.file}</small>
              </span>
              <small>{t(`cu_reason_${f.reason}`)}</small>
            </li>
          ))}
          {more > 0 && <li><small>{t("cu_list_more", { n: more })}</small></li>}
        </ul>
      )}
    </div>
  );
}

// The "Upload to cloud" row of Settings › Storage and its dialog. The upload
// itself runs in the backend, so closing either one leaves it going.
export default function UploadToCloud({
  clouds,
  queue,
}: {
  clouds: CloudLibrary[];
  queue: QueueCounts;
}) {
  const { t, lang } = useI18n();
  const toast = useToast();
  const ask = useConfirm();
  const confirmSwitch = useSwitchConfirm(queue);
  const [status, setStatus] = useState<CloudUploadStatus | null>(null);
  const [picked, setPicked] = useState<string | null>(null);
  const [preview, setPreview] = useState<CloudUploadPreview | null>(null);
  const [previewError, setPreviewError] = useState<Failure | null>(null);
  const [startError, setStartError] = useState<Failure | null>(null);
  const [localName, setLocalName] = useState("");
  const [icloud, setIcloud] = useState(false);
  const [open, setOpen] = useState(false);
  // Set when the open dialog has seen the upload run, so it can show how it ended.
  const [watched, setWatched] = useState(false);
  const [busy, setBusy] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [attempt, setAttempt] = useState(0);

  const running = status?.state === "running";
  const known = (id: string | null | undefined) => clouds.find((library) => library.id === id);
  const target =
    (running && known(status.library_id)) ||
    known(picked) ||
    known(status?.library_id) ||
    [...clouds].sort((a, b) => openedAt(b) - openedAt(a))[0];
  const targetId = target.id;
  const name = (running && status.library_name) || target.name;
  const multiple = clouds.length > 1;

  const refresh = useCallback(async () => {
    try {
      setStatus(await cloudUploadApi.status());
    } catch {
      /* keep what we have; the next poll tries again */
    }
  }, []);

  useEffect(() => {
    void refresh();
    api
      .getLibrary()
      .then((library) => {
        setLocalName(library.name);
        setIcloud(library.icloud ?? false);
      })
      .catch(() => {});
  }, [refresh]);

  useEffect(() => {
    if (!running) {
      setCancelling(false);
      return;
    }
    const id = window.setInterval(() => void refresh(), POLL_MS);
    return () => window.clearInterval(id);
  }, [running, refresh]);

  useEffect(() => {
    if (open && running) setWatched(true);
  }, [open, running]);

  // What a run would add. Asked again whenever an upload ends.
  const loaded = status !== null;
  useEffect(() => {
    if (!loaded || running) return;
    let stale = false;
    setPreview(null);
    setPreviewError(null);
    cloudUploadApi
      .preview(targetId)
      .then((next) => !stale && setPreview(next))
      .catch((e) => !stale && setPreviewError(failureOf(e)));
    return () => {
      stale = true;
    };
  }, [loaded, running, targetId, attempt]);

  const ended = !running && status?.library_id === targetId ? status : null;
  const failed: Failure | null =
    startError ??
    (ended?.state === "error"
      ? (ended.error ?? { code: "upload_failed" })
      : ended?.state === "interrupted"
        ? { code: "interrupted" }
        : null);
  // Out of date once the cloud would take this library again.
  const unfinished =
    failed?.code === "library_bound" && preview && !preview.mismatch ? null : failed;
  const interrupted = unfinished?.code === "interrupted";

  const counts = preview?.counts;
  const upToDate = preview?.up_to_date ?? false;
  const since = preview?.since
    ? new Date(preview.since).toLocaleDateString(lang, { month: "short", day: "numeric" })
    : null;
  // Some originals only fail while being sent, so a fresh count lists them as
  // new again: keep showing what the last run left out.
  const last_run =
    status?.state === "done" && status.library_id === targetId && status.skipped_files?.length
      ? status
      : null;
  const left_out = preview?.skipped_files?.length ? preview : last_run;
  const skipped = preview ? skippedText(t, (left_out ?? preview).skipped, icloud) : null;
  const binding = preview?.binding ?? null;
  const bound = preview?.mismatch ? binding : null;
  const day = (value: string) =>
    new Date(value).toLocaleDateString(lang, { month: "short", day: "numeric" });
  // From the cloud, so it stays right after the library moved to another Mac.
  const last =
    binding?.mine && binding.last_upload_at
      ? t("cu_row_last", { date: day(binding.last_upload_at), host: binding.host_name })
      : null;
  const sentences = (...parts: (string | null)[]) => parts.filter(Boolean).join(t("sentence_join"));

  const start = async () => {
    if (busy) return;
    setBusy(true);
    setStartError(null);
    try {
      setStatus(await cloudUploadApi.start(targetId));
      setWatched(true);
    } catch (e) {
      setStartError(failureOf(e));
      void refresh();
    } finally {
      setBusy(false);
    }
  };

  const cancel = async () => {
    setCancelling(true);
    try {
      setStatus(await cloudUploadApi.cancel());
    } catch (e) {
      setCancelling(false);
      toast(failureText(t, failureOf(e)));
    }
  };

  const show = () => {
    setWatched(running);
    // Counts may be old if the library changed while this page stayed open.
    if (!running) setAttempt((n) => n + 1);
    setOpen(true);
  };
  const close = () => {
    setOpen(false);
    setStartError(null);
  };

  const rebind = async () => {
    if (!bound) return;
    // Closed first: the confirmation belongs on top of Settings, not this.
    close();
    const yes = await ask({
      title: t("cu_rebind_t", { local: localName }),
      message: t("cu_rebind_b", { name, library: bound.library_name }),
      confirmLabel: t("cu_rebind_ok"),
    });
    if (yes) {
      try {
        await cloudUploadApi.rebind(targetId);
        toast(t("cu_rebound"), "success");
        setPreview(null);
        setAttempt((n) => n + 1);
      } catch (e) {
        toast(failureText(t, failureOf(e)));
      }
    }
    setWatched(false);
    setOpen(true);
  };

  const progress = () => {
    if (!status || status.phase === "preparing") return t("cu_preparing");
    if (status.phase === "committing") return t("cu_committing", { name });
    return t("cu_progress", {
      done: status.files_done.toLocaleString(),
      total: status.files_total.toLocaleString(),
    });
  };

  // --- row ------------------------------------------------------------------

  let description: string;
  let action = t("cu_upload");
  let disabled = false;
  if (running) {
    description = t("cu_row_running", { progress: progress() });
    action = t("cu_show");
  } else if (bound) {
    description = t("cu_row_bound", { name, library: bound.library_name });
    action = t("cu_view");
  } else if (unfinished) {
    description = t("cu_row_unfinished", {
      reason: interrupted ? "" : failureText(t, unfinished),
    }).trim();
    action = t(interrupted ? "cu_continue_more" : "cu_retry_more");
  } else if (previewError) {
    description = failureText(t, previewError);
    action = t(multiple ? "cu_choose" : "cu_retry");
  } else if (!preview || !counts) {
    description = t("cu_row_checking");
    disabled = !multiple;
  } else if (upToDate) {
    description = last ? sentences(last, t("cu_row_up_to_date")) : t("cu_row_current", { name });
    // Skipped images keep the row openable, so their list can be read.
    const listed = !!left_out?.skipped_files?.length;
    action = t(multiple ? "cu_choose" : listed ? "cu_view" : "cu_current");
    disabled = !multiple && !listed;
  } else if (preview.first) {
    description = sentences(t("cu_row_never"), t("cu_row_first", { name }));
  } else {
    const items = countParts(t, counts, true);
    description = last
      ? sentences(last, t("cu_row_pending", { items }))
      : since
        ? t("cu_row_new_since", { items, date: since })
        : t("cu_row_new", { items });
    action = t("cu_upload_new");
  }

  // --- dialog ---------------------------------------------------------------

  const select = (
    <label className="cu-field">
      <span>{t("cu_to")}</span>
      <select
        value={targetId}
        onChange={(e) => {
          setStartError(null);
          setWatched(false);
          setPicked(e.target.value);
        }}
      >
        {clouds.map((library) => (
          <option key={library.id} value={library.id}>{library.name}</option>
        ))}
      </select>
    </label>
  );
  // A first upload always says where it goes.
  const picker = multiple && select;
  const warning = (text: string | null) =>
    text && (
      <div className="rm-callout warn">
        <Icon name="warning" size="sm" />
        <span>{text}</span>
      </div>
    );
  const note = (text: string) => (
    <div className="rm-callout info">
      <Icon name="info" size="sm" />
      <span>{text}</span>
    </div>
  );
  const ok = (text: string) => (
    <div className="cu-ok">
      <Icon name="check" size="sm" />
      <span>{text}</span>
    </div>
  );

  let title: string;
  let body: JSX.Element;
  let onSubmit = () => {};
  if (running) {
    title = t("cu_running_t", { name });
    const uploading = status.phase === "uploading";
    const percent = status.phase === "committing"
      ? 100
      : uploading && status.bytes_total > 0
        ? Math.min(100, (status.bytes_done / status.bytes_total) * 100)
        : 0;
    body = (
      <>
        <p>{t("cu_running_b")}</p>
        <div className="cu-progress">
          <div className="cu-progress-text">
            <span role="status">{cancelling ? t("cu_cancelling") : progress()}</span>
            {uploading && status.bytes_total > 0 && (
              <b>
                {t("cu_bytes", bytesOf(status.bytes_done, status.bytes_total))}
              </b>
            )}
          </div>
          <div
            className="cu-bar"
            role="progressbar"
            aria-label={t("cu_running_t", { name })}
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={Math.round(percent)}
          >
            <i style={{ width: `${percent}%` }} />
          </div>
        </div>
        <div className="modal-actions">
          <Button onClick={close}>{t("cu_background")}</Button>
          <Button
            className="cu-cancel"
            disabled={cancelling || status.phase === "committing"}
            onClick={() => void cancel()}
          >
            {t("cancel")}
          </Button>
        </div>
      </>
    );
  } else if (watched && ended?.state === "done") {
    title = t("cu_done_t");
    const sent = ended.counts ? countParts(t, ended.counts) : "";
    const left = skippedText(t, ended.skipped, icloud);
    onSubmit = () => {
      // Closed first: the confirmation belongs on top of Settings, not this.
      close();
      void confirmSwitch("cloud", name).then((yes) => yes && shellAction(`open-cloud/${targetId}`));
    };
    body = (
      <>
        <p>
          {sent
            ? t("cu_done_b", { items: sent, name, count: total(ended.counts!) })
            : t("cu_done_nothing")}
        </p>
        {warning(left)}
        <SkippedList files={ended.skipped_files} total={ended.skipped.images} />
        {!left && !!ended.counts?.images && ok(t("cu_done_checked"))}
        <div className="modal-actions">
          <Button onClick={close}>{t("cu_done_btn")}</Button>
          <Button type="submit" variant="primary">{t("cu_open", { name })}</Button>
        </div>
      </>
    );
  } else if (watched && ended?.state === "cancelled") {
    title = t("cu_cancelled_t");
    onSubmit = () => setWatched(false);
    body = (
      <>
        <p>{t("cu_cancelled_b", { name })}</p>
        <div className="modal-actions">
          <Button onClick={close}>{t("close")}</Button>
          <Button type="submit" variant="primary">{t("cu_again")}</Button>
        </div>
      </>
    );
  } else if (bound) {
    title = t("cu_bound_t");
    const time = new Date(bound.last_upload_at ?? bound.first_bound_at).toLocaleString(lang, {
      dateStyle: "medium",
      timeStyle: "short",
    });
    body = (
      <>
        {picker}
        <div role="alert">
          {warning(t("cu_bound_b", {
            name,
            library: bound.library_name,
            host: bound.host_name,
            time,
          }))}
        </div>
        <p>{t("cu_bound_hint")}</p>
        <div className="modal-actions">
          <Button onClick={close}>{t("cancel")}</Button>
          <Button variant="primary" onClick={() => void rebind()}>{t("cu_rebind")}</Button>
        </div>
      </>
    );
  } else if (unfinished) {
    title = t("cu_failed_t");
    onSubmit = () => void start();
    body = (
      <>
        {picker}
        {interrupted
          ? <p>{t("cu_interrupted")}</p>
          : <div role="alert">{warning(failureText(t, unfinished))}</div>}
        <div className="modal-actions">
          <Button onClick={close}>{t("close")}</Button>
          <Button type="submit" variant="primary" disabled={busy}>
            {t(interrupted ? "cu_continue" : "cu_retry")}
          </Button>
        </div>
      </>
    );
  } else if (!preview || !counts) {
    title = t("cu_row_t", { name });
    onSubmit = () => setAttempt((n) => n + 1);
    body = (
      <>
        {picker}
        {previewError ? (
          <div role="alert">{warning(failureText(t, previewError))}</div>
        ) : (
          <div className="settings-status" role="status">
            <span className="spinner" />
            {t("cu_row_checking")}
          </div>
        )}
        <div className="modal-actions">
          <Button onClick={close}>{t("cancel")}</Button>
          {previewError && <Button type="submit" variant="primary">{t("cu_retry")}</Button>}
        </div>
      </>
    );
  } else {
    const items = total(counts);
    title = preview.first && !upToDate ? t("cu_first_t", { name: localName }) : t("cu_new_t");
    if (!upToDate) onSubmit = () => void start();
    body = (
      <>
        <p>
          {upToDate
            ? t("cu_current_b")
            : preview.first
              ? t("cu_first_b", { count: counts.images, images: counts.images.toLocaleString() })
              : since
                ? t("cu_new_b_since", { items: countParts(t, counts), date: since, count: items })
                : t("cu_new_b", { items: countParts(t, counts), count: items })}
        </p>
        {preview.first && !upToDate ? select : picker}
        {!preview.first && ok(t("cu_new_keeps", { name }))}
        {note(preview.first
          ? sentences(t("cu_one_way"), t("cu_first_note"))
          : t("cu_new_note"))}
        {preview.first && !upToDate && preview.single_source && (
          <p>{t("cu_will_bind", { library: localName })}</p>
        )}
        {preview.first && !upToDate && !preview.single_source && binding && !binding.mine
          && warning(t("cu_will_merge", { library: binding.library_name }))}
        {warning(skipped)}
        <SkippedList files={left_out?.skipped_files} total={left_out?.skipped.images ?? 0} />
        <div className="modal-actions">
          <Button onClick={close}>{t("cancel")}</Button>
          <Button type="submit" variant="primary" disabled={upToDate || busy}>
            {upToDate
              ? t("cu_current")
              : preview.first
                ? t("cu_confirm")
                : part(t, "cu_confirm_n", items)}
          </Button>
        </div>
      </>
    );
  }

  return (
    <>
      <div className="rm-row">
        <Icon name="cloudUpload" size="sm" />
        <div className="rm-row-text">
          <b>{t("cu_row_t", { name })}</b>
          <span>{description}</span>
          {!running && !unfinished && skipped && <span className="cu-warn">{skipped}</span>}
        </div>
        <Button size="sm" disabled={disabled} onClick={show}>{action}</Button>
      </div>
      {open && (
        <Dialog title={title} onClose={close} onSubmit={onSubmit} className="cu-dialog">
          {body}
        </Dialog>
      )}
    </>
  );
}
