import { useCallback } from "react";
import { api, type ImageRecordKind } from "./api";
import { useToast } from "./components/Toast";
import { useI18n } from "./i18n";

// Uploaded ⇄ Imported conversion (single image or a selection).
// "To Imported" applies to images with no record at all; "To Uploaded" to
// images whose records are all imported (manual). In-app images never show
// either. Undo for "To Uploaded" rebuilds the removed records as they were.

export type ConvertTarget = "imported" | "upload";

export const UNDO_CONVERT_MS = 10_000;

/** The conversion a single image offers, or null (in app). */
export function convertTargetFor(kind: ImageRecordKind | undefined): ConvertTarget | null {
  if (kind === "none") return "imported";
  if (kind === "imported") return "upload";
  return null;
}

export function useImageConvert(onChanged?: () => void) {
  const { t } = useI18n();
  const toast = useToast();
  return useCallback(
    async (ids: number[], to: ConvertTarget): Promise<boolean> => {
      if (ids.length === 0) return false;
      try {
        const res = await api.convertImages(ids, to);
        onChanged?.();
        const skipped = Object.values(res.skipped).reduce((a, b) => a + b, 0);
        const text =
          to === "imported"
            ? t("convert_to_imported_done", { n: res.converted })
            : t("convert_to_upload_done", { n: res.converted });
        const full = skipped ? `${text} ${t("convert_skipped", { n: skipped })}` : text;
        const snapshots = res.snapshots ?? [];
        if (to === "upload" && snapshots.length) {
          toast(full, "success", {
            durationMs: UNDO_CONVERT_MS,
            action: {
              label: t("undo"),
              onClick: () => {
                api
                  .undoConvert(snapshots)
                  .then(() => onChanged?.())
                  .catch((e) => toast(t("op_failed", { msg: (e as Error).message })));
              },
            },
          });
        } else {
          toast(full, res.converted ? "success" : "info");
        }
        return res.converted > 0;
      } catch (e) {
        toast(t("op_failed", { msg: (e as Error).message }));
        return false;
      }
    },
    [onChanged, t, toast],
  );
}
