import { type DragEvent as ReactDragEvent, useCallback, useRef, useState } from "react";
import { api, type Tag } from "../api";
import { isFileDrag, isImageDrag } from "../imageDrag";
import { useI18n } from "../i18n";
import { useToast } from "./Toast";
import Icon from "./ui/Icon";

// Files dragged in from outside onto the left panel import as *Imported*
// (one bare manual record each, plus the page's selected tag). Rows dragged
// out of the library carry IMAGE_MIME, never "Files", so they never import.
function isExternalFileDrag(dt: DataTransfer | null) {
  return isFileDrag(dt) && !isImageDrag(dt);
}

export function useSideImportDrop({
  tag,
  onImported,
}: {
  tag: Tag | null;
  onImported: () => void;
}) {
  const { t } = useI18n();
  const toast = useToast();
  const [over, setOver] = useState(false);
  const [busy, setBusy] = useState(false);
  const depth = useRef(0);

  const runImport = useCallback(
    async (files: File[]) => {
      const images = files.filter((f) => !f.type || f.type.startsWith("image/"));
      if (images.length === 0) return;
      setBusy(true);
      try {
        const res = await api.importImages(images, tag?.id ?? null);
        onImported();
        toast(t("import_done", { n: res.imported, m: res.skipped }), "success");
      } catch (e) {
        toast(t("import_failed", { msg: (e as Error).message }));
      } finally {
        setBusy(false);
      }
    },
    [onImported, t, tag, toast],
  );

  const handlers = {
    onDragEnter: (e: ReactDragEvent<HTMLElement>) => {
      if (!isExternalFileDrag(e.dataTransfer)) return;
      e.preventDefault();
      depth.current++;
      setOver(true);
    },
    onDragOver: (e: ReactDragEvent<HTMLElement>) => {
      if (!isExternalFileDrag(e.dataTransfer)) return;
      // Claims the drop, so App's drag guard leaves it alone.
      e.preventDefault();
      e.dataTransfer.dropEffect = "copy";
      if (!over) setOver(true);
    },
    onDragLeave: (e: ReactDragEvent<HTMLElement>) => {
      if (!isExternalFileDrag(e.dataTransfer)) return;
      depth.current = Math.max(0, depth.current - 1);
      if (depth.current === 0) setOver(false);
    },
    onDrop: (e: ReactDragEvent<HTMLElement>) => {
      if (!isExternalFileDrag(e.dataTransfer)) return;
      e.preventDefault();
      depth.current = 0;
      setOver(false);
      void runImport(Array.from(e.dataTransfer.files));
    },
  };

  const overlay =
    over || busy ? (
      <div className="side-import-drop" aria-hidden={!over}>
        <span className="file-drop-pill">
          <Icon name="upload" size="sm" />
          {busy && !over
            ? t("import_busy")
            : tag
              ? t("import_drop_tag", { tag: tag.name })
              : t("import_drop_title")}
        </span>
        {over && <span className="side-import-hint">{t("import_drop_hint")}</span>}
      </div>
    ) : null;

  return { handlers, overlay };
}
