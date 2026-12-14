import { useEffect, useState } from "react";
import { createPortal } from "react-dom";
import {
  api,
  type BatchRecordEdit,
  type BatchRecordSummary,
  DEFAULT_MODEL,
  type ImageRow,
  type ProviderId,
} from "../api";
import { useI18n } from "../i18n";
import { useProviders } from "../useProviders";
import { useSeries } from "../seriesStore";
import { useBackLayer } from "../backStack";
import { AspectShape } from "./ComposerControls";
import { useConfirm } from "./ConfirmDialog";
import LibraryPickerModal from "./LibraryPickerModal";
import ModelMenu from "./ModelMenu";
import ReferenceTray from "./ReferenceTray";
import SeriesField from "./SeriesField";
import { useToast } from "./Toast";
import { Button } from "./ui/Button";
import Segmented from "./ui/Segmented";

type RealStatus = "success" | "blocked" | "error";
const STATUSES: RealStatus[] = ["success", "blocked", "error"];
type TextMode = "keep" | "replace" | "append";

// Edit the newest record of every selected image at once. Every field starts
// as "keep": it shows the shared value, or "Multiple values". Only fields the
// user changes are sent; the backend updates just those columns in one
// transaction and skips images without a record.
export default function BatchRecordModal({
  imageIds,
  onClose,
  onSaved,
}: {
  imageIds: number[];
  onClose: () => void;
  /** After a save; the touched series have already been reloaded. */
  onSaved: () => void;
}) {
  const { t } = useI18n();
  const toast = useToast();
  const askConfirm = useConfirm();
  const seriesStore = useSeries();
  const { providers } = useProviders();
  useBackLayer(true, onClose);

  const [summary, setSummary] = useState<BatchRecordSummary | null>(null);
  const [loadErr, setLoadErr] = useState<string | null>(null);
  const [changed, setChanged] = useState<Set<string>>(new Set());
  const [promptMode, setPromptMode] = useState<TextMode>("keep");
  const [prompt, setPrompt] = useState("");
  const [provider, setProvider] = useState<ProviderId>("vertex");
  const [model, setModel] = useState(DEFAULT_MODEL);
  const [aspectRatio, setAspectRatio] = useState("1:1");
  const [resolution, setResolution] = useState("1K");
  const [status, setStatus] = useState<RealStatus>("success");
  const [seriesId, setSeriesId] = useState<number | null>(null);
  const [inputMode, setInputMode] = useState<TextMode>("keep");
  const [inputs, setInputs] = useState<ImageRow[]>([]);
  // The records' shared inputs (when they all have the same list).
  const [sharedInputs, setSharedInputs] = useState<ImageRow[]>([]);
  const [picker, setPicker] = useState(false);
  const [saving, setSaving] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    api
      .batchRecordSummary(imageIds)
      .then(async (s) => {
        if (!alive) return;
        setSummary(s);
        const f = s.fields;
        if (f.provider.value) setProvider(f.provider.value);
        if (f.model.value) setModel(f.model.value);
        if (f.aspectRatio.value) setAspectRatio(f.aspectRatio.value);
        if (f.resolution.value) setResolution(f.resolution.value);
        const st = f.status.value;
        if (st === "success" || st === "blocked" || st === "error") setStatus(st);
        setSeriesId(f.seriesId.value ?? null);
        if (!f.prompt.mixed) setPrompt(f.prompt.value ?? "");
        // Shared inputs seed "Replace with".
        const ids = f.inputIds.value ?? [];
        if (!f.inputIds.mixed && ids.length) {
          const { images } = await api.lookupImages(ids);
          if (alive) setSharedInputs(images);
        }
      })
      .catch((e) => alive && setLoadErr((e as Error).message));
    return () => {
      alive = false;
    };
  }, [imageIds]);

  const mark = (field: string) => setChanged((c) => (c.has(field) ? c : new Set(c).add(field)));
  const keep = (field: string) =>
    setChanged((c) => {
      const next = new Set(c);
      next.delete(field);
      return next;
    });

  const allModels = providers.flatMap((p) => p.models);
  const aspectRatios = [...new Set(allModels.flatMap((m) => m.aspectRatios))];
  const resolutions = [...new Set(allModels.flatMap((m) => m.resolutions))];

  const fieldHead = (
    field: string,
    label: string,
    mixed: boolean,
    shown?: string | null,
    isChanged = changed.has(field),
    onKeep = () => keep(field),
  ) => (
    <div className="field-head batch-field-head">
      <label>{label}</label>
      {isChanged ? (
        <button type="button" className="link-btn small" onClick={onKeep}>
          {t("batch_keep")}
        </button>
      ) : (
        <span className="muted small">
          {mixed ? t("batch_mixed") : shown ? `${t("batch_unchanged")} · ${shown}` : t("batch_unchanged")}
        </span>
      )}
    </div>
  );

  const body = (): BatchRecordEdit => {
    const out: BatchRecordEdit = { imageIds };
    if (promptMode !== "keep") out.prompt = { mode: promptMode, text: prompt };
    if (changed.has("model")) {
      out.model = model;
      out.provider = provider;
    }
    if (changed.has("aspectRatio")) out.aspectRatio = aspectRatio;
    if (changed.has("resolution")) out.resolution = resolution;
    if (changed.has("status")) out.status = status;
    if (changed.has("seriesId")) out.seriesId = seriesId;
    if (inputMode !== "keep") out.inputs = { mode: inputMode, imageIds: inputs.map((i) => i.id) };
    return out;
  };

  const dirty = promptMode !== "keep" || inputMode !== "keep" || changed.size > 0;

  const save = async () => {
    if (!summary || !dirty) return;
    if (summary.noRecord > 0) {
      const ok = await askConfirm({
        message: t("batch_edit_skip_confirm", { n: summary.noRecord, m: summary.records }),
        confirmLabel: t("save"),
        // Above this modal (same overlay layer otherwise).
        aboveViewer: true,
      });
      if (!ok) return;
    }
    setSaving(true);
    setErr(null);
    try {
      const res = await api.batchEditRecords(body());
      // Only the series whose records changed (versions depend on prompt,
      // params and inputs).
      if (res.series.length) void seriesStore.reload(res.series);
      toast(t("batch_edit_done", { n: res.updated }), "success");
      onSaved();
      onClose();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setSaving(false);
    }
  };

  const f = summary?.fields;
  const modeOptions = (append: string) => [
    { value: "keep" as const, label: t("batch_keep") },
    { value: "replace" as const, label: t("batch_replace") },
    { value: "append" as const, label: append },
  ];

  return createPortal(
    <div
      className="overlay"
      role="dialog"
      aria-modal="true"
      aria-label={t("batch_edit_title")}
      onPointerDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
      onDragEnter={(e) => e.stopPropagation()}
      onDragOver={(e) => {
        e.preventDefault();
        e.stopPropagation();
      }}
      onDragLeave={(e) => e.stopPropagation()}
      onDrop={(e) => {
        e.preventDefault();
        e.stopPropagation();
      }}
    >
      <div className="modal import-modal batch-record-modal" onClick={(e) => e.stopPropagation()}>
        <div className="import-head">
          <h3 className="mt-0">{t("batch_edit_title")}</h3>
          <p className="muted small">
            {summary
              ? t("batch_edit_desc", { n: summary.records }) +
                (summary.noRecord ? ` ${t("batch_edit_skip_note", { n: summary.noRecord })}` : "")
              : loadErr
                ? t("load_error", { msg: loadErr })
                : t("loading")}
          </p>
        </div>

        {f && (
          <div className="import-body">
            <div className="import-col">
              <div>
                {fieldHead("prompt", t("prompt"), f.prompt.mixed, null, promptMode !== "keep", () => setPromptMode("keep"))}
                <Segmented
                  value={promptMode}
                  onChange={setPromptMode}
                  options={modeOptions(t("batch_append_end"))}
                />
                <textarea
                  className="import-prompt"
                  aria-label={t("prompt")}
                  value={promptMode === "keep" ? (f.prompt.mixed ? "" : f.prompt.value ?? "") : prompt}
                  placeholder={
                    promptMode === "keep"
                      ? f.prompt.mixed ? t("batch_mixed") : ""
                      : promptMode === "append" ? t("batch_append_placeholder") : t("prompt_placeholder")
                  }
                  readOnly={promptMode === "keep"}
                  onChange={(e) => setPrompt(e.target.value)}
                />
              </div>

              <div>
                {fieldHead("inputs", t("batch_inputs"), f.inputIds.mixed,
                  f.inputIds.mixed ? null : t("batch_n_images", { n: (f.inputIds.value ?? []).length }),
                  inputMode !== "keep", () => setInputMode("keep"))}
                <Segmented
                  value={inputMode}
                  onChange={(m) => {
                    setInputMode(m);
                    // "Replace with" starts from the shared list; "Append" from nothing.
                    setInputs(m === "replace" ? sharedInputs : []);
                  }}
                  options={modeOptions(t("batch_append_inputs"))}
                />
                {inputMode !== "keep" && (
                  <ReferenceTray
                    tray={inputs}
                    onAdd={(imgs) =>
                      setInputs((prev) => [...prev, ...imgs.filter((i) => !prev.some((p) => p.id === i.id))])
                    }
                    onRemove={(id) => setInputs((prev) => prev.filter((i) => i.id !== id))}
                    onMove={(from, to) =>
                      setInputs((prev) => {
                        const next = [...prev];
                        const [item] = next.splice(from, 1);
                        next.splice(to, 0, item);
                        return next;
                      })
                    }
                    action={
                      <Button size="sm" variant="ghost" icon="pickFromLibrary" onClick={() => setPicker(true)}>
                        {t("pick_from_library")}
                      </Button>
                    }
                  />
                )}
              </div>
            </div>

            <div className="import-col">
              <div>
                {fieldHead("model", t("model"), f.model.mixed || f.provider.mixed, f.model.value)}
                <ModelMenu
                  provider={provider}
                  model={model}
                  providers={providers}
                  onChange={(choice) => {
                    setProvider(choice.provider);
                    setModel(choice.model);
                    mark("model");
                  }}
                />
              </div>
              <div>
                {fieldHead("resolution", t("resolution"), f.resolution.mixed, f.resolution.value)}
                <Segmented
                  value={changed.has("resolution") || !f.resolution.mixed ? resolution : ("" as string)}
                  onChange={(v) => {
                    setResolution(v);
                    mark("resolution");
                  }}
                  options={resolutions.map((r) => ({ value: r, label: r }))}
                />
              </div>
              <div>
                {fieldHead("aspectRatio", t("aspect"), f.aspectRatio.mixed, f.aspectRatio.value)}
                <div className="aspect-row">
                  {aspectRatios.map((r) => {
                    const on = (changed.has("aspectRatio") || !f.aspectRatio.mixed) && aspectRatio === r;
                    return (
                      <button
                        key={r}
                        type="button"
                        className={`aspect-btn${on ? " on" : ""}`}
                        aria-label={`${t("aspect")} ${r}`}
                        aria-pressed={on}
                        onClick={() => {
                          setAspectRatio(r);
                          mark("aspectRatio");
                        }}
                        title={r}
                      >
                        <span className="aspect-box"><AspectShape ratio={r} /></span>
                        <span className="aspect-label">{r}</span>
                      </button>
                    );
                  })}
                </div>
              </div>
              <div>
                {fieldHead("status", t("add_history_status"), f.status.mixed,
                  f.status.value ? t(`status_${f.status.value}`) : null)}
                <Segmented
                  value={changed.has("status") || !f.status.mixed ? status : ("" as RealStatus)}
                  onChange={(v) => {
                    setStatus(v);
                    mark("status");
                  }}
                  options={STATUSES.map((st) => ({ value: st, label: t(`status_${st}`) }))}
                />
              </div>
              <div>
                {fieldHead("seriesId", t("series_series"), f.seriesId.mixed)}
                <SeriesField
                  context="record"
                  value={changed.has("seriesId") || !f.seriesId.mixed ? seriesId : null}
                  onChange={(id) => {
                    setSeriesId(id);
                    mark("seriesId");
                  }}
                />
              </div>
            </div>
          </div>
        )}

        <div className="import-foot">
          <div className="import-foot-msg">
            {err && <span className="notice error small">{err}</span>}
          </div>
          <Button onClick={onClose}>{t("cancel")}</Button>
          <Button variant="primary" onClick={save} disabled={saving || !dirty || !summary?.records}>
            {saving ? t("saving") : t("batch_edit_save", { n: summary?.records ?? 0 })}
          </Button>
        </div>
      </div>
      {picker && (
        <LibraryPickerModal
          mode="multi"
          onPick={(img) => setInputs((prev) => (prev.some((i) => i.id === img.id) ? prev : [...prev, img]))}
          pickedIds={inputs.map((img) => img.id)}
          onUnpick={(img) => setInputs((prev) => prev.filter((i) => i.id !== img.id))}
          onClose={() => setPicker(false)}
        />
      )}
    </div>,
    document.body,
  );
}
