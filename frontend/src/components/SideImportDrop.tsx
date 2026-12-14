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

// Large drops go up in small sequential batches, so neither the webview nor
// the backend holds hundreds of files at once.
const BATCH_FILES = 16;
const BATCH_BYTES = 32 * 1024 * 1024;

export function importBatches(files: File[]): File[][] {
  const out: File[][] = [];
  let cur: File[] = [];
  let bytes = 0;
  for (const f of files) {
    if (cur.length && (cur.length >= BATCH_FILES || bytes + f.size > BATCH_BYTES)) {
      out.push(cur);
      cur = [];
      bytes = 0;
    }
    cur.push(f);
    bytes += f.size;
  }
  if (cur.length) out.push(cur);
  return out;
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
  // Files sent so far / total, while an import runs.
  const [progress, setProgress] = useState<{ done: number; total: number } | null>(null);
  const busy = progress !== null;
  const depth = useRef(0);

  const runImport = useCallback(
    async (files: File[]) => {
      const images = files.filter((f) => !f.type || f.type.startsWith("image/"));
      if (images.length === 0 || busy) return;
      const total = { imported: 0, skipped: 0, failed: 0 };
      let done = 0;
      setProgress({ done, total: images.length });
      try {
        for (const batch of importBatches(images)) {
          const res = await api.importImages(batch, tag?.id ?? null);
          total.imported += res.imported;
          total.skipped += res.skipped;
          total.failed += res.failed;
          done += batch.length;
          setProgress({ done, total: images.length });
        }
      } catch (e) {
        toast(t("import_failed", { msg: (e as Error).message }));
      } finally {
        setProgress(null);
        // One refresh for the whole drop, also after a partial failure.
        if (total.imported || total.skipped) onImported();
      }
      if (done === images.length) {
        const text = t("import_done", { n: total.imported, m: total.skipped });
        toast(
          total.failed ? `${text} ${t("import_failed_n", { n: total.failed })}` : text,
          total.failed ? "info" : "success",
        );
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
      <div className={`side-import-drop${over ? "" : " busy"}`} aria-hidden={!over}>
        <span className="file-drop-pill">
          <Icon name="upload" size="sm" />
          {progress && !over
            ? t("import_busy", { done: progress.done, total: progress.total })
            : tag
              ? t("import_drop_tag", { tag: tag.name })
              : t("import_drop_title")}
        </span>
        {over && <span className="side-import-hint">{t("import_drop_hint")}</span>}
      </div>
    ) : null;

  return { handlers, overlay };
}
