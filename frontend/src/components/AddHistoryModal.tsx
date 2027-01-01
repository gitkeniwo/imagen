import { useEffect, useState, useRef } from "react";
import { createPortal } from "react-dom";
import {
  api,
  DEFAULT_MODEL,
  Generation,
  ImageRow,
  imgThumbUrl,
  providerOf,
  ProviderId,
} from "../api";
import { useI18n } from "../i18n";
import { useProviders } from "../useProviders";
import { AspectShape } from "./ComposerControls";
import LibraryPickerModal from "./LibraryPickerModal";
import ReferenceTray from "./ReferenceTray";
import SeriesField from "./SeriesField";
import TagPicker from "./TagPicker";
import { isRefDrag, readImageDrag } from "../imageDrag";
import Icon from "./ui/Icon";
import ImageViewer from "./ImageViewer";
import { downloadImage } from "./GenerationCard";
import { pressable } from "../a11y";
import { useContextMenu } from "./ui/ContextMenu";
import { Button, IconButton } from "./ui/Button";
import Segmented from "./ui/Segmented";
import { useBackLayer } from "../backStack";
import { enqueueUpload } from "../uploadQueue";
import ModelMenu from "./ModelMenu";
import { displayName } from "../displayName";

// Drafts have their own editor (DraftEditorModal); this form only logs results.
type Kind = "vertex" | "manual";
const KINDS: Kind[] = ["vertex", "manual"];
type RealStatus = "success" | "blocked" | "error";
const REAL_STATUSES: RealStatus[] = ["success", "blocked", "error"];

function initialStatus(existing?: Generation): RealStatus {
  const s = existing?.status;
  return s === "success" || s === "blocked" || s === "error" ? s : "success";
}

// ISO timestamp -> value for <input type="datetime-local"> (local time, no tz).
function toLocalInputValue(iso: string): string {
  const d = new Date(iso);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(
    d.getHours(),
  )}:${pad(d.getMinutes())}`;
}

// Add or edit a manually-logged history record (or, in edit mode, any
// existing record). `existing` switches the modal into edit mode: fields are
// pre-filled and saving calls the update endpoint instead of create.
// `duplicate` pre-fills like edit mode but always creates a new record with the
// current timestamp (used to log a batch of outputs that share one prompt).
export default function AddHistoryModal({
  existing,
  duplicate,
  initialOutput,
  onClose,
  onSaved,
}: {
  existing?: Generation;
  duplicate?: Generation;
  /** New record only: pre-fill the output image ("Create record…"). */
  initialOutput?: ImageRow;
  onClose: () => void;
  onSaved: () => void;
}) {
  const { t } = useI18n();
  const { open: openContextMenu } = useContextMenu();
  const [viewing, setViewing] = useState<ImageRow | null>(null);
  // Source record to pre-fill from: an explicit edit target, else a duplicate.
  // createdAt is only carried over in true edit mode, not when duplicating.
  const src = existing ?? duplicate;
  const [prompt, setPrompt] = useState(src?.prompt ?? "");
  const { providers, enabled: enabledProviders } = useProviders();
  // Logged records may belong to any provider, on or off, so the choices
  // come from the whole catalog rather than the enabled ones.
  const [provider, setProvider] = useState<ProviderId>(
    src ? providerOf(src) : enabledProviders[0]?.id ?? "vertex",
  );
  const allModels = providers.flatMap((p) => p.models);
  const aspectRatios = [...new Set(allModels.flatMap((m) => m.aspectRatios))];
  const resolutions = [...new Set(allModels.flatMap((m) => m.resolutions))];
  const [model, setModel] = useState(src?.model ?? DEFAULT_MODEL);
  const [aspectRatio, setAspectRatio] = useState(src?.aspect_ratio ?? "1:1");
  const [resolution, setResolution] = useState(src?.resolution ?? "1K");
  const [kind, setKind] = useState<Kind>(
    src ? src.source : "manual",
  );
  const [status, setStatus] = useState<RealStatus>(initialStatus(src));
  const [errorMessage, setErrorMessage] = useState(src?.error_message ?? "");
  const [createdAt, setCreatedAt] = useState(
    existing ? toLocalInputValue(existing.created_at) : "",
  );
  const [inputImages, setInputImages] = useState<ImageRow[]>(src?.inputs ?? []);
  // Duplicating logs a new output, so the source image and note start empty
  // instead of being carried over. Tags are kept: a replacement output usually
  // shares the same tags, so re-picking them each time is just busywork.
  const [outputImages, setOutputImages] = useState<ImageRow[]>(
    duplicate ? [] : src?.outputImage ? [src.outputImage] : initialOutput ? [initialOutput] : [],
  );
  const [outputNote, setOutputNote] = useState(
    duplicate ? "" : (src?.outputImage ?? initialOutput)?.note ?? "",
  );
  const [outputTagIds, setOutputTagIds] = useState<number[]>(
    ((src?.outputImage ?? initialOutput)?.tags ?? []).map((tg) => tg.id),
  );
  const [seriesId, setSeriesId] = useState<number | null>(src?.series_id ?? null);
  const [seriesTouched, setSeriesTouched] = useState(false);
  const [outputUploading, setOutputUploading] = useState(0);
  const outputBusy = outputUploading > 0;
  const [outputDrag, setOutputDrag] = useState(false);
  const [saving, setSaving] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [picker, setPicker] = useState<"input" | "output" | null>(null);
  useBackLayer(true, onClose);

  const isCreate = !existing;

  // Picked output images: view, download or deselect. Deselecting only drops
  // the pick from this form, so it is neither destructive nor confirmed.
  const openOutputMenu = (img: ImageRow, trigger: HTMLElement, x: number, y: number) => {
    openContextMenu({
      x,
      y,
      trigger,
      images: [img],
      quickActions: [
        { icon: "view", label: t("open_viewer"), onSelect: () => setViewing(img) },
        {
          icon: "removeFromRefs",
          label: t("unselect_image"),
          onSelect: () => removeOutput(img.id),
        },
        { icon: "download", label: t("download"), onSelect: () => downloadImage(img) },
      ],
      sections: [],
      ariaLabel: t("image_menu"),
    });
  };

  const addInputImage = (img: ImageRow) =>
    setInputImages((prev) => (prev.some((i) => i.id === img.id) ? prev : [...prev, img]));

  // Append an output image. In create mode multiple outputs are allowed
  // (each becomes its own record on save); in edit mode only one is kept.
  const addOutput = (img: ImageRow) => {
    setOutputImages((prev) => {
      if (prev.some((i) => i.id === img.id)) return prev;
      return isCreate ? [...prev, img] : [img];
    });
  };

  // Seed the shared note/tags from a newly added image, but only when the user
  // hasn't set any yet. This surfaces a picked image's metadata on first add
  // while preserving an existing selection when the output is swapped (e.g. on
  // duplicate, removing the inherited output and adding a replacement must not
  // wipe the inherited tags).
  const seedMetaIfEmpty = (img: ImageRow) => {
    if (outputNote.trim() !== "" || outputTagIds.length > 0) return;
    setOutputNote(img.note ?? "");
    setOutputTagIds((img.tags ?? []).map((tg) => tg.id));
  };

  // Re-seed the shared note/tags from a picked image (used when picking from
  // the library so the chosen image's existing note/tags are surfaced).
  const pickOutput = (img: ImageRow) => {
    addOutput(img);
    seedMetaIfEmpty(img);
  };

  const removeOutput = (id: number) => {
    setOutputImages((prev) => prev.filter((i) => i.id !== id));
  };

  // Uploads settle later: seed from the note/tags as they are by then.
  const seedRef = useRef(seedMetaIfEmpty);
  seedRef.current = seedMetaIfEmpty;

  const uploadOutput = (files: FileList | null, dropped = false) => {
    const list = Array.from(files ?? []).filter((f) => f.type.startsWith("image/"));
    if (!list.length) return;
    setOutputUploading((n) => n + 1);
    enqueueUpload(list, {
      kind: "library",
      reversed: dropped,
      onSettle: ({ images, first }) => {
        if (first) setOutputUploading((n) => n - 1);
        // Surface the first uploaded image's note/tags, unless the user already
        // has a selection (see seedMetaIfEmpty).
        if (images[0]) seedRef.current(images[0]);
        images.forEach((im) => addOutput(im));
      },
    });
  };

  const moveInput = (from: number, to: number) => {
    setInputImages((prev) => {
      const next = [...prev];
      const [item] = next.splice(from, 1);
      next.splice(to, 0, item);
      return next;
    });
  };

  // Apply the shared note/tags to a single output image.
  const applyNoteAndTags = async (img: ImageRow) => {
    const current = (img.tags ?? []).map((tg) => tg.id);
    const added = outputTagIds.filter((x) => !current.includes(x));
    const removed = current.filter((x) => !outputTagIds.includes(x));
    if (added.length) await api.batchTag([img.id], added, "add");
    if (removed.length) await api.batchTag([img.id], removed, "remove");
    const trimmedNote = outputNote.trim();
    if (trimmedNote !== (img.note ?? "")) {
      await api.patchImage(img.id, { note: trimmedNote });
    }
  };

  const save = async () => {
    const finalStatus: RealStatus = status;
    if (finalStatus === "success" && outputImages.length === 0) {
      setErr(t("add_history_need_output"));
      return;
    }
    setSaving(true);
    setErr(null);
    try {
      const base = {
        prompt,
        provider,
        model,
        aspectRatio,
        resolution,
        status: finalStatus,
        source: kind,
        errorMessage: errorMessage.trim() || null,
        inputImageIds: inputImages.map((i) => i.id),
        createdAt: createdAt ? new Date(createdAt).toISOString() : null,
        ...(isCreate || seriesTouched ? { seriesId } : {}),
      };
      if (existing) {
        const out = outputImages[0];
        await api.updateGeneration(existing.id, { ...base, outputImageId: out?.id ?? null });
        if (out) await applyNoteAndTags(out);
      } else {
        // Create: one record per output image (same prompt/inputs), so a batch
        // of N same-prompt outputs becomes N records. No output → one record.
        const targets = outputImages.length ? outputImages : [null];
        for (const out of targets) {
          await api.createManualGeneration({ ...base, outputImageId: out?.id ?? null });
          if (out) await applyNoteAndTags(out);
        }
      }
      onSaved();
      onClose();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setSaving(false);
    }
  };

  // Cmd/Ctrl+Enter saves, mirroring the generate composer. Ignored while the
  // library picker is open, so browsing it doesn't accidentally submit.
  useEffect(() => {
    if (picker) return;
    const onKey = (e: KeyboardEvent) => {
      if (!(e.metaKey || e.ctrlKey) || e.key !== "Enter") return;
      e.preventDefault();
      if (!saving) void save();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [picker, saving, save]);

  return createPortal(
    <div
      className="overlay"
      role="dialog"
      aria-modal="true"
      onPointerDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
      onDragEnter={(e) => { e.stopPropagation(); }}
      onDragOver={(e) => { e.preventDefault(); e.stopPropagation(); }}
      onDragLeave={(e) => { e.stopPropagation(); }}
      onDrop={(e) => { e.preventDefault(); e.stopPropagation(); }}
    >
      <div className="modal import-modal" onClick={(e) => e.stopPropagation()}>
        <div className="import-head">
          <h3 className="mt-0">
            {existing ? t("edit_history_title") : t("add_history_title")}
          </h3>
          <p className="muted small">
            {existing ? t("edit_history_desc") : t("add_history_desc")}
          </p>
        </div>

        <div className="import-body">
          {/* Images: what came out, what went in. */}
          <div className="import-col">
            <div>
              <div className="field-head">
                <label>{t("add_history_output")}</label>
                {(isCreate || outputImages.length === 0) && (
                  <Button size="sm" variant="ghost" icon="pickFromLibrary" onClick={() => setPicker("output")}>
                    {t("pick_from_library")}
                  </Button>
                )}
              </div>
              <div
                className={`tray dropzone-wrap${outputDrag ? " drag" : ""}`}
                onDragOver={(e) => {
                  if (!isRefDrag(e.dataTransfer)) return;
                  e.preventDefault();
                  e.dataTransfer.dropEffect = "copy";
                  setOutputDrag(true);
                }}
                onDragLeave={() => setOutputDrag(false)}
                onDrop={(e) => {
                  if (!isRefDrag(e.dataTransfer)) return;
                  e.preventDefault();
                  e.stopPropagation();
                  setOutputDrag(false);
                  const picked = readImageDrag(e.dataTransfer);
                  if (picked) pickOutput(picked);
                  else uploadOutput(e.dataTransfer.files, true);
                }}
              >
                {outputImages.map((im) => (
                  <div className="chip" key={im.id} title={displayName(im, t)}>
                    <img
                      src={imgThumbUrl(im)}
                      alt={displayName(im, t)}
                      draggable={false}
                      {...pressable(
                        () => setViewing(im),
                        (trigger, x, y) => openOutputMenu(im, trigger, x, y),
                      )}
                    />
                    <IconButton
                      className="x"
                      variant="overlay"
                      icon="close"
                      label={t("remove_ref")}
                      onClick={() => removeOutput(im.id)}
                    />
                  </div>
                ))}
                {(isCreate || outputImages.length === 0) && (
                  <label className={`dropzone${outputImages.length === 0 ? " dropzone-tall" : ""}${outputDrag ? " drag" : ""}`}>
                    {outputBusy ? <span className="spinner" /> : (
                      <span className="dropzone-label">
                        <Icon name="upload" />
                        {t("tray_upload")}
                      </span>
                    )}
                    <input
                      type="file"
                      accept="image/*"
                      multiple={isCreate}
                      hidden
                      onChange={(e) => {
                        uploadOutput(e.target.files);
                        e.target.value = "";
                      }}
                    />
                  </label>
                )}
              </div>
            </div>

            {outputImages.length > 0 && (
              <div className="import-pair">
                <div>
                  <label>{t("note_label")}</label>
                  <textarea
                    rows={2}
                    className="import-note"
                    value={outputNote}
                    placeholder={t("note_placeholder")}
                    onChange={(e) => setOutputNote(e.target.value)}
                  />
                </div>
                <div>
                  <label>{t("tags_label")}</label>
                  <TagPicker selected={outputTagIds} onChange={setOutputTagIds} />
                </div>
              </div>
            )}

            <ReferenceTray
              tray={inputImages}
              onAdd={(imgs) => imgs.forEach(addInputImage)}
              onRemove={(id) => setInputImages((prev) => prev.filter((i) => i.id !== id))}
              onMove={moveInput}
              action={
                <Button size="sm" variant="ghost" icon="pickFromLibrary" onClick={() => setPicker("input")}>
                  {t("pick_from_library")}
                </Button>
              }
            />

            <div className="import-pair">
              <div>
                <label>{t("model")}</label>
                <ModelMenu
                  provider={provider}
                  model={model}
                  providers={providers}
                  onChange={(choice) => {
                    setProvider(choice.provider);
                    setModel(choice.model);
                  }}
                />
              </div>
              <div>
                <label>{t("resolution")}</label>
                <Segmented
                  value={resolution}
                  onChange={setResolution}
                  options={resolutions.map((r) => ({ value: r, label: r }))}
                />
              </div>
            </div>

            <div>
              <label>{t("aspect")}</label>
              <div className="aspect-row">
                {aspectRatios.map((r) => (
                  <button
                    key={r}
                    type="button"
                    className={`aspect-btn${aspectRatio === r ? " on" : ""}`}
                    aria-label={`${t("aspect")} ${r}`}
                    aria-pressed={aspectRatio === r}
                    onClick={() => setAspectRatio(r)}
                    title={r}
                  >
                    <span className="aspect-box"><AspectShape ratio={r} /></span>
                    <span className="aspect-label">{r}</span>
                  </button>
                ))}
              </div>
            </div>
          </div>

          {/* Prompt and the record metadata. */}
          <div className="import-col">
            <div>
              <label>{t("prompt")}</label>
              <textarea
                className="import-prompt"
                value={prompt}
                placeholder={t("prompt_placeholder")}
                onChange={(e) => setPrompt(e.target.value)}
              />
            </div>

            <div className="import-pair">
              <div>
                <label>{t("add_history_kind")}</label>
                <Segmented
                  value={kind}
                  onChange={setKind}
                  options={KINDS.map((k) => ({
                    value: k,
                    label: k === "vertex" ? t("hist_filter_vertex") : t("hist_filter_manual"),
                    icon: k === "vertex" ? "generated" : "imported",
                  }))}
                />
              </div>
              <div>
                <label>{t("add_history_status")}</label>
                <Segmented
                  value={status}
                  onChange={setStatus}
                  options={REAL_STATUSES.map((st) => ({ value: st, label: t(`status_${st}`) }))}
                />
              </div>
            </div>

            {(status === "blocked" || status === "error") && (
              <div>
                <label>{t("add_history_error_message")}</label>
                <textarea value={errorMessage} onChange={(e) => setErrorMessage(e.target.value)} />
              </div>
            )}

            <div>
              <label>{t("add_history_created_at")}</label>
              <input
                type="datetime-local"
                value={createdAt}
                onChange={(e) => setCreatedAt(e.target.value)}
              />
            </div>

            <div>
              <label>{t("series_series")}</label>
              <SeriesField
                context="record"
                value={seriesId}
                onChange={(id) => {
                  setSeriesId(id);
                  setSeriesTouched(true);
                }}
              />
              {existing &&
                existing.series_id &&
                seriesTouched &&
                seriesId !== existing.series_id && (
                  <p className="series-edit-move-hint">{t("series_edit_move_hint")}</p>
                )}
            </div>
          </div>
        </div>

        <div className="import-foot">
          <div className="import-foot-msg">
            {err ? (
              <span className="notice error small">{err}</span>
            ) : (
              isCreate && outputImages.length > 1 && (
                <span className="muted small">{t("batch_output_hint", { n: outputImages.length })}</span>
              )
            )}
          </div>
          <Button onClick={onClose}>{t("cancel")}</Button>
          <Button
            variant="primary"
            onClick={save}
            disabled={saving}
            title={t("submit_shortcut_hint")}
          >
            {saving ? t("saving") : t("save")}
            <kbd className="kbd">⌘↵</kbd>
          </Button>
        </div>
      </div>
      {viewing && (
        <ImageViewer
          nested
          image={viewing}
          list={[viewing]}
          onClose={() => setViewing(null)}
          onAddToTray={addInputImage}
          trayIds={inputImages.map((img) => img.id)}
          onRemoveFromTray={(img) =>
            setInputImages((prev) => prev.filter((item) => item.id !== img.id))
          }
          onTagsChanged={() => {}}
        />
      )}

      {picker && (
        <LibraryPickerModal
          mode={picker === "input" || (picker === "output" && isCreate) ? "multi" : "single"}
          onPick={picker === "input" ? addInputImage : pickOutput}
          pickedIds={(picker === "input" ? inputImages : outputImages).map((img) => img.id)}
          onUnpick={(img) =>
            picker === "input"
              ? setInputImages((prev) => prev.filter((item) => item.id !== img.id))
              : removeOutput(img.id)
          }
          onClose={() => setPicker(null)}
        />
      )}
    </div>,
    document.body,
  );
}
