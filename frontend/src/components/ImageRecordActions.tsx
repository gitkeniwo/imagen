import { useCallback, useState } from "react";
import { api, type Generation, type ImageRecordInfo, type ImageRow } from "../api";
import { useI18n } from "../i18n";
import { convertTargetFor, useImageConvert } from "../imageConvert";
import AddHistoryModal from "./AddHistoryModal";
import { useToast } from "./Toast";
import type { ContextMenuItem } from "./ui/ContextMenu";

type RecordModal =
  | { mode: "edit"; generation: Generation }
  | { mode: "duplicate"; generation: Generation }
  | { mode: "create"; image: ImageRow };

export type RecordInfoMap = Map<number, ImageRecordInfo>;

// Record actions for image context menus (Library, History, Favorites):
// Edit record / Duplicate as new record for images with a record (the newest
// one, unless the caller passes the record the menu belongs to), Create
// record… for images without one, and Uploaded ⇄ Imported conversion.
// `single` and `batch` stay separate so a multi-select menu can reuse `batch`.
export function useImageRecordActions(onChanged?: () => void) {
  const { t } = useI18n();
  const toast = useToast();
  const [modal, setModal] = useState<RecordModal | null>(null);
  const convert = useImageConvert(onChanged);

  const load = useCallback(async (ids: number[]): Promise<RecordInfoMap> => {
    try {
      const r = await api.imageRecords(ids);
      return new Map(r.items.map((item) => [item.id, item]));
    } catch {
      return new Map();
    }
  }, []);

  const openRecord = async (mode: "edit" | "duplicate", id: number) => {
    try {
      setModal({ mode, generation: await api.getGeneration(id) });
    } catch (e) {
      toast(t("op_failed", { msg: (e as Error).message }));
    }
  };

  /** Items for one image. `record` = the record this menu belongs to. */
  const single = (
    img: ImageRow,
    info: ImageRecordInfo | undefined,
    record?: Generation,
  ): ContextMenuItem[] => {
    const items: ContextMenuItem[] = [];
    const latest = record?.id ?? info?.latest ?? null;
    if (latest !== null) {
      items.push(
        {
          icon: "edit",
          label: t("edit_annotation"),
          onSelect: () =>
            record ? setModal({ mode: "edit", generation: record }) : openRecord("edit", latest),
        },
        {
          icon: "duplicate",
          label: t("duplicate_record"),
          onSelect: () =>
            record
              ? setModal({ mode: "duplicate", generation: record })
              : openRecord("duplicate", latest),
        },
      );
    } else if (info?.kind === "none") {
      items.push({
        icon: "add",
        label: t("create_record"),
        onSelect: () => setModal({ mode: "create", image: img }),
      });
    }
    const target = convertTargetFor(info?.kind);
    if (target) {
      items.push({
        icon: target === "imported" ? "generated" : "uploaded",
        label: target === "imported" ? t("convert_to_imported") : t("convert_to_upload"),
        onSelect: () => void convert([img.id], target),
      });
    }
    return items;
  };

  /** Items for a selection: convert whichever images qualify, with counts. */
  const batch = (ids: number[], infos: RecordInfoMap): ContextMenuItem[] => {
    const toImported = ids.filter((id) => infos.get(id)?.kind === "none");
    const toUpload = ids.filter((id) => infos.get(id)?.kind === "imported");
    const items: ContextMenuItem[] = [];
    if (toImported.length) {
      items.push({
        icon: "generated",
        label: t("convert_to_imported_n", { n: toImported.length }),
        onSelect: () => void convert(toImported, "imported"),
      });
    }
    if (toUpload.length) {
      items.push({
        icon: "uploaded",
        label: t("convert_to_upload_n", { n: toUpload.length }),
        onSelect: () => void convert(toUpload, "upload"),
      });
    }
    return items;
  };

  const close = () => setModal(null);
  const saved = () => {
    setModal(null);
    onChanged?.();
  };
  const dialog = modal ? (
    modal.mode === "edit" ? (
      <AddHistoryModal existing={modal.generation} onClose={close} onSaved={saved} />
    ) : modal.mode === "duplicate" ? (
      <AddHistoryModal duplicate={modal.generation} onClose={close} onSaved={saved} />
    ) : (
      <AddHistoryModal initialOutput={modal.image} onClose={close} onSaved={saved} />
    )
  ) : null;

  return { load, single, batch, dialog };
}
