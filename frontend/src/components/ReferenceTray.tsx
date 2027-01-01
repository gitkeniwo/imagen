import { useRemote } from "../remote";
import { type ReactNode, type RefObject, useCallback, useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { api, ImageRow, imgThumbUrl } from "../api";
import { useI18n } from "../i18n";
import Icon from "./ui/Icon";
import { peekProps } from "./HoverPeek";
import { isImageDrag, isRefDrag, readImageDrag } from "../imageDrag";
import { Button, IconButton } from "./ui/Button";
import Menu from "./ui/Menu";
import { displayName } from "../displayName";
import { downloadImage } from "./GenerationCard";
import { useToast } from "./Toast";
import { enqueueUpload } from "../uploadQueue";
import { pressable } from "../a11y";
import {
  type ContextMenuSection,
  type ContextMenuQuickAction,
  useContextMenu,
} from "./ui/ContextMenu";

const UPLOAD_TYPES = new Set(["image/png", "image/jpeg", "image/jpg", "image/webp", "image/gif"]);
const UPLOAD_EXT = /\.(png|jpe?g|webp|gif)$/i;

const isSupportedUpload = (file: File) =>
  UPLOAD_TYPES.has((file.type || "").toLowerCase()) ||
  (!file.type && UPLOAD_EXT.test(file.name));

const isTextEntry = (el: HTMLElement | null) => {
  if (!el) return false;
  return (
    el.tagName === "INPUT" ||
    el.tagName === "TEXTAREA" ||
    el.tagName === "SELECT" ||
    el.isContentEditable
  );
};

export default function ReferenceTray({
  tray,
  onAdd,
  bindUploadTarget,
  onRemove,
  onMove,
  dropTarget,
  compact,
  onPickLibrary,
  onOpen,
  action,
  phone = false,
}: {
  tray: ImageRow[];
  onAdd: (imgs: ImageRow[]) => void;
  // Where uploads started now should land, if the owner can change meanwhile
  // (composer workspaces). Defaults to `onAdd`.
  bindUploadTarget?: () => (imgs: ImageRow[]) => void;
  onRemove: (id: number) => void;
  onMove: (from: number, to: number) => void;
  // Element that takes drops from anywhere on the page (the composer card).
  // Without it only the tray itself accepts drops.
  dropTarget?: RefObject<HTMLElement | null>;
  // Composer layout: no label, small chips, inline upload / library buttons.
  compact?: boolean;
  onPickLibrary?: () => void;
  // Click a reference to open it in the viewer.
  onOpen?: (img: ImageRow) => void;
  // Shown at the right end of the label row (e.g. "Pick from library").
  action?: ReactNode;
  // Phone: 72px tiles and one "+ Add" menu instead of two text buttons.
  phone?: boolean;
}) {
  const { remote } = useRemote();
  const { t } = useI18n();
  const toast = useToast();
  const { open: openContextMenu } = useContextMenu();
  const [drag, setDrag] = useState(false);
  // Upload batches still running.
  const [uploading, setUploading] = useState(0);
  const busy = uploading > 0;
  const [err, setErr] = useState<string | null>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const dragIdx = useRef<number | null>(null);

  const openReferenceMenu = (
    img: ImageRow,
    trigger: HTMLElement,
    x: number,
    y: number,
  ) => {
    const quickActions: ContextMenuQuickAction[] = [
      ...(onOpen
        ? [
            {
              icon: "view" as const,
              label: t("open_viewer"),
              onSelect: () => onOpen(img),
            },
          ]
        : []),
      {
        icon: "favorite",
        label: img.starred ? t("favorited") : t("favorite"),
        ariaLabel: img.starred ? t("unfavorite") : t("favorite"),
        selected: !!img.starred,
        filled: !!img.starred,
        onSelect: async () => {
          const next = !img.starred;
          try {
            await api.patchImage(img.id, { starred: next });
            img.starred = next ? 1 : 0;
          } catch (e) {
            toast(t("op_failed", { msg: (e as Error).message }));
          }
        },
      },
      {
        icon: "download",
        label: t("download"),
        onSelect: () => downloadImage(img),
      },
    ];
    const sections: ContextMenuSection[] = [
      [
        {
          icon: "removeFromRefs",
          label: t("remove_ref"),
          onSelect: () => onRemove(img.id),
        },
      ],
    ];
    openContextMenu({
      x,
      y,
      trigger,
      images: [img],
      quickActions,
      sections,
      ariaLabel: t("image_menu"),
    });
  };

  const upload = useCallback((files: FileList | File[], dropped = false) => {
    const all = Array.from(files);
    const list = all.filter(isSupportedUpload);
    const rejected = all.some(
      (f) => f.type.toLowerCase().startsWith("image/") && !isSupportedUpload(f),
    );
    setErr(rejected ? t("upload_unsupported_types") : null);
    if (!list.length) return;
    const add = bindUploadTarget?.() ?? onAdd;
    setUploading((n) => n + 1);
    enqueueUpload(list, {
      kind: "library",
      reversed: dropped,
      onSettle: ({ images, first }) => {
        if (first) setUploading((n) => n - 1);
        if (images.length) add(images);
      },
    });
  }, [onAdd, bindUploadTarget, t]);

  // Cmd/Ctrl+V in the composer adds clipboard images through the same upload
  // path as drag/drop and the file picker. Text-only pastes are untouched, and
  // pasting into a search/tag/other field never uploads. When the clipboard
  // carries a screenshot plus its HTML/text flavour, the image wins and the
  // default paste is cancelled so no stray text lands in the prompt.
  useEffect(() => {
    if (!dropTarget) return;
    const onPaste = (e: ClipboardEvent) => {
      const files = Array.from(e.clipboardData?.items ?? [])
        .filter((item) => item.kind === "file")
        .map((item) => item.getAsFile())
        .filter((file): file is File => !!file && file.type.startsWith("image/"));
      if (!files.length) return;
      const active = document.activeElement as HTMLElement | null;
      // Only the prompt owns an image paste while the user is typing. Search,
      // tag, note and every other text field keep their normal paste behavior.
      const isPrompt = !!active?.classList.contains("composer-prompt");
      if (isTextEntry(active) && !isPrompt) return;
      e.preventDefault();
      upload(files);
    };
    document.addEventListener("paste", onPaste);
    return () => document.removeEventListener("paste", onPaste);
  }, [dropTarget, upload]);

  const addDropped = (dt: DataTransfer) => {
    const img = readImageDrag(dt);
    if (img) onAdd([img]);
    else if (dt.files.length) upload(dt.files, true);
  };

  // Page-wide drag (composer only): everything but `dropTarget` is blurred and
  // refuses the drop; a dashed box over the target takes it. Dropping anywhere
  // else is cancelled (App's guard), so the webview never navigates to the file.
  // Every element fires its own dragenter/dragleave, so a counter tracks
  // whether the drag is still inside the window.
  // Files from outside only raise it while the pointer is over the right
  // panel (`.main-col`): the left panel takes file drops itself (import as
  // Imported). Library rows (IMAGE_MIME) raise it anywhere, as before.
  const [hole, setHole] = useState<{ rect: DOMRect; radius: string } | null>(null);
  const holeRef = useRef(false);
  const dragCounter = useRef(0);

  useEffect(() => {
    if (!dropTarget) return;
    const show = (on: boolean) => {
      if (holeRef.current === on) return;
      holeRef.current = on;
      const el = dropTarget.current;
      if (!on || !el) {
        holeRef.current = false;
        setHole(null);
        return;
      }
      el.scrollIntoView({ block: "nearest" });
      setHole({ rect: el.getBoundingClientRect(), radius: getComputedStyle(el).borderRadius });
    };
    // Files: only inside the right panel (no panel = phone: anywhere).
    const fileInRightPanel = (e: DragEvent) => {
      const area = dropTarget.current?.closest(".main-col");
      if (!area) return true;
      const r = area.getBoundingClientRect();
      return e.clientX >= r.left && e.clientX <= r.right && e.clientY >= r.top && e.clientY <= r.bottom;
    };
    const reset = () => {
      dragCounter.current = 0;
      show(false);
    };
    const onEnter = (e: DragEvent) => {
      if (!isRefDrag(e.dataTransfer)) return;
      dragCounter.current++;
      if (dragCounter.current !== 1) return;
      if (isImageDrag(e.dataTransfer) || fileInRightPanel(e)) show(true);
    };
    const onOver = (e: DragEvent) => {
      if (!isRefDrag(e.dataTransfer) || isImageDrag(e.dataTransfer)) return;
      show(fileInRightPanel(e));
    };
    const onLeave = () => {
      dragCounter.current = Math.max(0, dragCounter.current - 1);
      if (dragCounter.current === 0) show(false);
    };
    window.addEventListener("dragenter", onEnter);
    window.addEventListener("dragover", onOver);
    window.addEventListener("dragleave", onLeave);
    window.addEventListener("drop", reset);
    window.addEventListener("dragend", reset);
    window.addEventListener("resize", reset);
    return () => {
      window.removeEventListener("dragenter", onEnter);
      window.removeEventListener("dragover", onOver);
      window.removeEventListener("dragleave", onLeave);
      window.removeEventListener("drop", reset);
      window.removeEventListener("dragend", reset);
      window.removeEventListener("resize", reset);
    };
  }, [dropTarget]);

  const pageDrop = hole && (() => {
    const { rect: r, radius } = hole;
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    // Four blurred panes around the target, so the target itself stays sharp.
    const panes = [
      { left: 0, top: 0, width: vw, height: Math.max(0, r.top) },
      { left: 0, top: r.bottom, width: vw, height: Math.max(0, vh - r.bottom) },
      { left: 0, top: r.top, width: Math.max(0, r.left), height: r.height },
      { left: r.right, top: r.top, width: Math.max(0, vw - r.right), height: r.height },
    ];
    return createPortal(
      <>
        {panes.map((st, i) => (
          <div key={i} className="file-drop-scrim" style={st} />
        ))}
        <div
          className="file-drop-target"
          style={{ left: r.left, top: r.top, width: r.width, height: r.height, borderRadius: radius }}
          onDragOver={(e) => {
            e.preventDefault();
            e.dataTransfer.dropEffect = "copy";
          }}
          onDrop={(e) => {
            e.preventDefault();
            dragCounter.current = 0;
            holeRef.current = false;
            setHole(null);
            addDropped(e.dataTransfer);
          }}
        >
          <span className="file-drop-pill">
            <Icon name="upload" size="sm" />
            {t("tray_drop_title")}
          </span>
        </div>
      </>,
      document.body,
    );
  })();

  return (
    <div>
      {pageDrop}
      {!compact && (
        <div className="field-head">
          <div className="field-title">
            <label>{t("tray_label")}</label>
            <span className="field-hint">{remote ? t("remote_ref_hint") : t("tray_label_hint")}</span>
          </div>
          {action}
        </div>
      )}
      <div
        className={`tray dropzone-wrap${compact ? " tray-compact" : ""}${phone ? " tray-phone" : ""}${drag ? " drag" : ""}`}
        onDragOver={(e) => {
          if (!isRefDrag(e.dataTransfer)) return;
          e.preventDefault();
          e.dataTransfer.dropEffect = "copy";
          setDrag(true);
        }}
        onDragLeave={() => setDrag(false)}
        onDrop={(e) => {
          if (!isRefDrag(e.dataTransfer)) return;
          e.preventDefault();
          e.stopPropagation();
          setDrag(false);
          addDropped(e.dataTransfer);
        }}
      >
        {tray.map((img, i) => (
          <div
            key={img.id}
            className={`chip${onOpen ? " openable" : ""}`}
            draggable
            {...peekProps(img, t("peek_ref", { n: i + 1 }))}
            onClick={(e) => {
              if (!onOpen || (e.target as HTMLElement).closest(".x")) return;
              onOpen(img);
            }}
            onDragStart={(e) => {
              dragIdx.current = i;
              e.dataTransfer.effectAllowed = "move";
              e.dataTransfer.setData("text/plain", String(i));
            }}
            onDragOver={(e) => e.preventDefault()}
            onDrop={() => {
              if (dragIdx.current !== null && dragIdx.current !== i) {
                onMove(dragIdx.current, i);
              }
              dragIdx.current = null;
            }}
          >
            <img
              src={imgThumbUrl(img)}
              alt={displayName(img, t)}
              draggable={false}
              {...pressable(
                () => onOpen?.(img),
                (trigger, x, y) => openReferenceMenu(img, trigger, x, y),
              )}
            />
            <span className="pos">{i + 1}</span>
            <IconButton
              className="x"
              variant="overlay"
              icon="close"
              label={t("remove_ref")}
              onClick={() => onRemove(img.id)}
            />
          </div>
        ))}
        {compact ? (
          phone ? (
            <Menu
              align="start"
              items={[
                {
                  icon: "upload",
                  label: t("upload_short"),
                  onSelect: () => fileInput.current?.click(),
                },
                ...(onPickLibrary
                  ? [{
                      icon: "pickFromLibrary" as const,
                      label: t("pick_from_library"),
                      onSelect: onPickLibrary,
                    }]
                  : []),
              ]}
              renderTrigger={({ open, toggle }) => (
                <button
                  type="button"
                  className="tray-add"
                  aria-label={t("phone_add")}
                  aria-expanded={open}
                  onClick={toggle}
                >
                  {busy ? <span className="spinner" /> : <Icon name="add" />}
                  <span>{t("phone_add")}</span>
                </button>
              )}
            />
          ) : (
            <div className="tray-actions">
              <Button
                size="sm"
                icon="upload"
                aria-label={t("upload_short")}
                title={t("tray_drop_hint")}
                onClick={() => fileInput.current?.click()}
              >
                {busy ? <span className="spinner" /> : t("upload_short")}
              </Button>
              {onPickLibrary && (
                <Button size="sm" icon="pickFromLibrary" onClick={onPickLibrary}>
                  {t("pick_from_library")}
                </Button>
              )}
              {tray.length === 0 && <span className="muted small">{t("tray_compact_hint")}</span>}
            </div>
          )
        ) : (
          <div
            className={`dropzone${drag ? " drag" : ""}`}
            onClick={() => fileInput.current?.click()}
          >
            {busy ? (
              <span className="spinner" />
            ) : (
              <span className="dropzone-label">
                <Icon name="upload" />
                {t("tray_upload")}
              </span>
            )}
          </div>
        )}
        <input
          ref={fileInput}
          type="file"
          accept="image/png,image/jpeg,image/webp,image/gif"
          multiple
          hidden
          onChange={(e) => {
            if (e.target.files) upload(e.target.files);
            e.target.value = "";
          }}
        />
      </div>
      {err && <div className="notice error small mt-2">{err}</div>}
    </div>
  );
}
