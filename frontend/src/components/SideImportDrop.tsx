import { type DragEvent as ReactDragEvent, useCallback, useRef, useState } from "react";
import type { Tag } from "../api";
import { isFileDrag, isImageDrag } from "../imageDrag";
import { enqueueUpload } from "../uploadQueue";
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
  const depth = useRef(0);

  const runImport = useCallback(
    (files: File[]) => {
      const images = files.filter((f) => !f.type || f.type.startsWith("image/"));
      // Progress and failures are the upload tray's; a quick import never
      // shows it, so that one gets a toast.
      enqueueUpload(images, {
        kind: "import",
        tagId: tag?.id ?? null,
        onSettle: ({ imported, skipped, aborted, shown }) => {
          // One refresh for the whole drop, also after a partial failure.
          if (imported || skipped || aborted) onImported();
          if (!shown) toast(t("import_done", { n: imported, m: skipped }), "success");
        },
      });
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
      runImport(Array.from(e.dataTransfer.files));
    },
  };

  const overlay = over ? (
    <div className="side-import-drop">
      <span className="file-drop-pill">
        <Icon name="upload" size="sm" />
        {tag ? t("import_drop_tag", { tag: tag.name }) : t("import_drop_title")}
      </span>
      <span className="side-import-hint">{t("import_drop_hint")}</span>
    </div>
  ) : null;

  return { handlers, overlay };
}
