import { useCallback, useEffect, useRef, useState, type PointerEvent as ReactPointerEvent } from "react";
import {
  api,
  DerivedGeneration,
  Generation,
  type ImageRecordKind,
  ImageRow,
  imgFileUrl,
  imgThumbUrl,
  type SeriesMark,
  seriesApi,
  Tag,
} from "../api";
import { invalidateImageSeriesCache, useImageSeries, useSeriesNav } from "../seriesContext";
import { useSeries } from "../seriesStore";
import { BadgePopover, SeriesDot } from "./SeriesBits";
import SeriesInfoCard, { entryPosition } from "./SeriesInfoCard";
import { useSeriesActions } from "./SeriesMenu";
import { SeriesMarkToggleRow } from "./SeriesMarks";
import Sheet from "./ui/Sheet";
import { useI18n } from "../i18n";
import { copyImageToClipboard, copyText } from "../clipboard";
import TagPicker from "./TagPicker";
import { useToast } from "./Toast";
import { useConfirm } from "./ConfirmDialog";
import AddHistoryModal from "./AddHistoryModal";
import { convertTargetFor, useImageConvert } from "../imageConvert";
import Icon from "./ui/Icon";
import { Button, IconButton } from "./ui/Button";
import Menu from "./ui/Menu";
import { downloadImage } from "./GenerationCard";
import { hidePeek, peekProps } from "./HoverPeek";
import ZoomStage from "./ZoomStage";
import { useIsPhone } from "../useIsPhone";
import { useBackLayer } from "../backStack";
import { formatGenerationDuration } from "../generationMetrics";
import { displayName } from "../displayName";
import {
  openContextMenuFromEvent,
  openContextMenuFromKeyboard,
  type ContextMenuSection,
  type ContextMenuQuickAction,
  type ContextMenuTagSubmenu,
  useContextMenu,
} from "./ui/ContextMenu";

// Full-screen lightbox: one rounded window with a dark stage (image + prev/next)
// and a 360px inspector (metadata, actions, prompt, inputs, note, tags).
// For generated images it also surfaces the prompt behind the image (copy /
// reuse), a ★ favorite toggle, and an editable note — so a good image is one
// click from saving its prompt.
// `list` (optional) enables prev/next navigation within the surrounding grid.
export interface ViewerPager {
  // Absolute position of the first item in `list` within the full result set.
  offset: number;
  total: number;
  // Number of rows to request for each prefetch. Defaults to `list.length`.
  batchSize?: number;
  // Must use the same filters/sort as the grid that opened the viewer.
  fetch(offset: number, limit: number): Promise<ImageRow[]>;
}

// series-v2 B1a: opened from a series detail, the viewer pages through every
// attempt of that series that has an output, in series order (#1 first).
export interface ViewerSeriesContext {
  seriesId: number;
  /** Every attempt in the series (the "of 18" in "#12 of 18"). */
  total: number;
  /** Outputs in series order. */
  images: ImageRow[];
  /** Image id → #N of the attempt that produced it. */
  seqByImage: Map<number, number>;
  /**
   * Image id → that attempt itself (the one the strip numbers). The Prompt
   * block shows it, not the newest record of the image, which may belong to
   * another series.
   */
  genByImage: Map<number, Generation>;
}

export async function loadSeriesViewerContext(seriesId: number): Promise<ViewerSeriesContext> {
  const rows: (Generation & { seq: number })[] = [];
  let total = 0;
  for (let offset = 0; ; ) {
    const page = await seriesApi.timeline(seriesId, { limit: 200, offset });
    rows.push(...page.generations);
    total = page.total;
    offset += page.generations.length;
    if (page.generations.length === 0 || offset >= page.total) break;
  }
  rows.sort((a, b) => a.seq - b.seq);
  const images: ImageRow[] = [];
  const seqByImage = new Map<number, number>();
  const genByImage = new Map<number, Generation>();
  for (const row of rows) {
    const img = row.outputImage;
    if (!img || img.deleted_at || seqByImage.has(img.id)) continue;
    seqByImage.set(img.id, row.seq);
    genByImage.set(img.id, row);
    images.push(img);
  }
  return { seriesId, total, images, seqByImage, genByImage };
}

export default function ImageViewer({
  image,
  list,
  pager,
  onIndexChange,
  series: seriesContext,
  onClose,
  onAddToTray,
  onTagsChanged,
  onReuse,
  onChanged,
  trayIds,
  onRemoveFromTray,
  nested = false,
}: {
  image: ImageRow;
  list: ImageRow[];
  pager?: ViewerPager;
  onIndexChange?: (globalIndex: number, image?: ImageRow) => void;
  series?: ViewerSeriesContext;
  onClose: () => void;
  onAddToTray: (img: ImageRow) => void;
  onTagsChanged: () => void;
  onReuse?: (g: Generation) => void;
  onChanged?: () => void;
  // Ids currently in the reference tray. With `onRemoveFromTray`, images that
  // are already references offer "remove" instead of a no-op "add".
  trayIds?: number[];
  onRemoveFromTray?: (img: ImageRow) => void;
  // Opened from inside another full-screen layer (the library picker).
  nested?: boolean;
}) {
  const { t } = useI18n();
  const toast = useToast();
  const askConfirm = useConfirm();
  const { open: openContextMenu } = useContextMenu();
  const [allTags, setAllTags] = useState<Tag[]>([]);
  const [items, setItems] = useState<ImageRow[]>(() => {
    const seen = new Set<number>();
    const seed = (list.length ? list : [image]).filter((img) => {
      if (seen.has(img.id)) return false;
      seen.add(img.id);
      return true;
    });
    if (!seen.has(image.id)) seed.unshift(image);
    return seed;
  });
  const [idx, setIdx] = useState(() =>
    Math.max(0, items.findIndex((i) => i.id === image.id)),
  );
  const [startOffset, setStartOffset] = useState(pager?.offset ?? 0);
  const total = Math.max(items.length, pager?.total ?? items.length);
  const itemsRef = useRef(items);
  const idxRef = useRef(idx);
  const startRef = useRef(startOffset);
  const totalRef = useRef(total);
  const setCurrentIndex = useCallback((next: number) => {
    idxRef.current = next;
    setIdx(next);
  }, []);
  const close = useCallback(() => {
    const globalIndex = Math.min(
      Math.max(0, totalRef.current - 1),
      startRef.current + idxRef.current,
    );
    const lastImage =
      itemsRef.current[Math.min(idxRef.current, itemsRef.current.length - 1)] ?? image;
    onIndexChange?.(globalIndex, lastImage);
    onClose();
  }, [image, onClose, onIndexChange]);
  useBackLayer(true, close);
  // Drill-down into a generated image's inputs. While non-empty, the last
  // entry is shown instead of the list item; "back" pops one level and
  // prev/next stay off so the list position is never lost.
  const [trail, setTrail] = useState<{ img: ImageRow; label: string }[]>([]);
  const inTrail = trail.length > 0;
  const popTrail = useCallback(() => setTrail((all) => all.slice(0, -1)), []);
  useBackLayer(inTrail, popTrail);
  const base = items[Math.min(idx, items.length - 1)] ?? image;
  const current = trail[trail.length - 1]?.img ?? base;
  const isRef = (id: number) => !!trayIds?.includes(id);
  const canRemoveRef = (id: number) => !!onRemoveFromTray && isRef(id);
  const toggleRef = (img: ImageRow) => {
    if (canRemoveRef(img.id)) onRemoveFromTray?.(img);
    else onAddToTray(img);
  };
  const globalIndex = Math.min(
    Math.max(0, total - 1),
    startOffset + idx,
  );
  const globalPosition = globalIndex + 1;
  const multi = total > 1 && !inTrail;
  const [tagIds, setTagIds] = useState<number[]>(
    (current.tags ?? []).map((x) => x.id),
  );
  // Prompt/favorite/note state for the current image (generated images only).
  const [gen, setGen] = useState<Generation | null>(null);
  const [starred, setStarred] = useState(!!current.starred);
  const [note, setNote] = useState(current.note ?? "");
  const [source, setSource] = useState(current.source);
  const [copied, setCopied] = useState(false);
  const [editingGen, setEditingGen] = useState<Generation | null>(null);
  const [duplicatingGen, setDuplicatingGen] = useState<Generation | null>(null);
  const [creatingRecord, setCreatingRecord] = useState(false);
  // none | imported | app — decides "Convert to Imported/Uploaded".
  const [recordKind, setRecordKind] = useState<ImageRecordKind | undefined>(undefined);
  // While zoomed the on-screen arrows hide; the edge zones and ←/→ still page,
  // and ZoomStage resets the next image to fit.
  const [zoomed, setZoomed] = useState(false);
  const onZoomedChange = useCallback((z: boolean) => setZoomed(z), []);
  const [panelHidden, setPanelHidden] = useState(false);
  const [controlsHidden, setControlsHidden] = useState(false);
  const togglePanel = useCallback(() => {
    setPanelHidden((hidden) => !hidden);
    setControlsHidden(false);
  }, []);
  // Phone: bottom sheet-style info panel; collapsed shows a 3-line prompt.
  const phone = useIsPhone();
  const [expanded, setExpanded] = useState(false);
  // Phone: user-dragged sheet height in px (null = content-sized, capped by CSS).
  const [sheetH, setSheetH] = useState<number | null>(null);
  const sideRef = useRef<HTMLElement>(null);
  const dragRef = useRef<{ y: number; h: number; max: number; moved?: boolean } | null>(null);
  const onHandleDown = (e: ReactPointerEvent<HTMLDivElement>) => {
    const side = sideRef.current;
    const win = side?.parentElement;
    if (!side || !win) return;
    e.currentTarget.setPointerCapture(e.pointerId);
    dragRef.current = { y: e.clientY, h: side.offsetHeight, max: win.clientHeight - 140 };
  };
  const onHandleMove = (e: ReactPointerEvent<HTMLDivElement>) => {
    const d = dragRef.current;
    if (!d) return;
    // A few pixels of jitter in a tap must not pin the height.
    if (!d.moved && Math.abs(e.clientY - d.y) < 4) return;
    d.moved = true;
    setSheetH(Math.round(Math.min(d.max, Math.max(120, d.h + d.y - e.clientY))));
  };
  const onHandleUp = () => {
    dragRef.current = null;
  };

  // Grab bar, title and meta line all drag the phone drawer.
  const sheetDrag = phone
    ? {
        onPointerDown: onHandleDown,
        onPointerMove: onHandleMove,
        onPointerUp: onHandleUp,
        onPointerCancel: onHandleUp,
      }
    : undefined;

  useEffect(() => {
    itemsRef.current = items;
  }, [items]);
  useEffect(() => {
    startRef.current = startOffset;
  }, [startOffset]);
  useEffect(() => {
    totalRef.current = total;
  }, [total]);

  const batchSizeRef = useRef(
    Math.max(1, pager?.batchSize ?? (list.length || items.length)),
  );
  const nextLoad = useRef<Promise<boolean> | null>(null);
  const prevLoad = useRef<Promise<boolean> | null>(null);
  const loadNext = useCallback(() => {
    if (!pager) return Promise.resolve(false);
    if (nextLoad.current) return nextLoad.current;
    const from = startRef.current + itemsRef.current.length;
    if (from >= totalRef.current) return Promise.resolve(false);
    const request = pager
      .fetch(from, batchSizeRef.current)
      .then((rows) => {
        const seen = new Set(itemsRef.current.map((img) => img.id));
        const fresh = rows.filter((img) => {
          if (seen.has(img.id)) return false;
          seen.add(img.id);
          return true;
        });
        if (fresh.length === 0) return false;
        const merged = [...itemsRef.current, ...fresh];
        itemsRef.current = merged;
        setItems(merged);
        return true;
      })
      .finally(() => {
        if (nextLoad.current === request) nextLoad.current = null;
      });
    nextLoad.current = request;
    return request;
  }, [pager]);
  const loadPrev = useCallback(() => {
    if (!pager) return Promise.resolve(false);
    if (prevLoad.current) return prevLoad.current;
    const from = startRef.current;
    if (from <= 0) return Promise.resolve(false);
    const to = Math.max(0, from - batchSizeRef.current);
    const request = pager
      .fetch(to, from - to)
      .then((rows) => {
        const seen = new Set(itemsRef.current.map((img) => img.id));
        const fresh = rows.filter((img) => {
          if (seen.has(img.id)) return false;
          seen.add(img.id);
          return true;
        });
        if (fresh.length === 0) return false;
        const merged = [...fresh, ...itemsRef.current];
        const shiftedIndex = idxRef.current + fresh.length;
        itemsRef.current = merged;
        startRef.current = to;
        idxRef.current = shiftedIndex;
        setItems(merged);
        setStartOffset(to);
        setIdx(shiftedIndex);
        return true;
      })
      .finally(() => {
        if (prevLoad.current === request) prevLoad.current = null;
      });
    prevLoad.current = request;
    return request;
  }, [pager]);

  // Warm the browser cache around the current image. On phones this is the
  // difference between a blank frame and an immediate full-resolution swap.
  //
  // Memory (measured 2026-11 in WKWebView, macOS 15, 4096² JPEG originals):
  // WebKit does not keep decoded bitmaps for off-DOM images. Ten originals
  // decoded here and held by reference left WebContent unchanged (74 -> 74 MB),
  // and browsing 20 images settled at ~111 MB with this preload, with
  // fetch()-only or no-decode prefetch, and with no preload at all. Those
  // alternatives were worse: decoding moves onto the swap (30-50 MB transient
  // spikes), and a fetch() prefetch is not reused by <img> in an ephemeral
  // WebKit session (each original downloaded twice). Keep decode() here.
  const prevImage = items[idx - 1];
  const nextImage = items[idx + 1];
  const prevSrc = prevImage ? imgFileUrl(prevImage) : null;
  const nextSrc = nextImage ? imgFileUrl(nextImage) : null;
  useEffect(() => {
    for (const src of [prevSrc, nextSrc]) {
      if (src == null) continue;
      const preload = new Image();
      preload.src = src;
      void preload.decode().catch(() => {});
    }
  }, [prevSrc, nextSrc]);

  // Fetch the next/previous grid page while the user is still 2-3 images away
  // from its boundary, so crossing it only changes the displayed image.
  useEffect(() => {
    if (!pager) return;
    if (idx >= items.length - 3) void loadNext().catch(() => {});
    if (idx <= 2) void loadPrev().catch(() => {});
  }, [idx, items.length, loadNext, loadPrev, pager]);

  // Reset editable tags when navigating to another image.
  useEffect(() => {
    setTagIds((current.tags ?? []).map((x) => x.id));
    setStarred(!!current.starred);
    setNote(current.note ?? "");
    setSource(current.source);
    setCopied(false);
    setExpanded(false);
  }, [current.id]); // eslint-disable-line react-hooks/exhaustive-deps

  // Fetch the record behind this image. Any image: manual records use an
  // upload as their output, so "uploaded" images can have a prompt too.
  // Opened from a series, it is that series' attempt (the one the context
  // strip numbers); elsewhere the image's newest record.
  const seriesGenId = !inTrail ? seriesContext?.genByImage.get(current.id)?.id ?? null : null;
  const loadGen = useCallback(
    (imageId: number): Promise<Generation | null> =>
      seriesGenId !== null ? api.getGeneration(seriesGenId) : api.generationByOutput(imageId),
    [seriesGenId],
  );
  useEffect(() => {
    let alive = true;
    const known = seriesGenId !== null ? seriesContext?.genByImage.get(current.id) ?? null : null;
    setGen(known);
    if (known) return;
    loadGen(current.id)
      .then((g) => alive && setGen(g))
      .catch(() => alive && setGen(null));
    return () => {
      alive = false;
    };
  }, [current.id, seriesGenId, loadGen]); // eslint-disable-line react-hooks/exhaustive-deps

  const toggleStar = async () => {
    const prev = starred;
    const next = !starred;
    setStarred(next);
    try {
      await api.patchImage(current.id, { starred: next });
      current.starred = next ? 1 : 0; // keep the in-memory row in sync for re-open
      onChanged?.();
    } catch (e) {
      setStarred(prev);
      toast(t("op_failed", { msg: (e as Error).message }));
    }
  };

  const loadRecordKind = useCallback((imageId: number) => {
    api
      .imageRecords([imageId])
      .then((r) => setRecordKind(r.items[0]?.kind))
      .catch(() => setRecordKind(undefined));
  }, []);
  useEffect(() => {
    setRecordKind(undefined);
    loadRecordKind(current.id);
  }, [current.id, loadRecordKind]);

  // Also runs after an Undo: re-read the shown image's records and source.
  const currentRef = useRef(current);
  currentRef.current = current;
  const afterConvert = useCallback(() => {
    onChanged?.();
    const img = currentRef.current;
    loadRecordKind(img.id);
    api
      .lookupImages([img.id])
      .then((r) => {
        const row = r.images[0];
        if (!row || currentRef.current.id !== row.id) return;
        img.source = row.source;
        setSource(row.source);
      })
      .catch(() => {});
    loadGenRef.current(img.id).then(setGen).catch(() => setGen(null));
  }, [onChanged, loadRecordKind]);
  const loadGenRef = useRef(loadGen);
  loadGenRef.current = loadGen;
  const convertImages = useImageConvert(afterConvert);
  const convertTarget = convertTargetFor(recordKind);
  const convertCurrent = async () => {
    if (!convertTarget) return;
    const img = current;
    // afterConvert refreshes the viewer (also after an Undo).
    await convertImages([img.id], convertTarget);
  };

  const saveNote = async () => {
    const trimmed = note.trim();
    if (trimmed === (current.note ?? "")) return;
    try {
      await api.patchImage(current.id, { note: trimmed });
      current.note = trimmed; // keep the in-memory row in sync for re-open
      onChanged?.();
    } catch (e) {
      toast(t("op_failed", { msg: (e as Error).message }));
    }
  };

  const copyPrompt = async () => {
    if (!gen?.prompt) return;
    const ok = await copyText(gen.prompt);
    if (!ok) {
      toast(t("copy_failed"));
      return;
    }
    setCopied(true);
    setTimeout(() => setCopied(false), 1500);
  };

  const navBusy = useRef(false);
  const [navLoading, setNavLoading] = useState<"prev" | "next" | null>(null);
  const goTo = useCallback(
    async (delta: -1 | 1) => {
      if (navBusy.current) return;
      const local = idxRef.current;
      if (delta > 0 && local < itemsRef.current.length - 1) {
        setCurrentIndex(local + 1);
        return;
      }
      if (delta < 0 && local > 0) {
        setCurrentIndex(local - 1);
        return;
      }
      const direction = delta > 0 ? "next" : "prev";
      if (
        (delta > 0 && startRef.current + itemsRef.current.length >= totalRef.current) ||
        (delta < 0 && startRef.current <= 0)
      ) {
        return;
      }
      navBusy.current = true;
      setNavLoading(direction);
      try {
        const loaded = await (delta > 0 ? loadNext() : loadPrev());
        if (!loaded) return;
        if (delta > 0 && idxRef.current < itemsRef.current.length - 1) {
          setCurrentIndex(idxRef.current + 1);
        } else if (delta < 0 && idxRef.current > 0) {
          setCurrentIndex(idxRef.current - 1);
        }
      } catch (e) {
        toast(t("op_failed", { msg: (e as Error).message }));
      } finally {
        navBusy.current = false;
        setNavLoading(null);
      }
    },
    [loadNext, loadPrev, setCurrentIndex, t, toast],
  );

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        // A series card or sheet above the viewer handles its own Escape.
        if (document.querySelector(".sv2-popover, .sv2-sheet")) return;
        return inTrail ? popTrail() : close();
      }
      const el = e.target instanceof Element ? e.target : null;
      if (el?.closest("input, textarea, select, [contenteditable='true']")) return;
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      if (e.key === "i" || e.key === "I") togglePanel();
      else if (e.key === "ArrowLeft") void goTo(-1);
      else if (e.key === "ArrowRight") void goTo(1);
    };
    if (editingGen || duplicatingGen) return;
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [close, goTo, editingGen, duplicatingGen, togglePanel, inTrail, popTrail]);

  // --- series-v2 B1a: the series this image belongs to ---------------------
  const nav = useSeriesNav();
  const seriesStore = useSeries();
  const seriesActions = useSeriesActions(onChanged);
  const inputIdsKey = (gen?.inputs ?? []).map((im) => im.id).join(",");
  const lookupSeries = useImageSeries(
    [current.id, ...(inputIdsKey ? inputIdsKey.split(",").map(Number) : [])],
  );
  const allSeries = lookupSeries(current.id);
  // From a series: that series only, numbered by the series order.
  const fixedSeriesId =
    seriesContext && seriesContext.seqByImage.has(current.id) ? seriesContext.seriesId : null;
  const fixedGen = seriesContext?.genByImage.get(current.id);
  const seriesEntries = fixedSeriesId
    ? [
        {
          seriesId: fixedSeriesId,
          role: "output" as const,
          seq: seriesContext!.seqByImage.get(current.id) ?? null,
          generationId: gen?.id ?? 0,
          total: seriesContext!.total,
          mark: fixedGen?.mark ?? null,
        },
      ]
    : allSeries ?? [];
  const [seriesCard, setSeriesCard] = useState(false);
  const [seriesPicking, setSeriesPicking] = useState(false);
  const [markState, setMarkState] = useState<{ key: string; mark: SeriesMark | null } | null>(null);
  const [coverState, setCoverState] = useState<{ key: string; imageId: number | null } | null>(null);
  const seriesStripRef = useRef<HTMLButtonElement>(null);
  const seriesAddRef = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    setSeriesCard(false);
    setSeriesPicking(false);
    setMarkState(null);
    setCoverState(null);
  }, [current.id]);
  const outputSeries = (allSeries ?? []).filter((e) => e.role === "output").map((e) => e.seriesId);
  const imageTarget = gen
    ? { body: { imageIds: [current.id] }, members: outputSeries.length ? outputSeries : [null] }
    : null;

  // Reverse lineage: later generations that used this image as an input.
  // Every image (upload or generated) can have them; loaded a page at a time.
  const [derived, setDerived] = useState<DerivedGeneration[]>([]);
  const [derivedTotal, setDerivedTotal] = useState(0);
  const [derivedLoading, setDerivedLoading] = useState(false);
  const derivedFor = useRef(current.id);
  useEffect(() => {
    let alive = true;
    derivedFor.current = current.id;
    setDerived([]);
    setDerivedTotal(0);
    api
      .derivedGenerations(current.id, 0, DERIVED_PAGE)
      .then((page) => {
        if (!alive) return;
        setDerived(page.generations);
        setDerivedTotal(page.total);
      })
      .catch(() => {});
    return () => {
      alive = false;
    };
  }, [current.id]);
  const loadMoreDerived = async () => {
    const id = current.id;
    setDerivedLoading(true);
    try {
      const page = await api.derivedGenerations(id, derived.length, DERIVED_PAGE);
      if (derivedFor.current !== id) return;
      setDerived((all) => {
        const seen = new Set(all.map((d) => d.id));
        return [...all, ...page.generations.filter((d) => !seen.has(d.id))];
      });
      setDerivedTotal(page.total);
    } catch (e) {
      toast(t("op_failed", { msg: (e as Error).message }));
    } finally {
      setDerivedLoading(false);
    }
  };
  const derivedStatusLabel = (d: DerivedGeneration) => {
    switch (d.status) {
      case "blocked":
        return t("status_blocked");
      case "error":
        return t("status_error");
      case "aborted":
        return t("status_aborted");
      case "running":
        return t("status_running");
      default:
        return t("deleted_label");
    }
  };
  const derivedTitle = (d: DerivedGeneration, status?: string) =>
    [status, fmtTime(d.created_at), d.prompt ? `${d.prompt}${d.promptTruncated ? "…" : ""}` : ""]
      .filter(Boolean)
      .join(" · ");

  const refreshGeneration = () => {
    loadGen(current.id)
      .then(setGen)
      .catch(() => setGen(null));
  };

  const refreshTags = useCallback(() => {
    api
      .listTags()
      .then((result) => setAllTags(result.tags))
      .catch(() => {});
  }, []);

  useEffect(() => {
    refreshTags();
  }, [refreshTags]);

  const applyTagsToImage = async (img: ImageRow, next: number[]) => {
    const prev = (img.tags ?? []).map((tag) => tag.id);
    const added = next.filter((x) => !prev.includes(x));
    const removed = prev.filter((x) => !next.includes(x));
    if (img.id === current.id) setTagIds(next);
    try {
      if (added.length) await api.batchTag([img.id], added, "add");
      if (removed.length) await api.batchTag([img.id], removed, "remove");
      const { tags } = await api.listTags();
      setAllTags(tags);
      img.tags = tags
        .filter((tg) => next.includes(tg.id))
        .map(({ id, name, color }) => ({ id, name, color }));
      if (img.id === current.id) setTagIds(next);
      onTagsChanged();
    } catch (e) {
      if (img.id === current.id) setTagIds(prev);
      toast(t("op_failed", { msg: (e as Error).message }));
    }
  };

  const applyTags = (next: number[]) => applyTagsToImage(current, next);

  const createTagForImage = async (img: ImageRow, next: number[], name: string) => {
    try {
      const tag = await api.createTag(name);
      await applyTagsToImage(img, [...next, tag.id]);
    } catch (e) {
      toast(t("op_failed", { msg: (e as Error).message }));
    }
  };

  const toggleImageStar = async (img: ImageRow) => {
    if (img.id === current.id) return toggleStar();
    const next = !img.starred;
    try {
      await api.patchImage(img.id, { starred: next });
      img.starred = next ? 1 : 0;
    } catch (e) {
      toast(t("op_failed", { msg: (e as Error).message }));
    }
  };

  const moveImageToBin = async (img: ImageRow) => {
    const ok = await askConfirm({
      message: t("confirm_delete"),
      confirmLabel: t("move_to_bin"),
      danger: true,
    });
    if (!ok) return;
    try {
      await api.deleteImage(img.id);
      onChanged?.();
      if (img.id === current.id) {
        if (inTrail) popTrail();
        else close();
      } else {
        if (gen?.inputs?.some((input) => input.id === img.id)) {
          setGen({ ...gen, inputs: gen.inputs.filter((input) => input.id !== img.id) });
        }
        // A derived output stays listed, now marked as in the bin.
        const deletedAt = new Date().toISOString();
        setDerived((all) =>
          all.map((d) =>
            d.outputImage?.id === img.id
              ? { ...d, outputImage: { ...d.outputImage, deleted_at: deletedAt } }
              : d,
          ),
        );
      }
    } catch (e) {
      toast(t("op_failed", { msg: (e as Error).message }));
    }
  };

  const tagSubmenuFor = (img: ImageRow): ContextMenuTagSubmenu => {
    const selected =
      img.id === current.id ? tagIds : (img.tags ?? []).map((tag) => tag.id);
    return {
      kind: "tags",
      options: allTags.map((tag) => ({
        id: tag.id,
        name: tag.name,
        count: tag.count,
        checked: selected.includes(tag.id),
      })),
      onToggle: (tagId) =>
        applyTagsToImage(
          img,
          selected.includes(tagId)
            ? selected.filter((id) => id !== tagId)
            : [...selected, tagId],
        ),
      createLabel: t("new_tag_placeholder"),
      createPlaceholder: t("new_tag_placeholder"),
      onCreate: (name) => createTagForImage(img, selected, name),
    };
  };

  const openViewerImageMenu = (
    img: ImageRow,
    isInput: boolean,
    trigger: HTMLElement,
    x: number,
    y: number,
  ) => {
    const isCurrent = img.id === current.id;
    const imageStarred = isCurrent ? starred : !!img.starred;
    const inTray = isRef(img.id);
    const quickActions: ContextMenuQuickAction[] = [
      {
        icon: inTray ? "removeFromRefs" : "addToRefs",
        label: inTray ? t("quick_action_remove_ref") : t("quick_action_input"),
        ariaLabel: inTray ? t("remove_ref") : t("add_to_input"),
        onSelect: () => toggleRef(img),
      },
      {
        icon: "favorite",
        label: imageStarred ? t("favorited") : t("favorite"),
        ariaLabel: imageStarred ? t("unfavorite") : t("favorite"),
        selected: imageStarred,
        filled: imageStarred,
        onSelect: () => toggleImageStar(img),
      },
      {
        icon: "download",
        label: t("download"),
        onSelect: () => downloadImage(img),
      },
    ];
    const records: ContextMenuSection = [];
    records.push({
      icon: "copy",
      label: t("copy_image"),
      onSelect: async () => {
        const ok = await copyImageToClipboard(img);
        toast(ok ? t("copied") : t("copy_image_failed"), ok ? "info" : "error");
      },
    });
    if (!isInput && gen?.prompt) {
      records.push({
        icon: "copy",
        label: t("copy_prompt"),
        onSelect: async () =>
          toast((await copyText(gen.prompt)) ? t("copied") : t("copy_failed")),
      });
    }
    if (!isInput && gen && onReuse) {
      records.push({
        icon: "reuse",
        label: t("reuse"),
        onSelect: () => onReuse(gen),
      });
    }
    records.push({
      icon: "tag",
      label: t("tags_label"),
      hint: (isCurrent ? tagIds.length : img.tags?.length ?? 0),
      submenu: tagSubmenuFor(img),
    });
    const imgSeriesEntries = lookupSeries(img.id) ?? [];
    const imgSeries = imgSeriesEntries.map((e) => e.seriesId);
    const seriesRows = isInput
      ? [seriesActions.openItem(imgSeries)].filter((item): item is NonNullable<typeof item> => !!item)
      : seriesActions.section(imgSeries, isCurrent ? imageTarget : null);
    openContextMenu({
      x,
      y,
      trigger,
      images: [img],
      prompt: isInput ? undefined : gen?.prompt,
      sourceLabel:
        !isInput && gen?.source === "manual" ? t("imported_badge") : undefined,
      quickActions,
      seriesMarks:
        !isInput ? seriesActions.markRow(imgSeriesEntries, img.id) ?? undefined : undefined,
      sections: [records, ...(seriesRows.length ? [seriesRows] : []), [
        {
          icon: "delete",
          label: t("move_to_bin"),
          danger: true,
          onSelect: () => moveImageToBin(img),
        },
      ]],
      ariaLabel: t("image_menu"),
    });
  };

  const moreMenu = (
    <Menu
      items={[
        // Full screen hides the action bar; its actions live here.
        ...(panelHidden
          ? [
              ...(onReuse && gen ? [{ icon: "reuse" as const, label: t("reuse"), onSelect: () => onReuse(gen) }] : []),
              canRemoveRef(current.id)
                ? { icon: "remove" as const, label: t("remove_ref"), onSelect: () => toggleRef(current) }
                : { icon: "addToRefs" as const, label: t("phone_use_as_ref"), onSelect: () => toggleRef(current) },
              { icon: "favorite" as const, label: starred ? t("unfavorite") : t("favorite"), onSelect: toggleStar },
              { icon: "download" as const, label: t("download"), onSelect: () => downloadImage(current) },
            ]
          : []),
        ...(gen
          ? [
              { icon: "edit" as const, label: t("edit_annotation"), onSelect: () => setEditingGen(gen) },
              { icon: "duplicate" as const, label: t("duplicate_record"), onSelect: () => setDuplicatingGen(gen) },
            ]
          : []),
        ...(!gen && recordKind === "none"
          ? [{ icon: "add" as const, label: t("create_record"), onSelect: () => setCreatingRecord(true) }]
          : []),
        ...(convertTarget
          ? [{
              icon: convertTarget === "imported" ? ("generated" as const) : ("uploaded" as const),
              label: convertTarget === "imported" ? t("convert_to_imported") : t("convert_to_upload"),
              onSelect: () => void convertCurrent(),
            }]
          : []),
      ]}
      renderTrigger={({ open, toggle }) => (
        <IconButton
          size="md"
          icon="more"
          label={t("more_actions")}
          aria-expanded={open}
          onClick={toggle}
        />
      )}
    />
  );

  const prev = () => void goTo(-1);
  const next = () => void goTo(1);
  const atStart = globalIndex <= 0;
  const atEnd = globalIndex >= total - 1;
  const edgePrevDisabled = atStart || navLoading !== null;
  const edgeNextDisabled = atEnd || navLoading !== null;
  const format = (current.mime || "").replace("image/", "").toUpperCase();
  const params = gen
    ? [gen.model.replace("-image", "").replace("-preview", ""), gen.aspect_ratio, gen.resolution, format]
        .filter(Boolean)
        .concat(formatGenerationDuration(gen.duration_ms, t) ?? [])
        .join(" · ")
    : "";

  // series-v2 B1a: context strip (opened from a series) and series block.
  const fixedPath = seriesStore.get(fixedSeriesId);
  const markKey = fixedSeriesId ? `${fixedSeriesId}:${current.id}` : null;
  const currentMark =
    markKey && markState?.key === markKey
      ? markState.mark
      : seriesEntries[0]?.mark ?? null;
  const currentCoverId =
    markKey && coverState?.key === markKey
      ? coverState.imageId
      : fixedPath?.cover_image_id ?? null;
  const setMark = async (kind: SeriesMark | null) => {
    if (!fixedSeriesId || !markKey) return;
    const previous = currentMark;
    const rejectedCover = kind === "reject" && currentCoverId === current.id;
    setMarkState({ key: markKey, mark: kind });
    if (rejectedCover) setCoverState({ key: markKey, imageId: null });
    try {
      await seriesApi.setMark(fixedSeriesId, current.id, kind);
      invalidateImageSeriesCache();
      await seriesStore.reload([fixedSeriesId]);
      onChanged?.();
    } catch (e) {
      setMarkState({ key: markKey, mark: previous });
      if (rejectedCover) setCoverState({ key: markKey, imageId: current.id });
      toast(t("op_failed", { msg: (e as Error).message }), "error");
    }
  };
  const setCover = async () => {
    if (!fixedSeriesId || !markKey) return;
    const previous = currentCoverId;
    const next = previous === current.id ? null : current.id;
    setCoverState({ key: markKey, imageId: next });
    try {
      await seriesApi.update(fixedSeriesId, { coverImageId: next });
      await seriesStore.reload([fixedSeriesId]);
      onChanged?.();
    } catch (e) {
      setCoverState({ key: markKey, imageId: previous });
      toast(t("op_failed", { msg: (e as Error).message }), "error");
    }
  };
  const seriesCardSubject = { kind: "image" as const, imageId: current.id, entries: allSeries };
  const seriesStrip = fixedPath && !inTrail && (() => {
    const pos = seriesEntries[0]?.seq;
    const [before, after] = t("sv2_viewer_strip", {
      series: "\u0000",
      n: pos ?? "?",
      total: seriesContext?.total ?? "?",
    }).split("\u0000");
    return (
      <button
        ref={seriesStripRef}
        type="button"
        className="sv2-viewer-strip"
        aria-haspopup="dialog"
        aria-expanded={seriesCard}
        onClick={() => setSeriesCard((v) => !v)}
      >
        {fixedPath.archived ? <Icon name="archive" size="sm" /> : <SeriesDot color={fixedPath.color} />}
        <span className="sv2-viewer-strip-text">
          {before}
          <b>{fixedPath.name}</b>
          {after}
        </span>
        {phone && <Icon name="next" size="sm" />}
      </button>
    );
  })();
  const seriesCardLayer =
    seriesCard &&
    (phone ? (
      <Sheet title={fixedPath?.name ?? t("sv2_card_label")} onClose={() => setSeriesCard(false)} hideHead grabDraggable className="sv2-sheet">
        <SeriesInfoCard subject={seriesCardSubject} fixedSeriesId={fixedSeriesId} actions={seriesActions} variant="sheet" onClose={() => setSeriesCard(false)} />
      </Sheet>
    ) : (
      <BadgePopover anchor={seriesStripRef} onClose={() => setSeriesCard(false)}>
        <SeriesInfoCard subject={seriesCardSubject} fixedSeriesId={fixedSeriesId} actions={seriesActions} variant="popover" onClose={() => setSeriesCard(false)} />
      </BadgePopover>
    ));
  const seriesPickerLayer =
    seriesPicking && imageTarget && (
      <BadgePopover anchor={seriesAddRef} onClose={() => setSeriesPicking(false)}>
        <div className="sv2-card popover picking">
          {seriesActions.picker(imageTarget, () => setSeriesPicking(false), true)}
        </div>
      </BadgePopover>
    );
  const showSeriesBlock =
    !inTrail &&
    !(phone && fixedSeriesId) &&
    (fixedSeriesId !== null || (allSeries !== undefined && (allSeries.length > 0 || !!gen)));
  const seriesBlock = showSeriesBlock && (
    <section className="viewer-section sv2-viewer-series" aria-label={t("sv2_viewer_series")}>
      <div className="viewer-section-head">
        <h3>
          {seriesEntries.length > 1
            ? t("sv2_viewer_series_n", { n: seriesEntries.length })
            : t("sv2_viewer_series")}
        </h3>
        {fixedSeriesId ? (
          <button type="button" className="sv2-link" onClick={() => nav.openSeries(fixedSeriesId)}>
            {t("sv2_open_series")}
          </button>
        ) : seriesEntries.length === 0 && imageTarget ? (
          <button
            ref={seriesAddRef}
            type="button"
            className="sv2-link"
            aria-haspopup="dialog"
            aria-expanded={seriesPicking}
            onClick={() => setSeriesPicking((v) => !v)}
          >
            <Icon name="add" size="sm" />
            {t("sv2_add_to_series")}
          </button>
        ) : null}
      </div>
      {seriesEntries.length === 0 ? (
        <p className="sv2-viewer-empty">{t("sv2_not_in_series")}</p>
      ) : (
        <div className="sv2-viewer-rows">
          {seriesEntries.map((entry, i) => {
            const path = seriesStore.get(entry.seriesId);
            if (!path) return null;
            return (
              <button
                key={entry.seriesId}
                type="button"
                className={`sv2-viewer-row${i === 0 ? " is-primary" : ""}`}
                title={t("sv2_open_series")}
                onClick={() => nav.openSeries(entry.seriesId)}
              >
                {path.archived ? <Icon name="archive" size="sm" /> : <SeriesDot color={path.color} />}
                <span className="sv2-viewer-row-theme">
                  {path.theme ? `${path.theme.name} /` : `${t("series_no_theme")} /`}
                </span>
                <span className="sv2-viewer-row-name">{path.name}</span>
                <span className="sv2-viewer-row-pos">{entryPosition(entry, t)}</span>
                <Icon name="next" size="sm" />
              </button>
            );
          })}
        </div>
      )}
      {fixedSeriesId && seriesEntries[0]?.role === "output" && (
        <SeriesMarkToggleRow
          mark={currentMark}
          cover={currentCoverId === current.id}
          phone={phone}
          onMark={(kind) => void setMark(kind)}
          onCover={() => void setCover()}
        />
      )}
    </section>
  );

  const backButton = inTrail && (
    <button type="button" className="viewer-back" onClick={popTrail}>
      <Icon name="prev" size="sm" />
      <span>{trail.length > 1 ? t("viewer_back") : t("viewer_back_to_original")}</span>
    </button>
  );

  return (
    <div className={`viewer-overlay${nested ? " nested" : ""}`} role="dialog" aria-modal="true" onClick={close}>
      <div
        className={`viewer-window${panelHidden ? " panel-hidden" : ""}${phone ? " phone" : ""}${phone && expanded ? " expanded" : ""}`}
        onClick={(e) => e.stopPropagation()}
      >
        <ZoomStage
          image={current}
          panelHidden={panelHidden}
          controlsHidden={controlsHidden}
          starred={starred}
          onToggleStar={toggleStar}
          onTogglePanel={togglePanel}
          onToggleControls={() => setControlsHidden((hidden) => !hidden)}
          onZoomedChange={onZoomedChange}
          onNavigate={multi ? goTo : undefined}
          canNavigatePrev={!atStart}
          canNavigateNext={!atEnd}
          onImageContextMenu={(img, trigger, x, y) =>
            openViewerImageMenu(img, false, trigger, x, y)
          }
        >
          {(phone || panelHidden) && !controlsHidden && (
            <div className="viewer-phone-top">
              <IconButton variant="overlay" size="md" icon="close" label={t("close")} onClick={close} />
              {inTrail ? backButton : multi && <span className="viewer-phone-count">{globalPosition} / {total}</span>}
              <span className="viewer-phone-menu">{moreMenu}</span>
            </div>
          )}
          {inTrail && !phone && !panelHidden && <div className="viewer-stage-back">{backButton}</div>}
          {multi && (
            <>
              <span className="viewer-count">{globalPosition} / {total}</span>
              {/* A click in the outer fifths of the stage switches images. */}
                <button
                  type="button"
                  className="viewer-zone prev"
                  aria-label={t("prev_image")}
                  aria-disabled={edgePrevDisabled}
                  tabIndex={phone ? undefined : -1}
                  aria-hidden={phone ? undefined : true}
                  onClick={() => {
                    if (!edgePrevDisabled) prev();
                  }}
                />
                <button
                  type="button"
                  className="viewer-zone next"
                  aria-label={t("next_image")}
                  aria-disabled={edgeNextDisabled}
                  tabIndex={phone ? undefined : -1}
                  aria-hidden={phone ? undefined : true}
                  onClick={() => {
                    if (!edgeNextDisabled) next();
                  }}
                />
              <IconButton
                className="viewer-nav prev"
                variant="overlay"
                size="lg"
                icon="prev"
                label={t("prev_image")}
                disabled={atStart || navLoading === "prev"}
                hidden={zoomed || phone}
                onClick={prev}
              />
              <IconButton
                className="viewer-nav next"
                variant="overlay"
                size="lg"
                icon="next"
                label={t("next_image")}
                disabled={atEnd || navLoading === "next"}
                hidden={zoomed || phone}
                onClick={next}
              />
            </>
          )}
        </ZoomStage>

        <aside
          ref={sideRef}
          className="viewer-side"
          aria-label={t("image_info")}
          hidden={panelHidden}
          style={phone && sheetH != null ? { height: sheetH, maxHeight: "none", flex: "0 0 auto" } : undefined}
        >
          {phone && (
            <div
              className="viewer-sheet-handle"
              role="separator"
              aria-orientation="horizontal"
              {...sheetDrag}
              onDoubleClick={() => setSheetH(null)}
            />
          )}
          <div className="viewer-top">
            {seriesStrip}
            {inTrail && (
              <nav className="viewer-trail" aria-label={t("viewer_trail")}>
                <button type="button" onClick={() => setTrail([])} title={displayName(base, t)}>
                  {t("viewer_crumb_original")}
                </button>
                {trail.map((step, i) => (
                  <span key={`${i}-${step.img.id}`} className="viewer-trail-step">
                    <Icon name="next" size="sm" />
                    {i === trail.length - 1 ? (
                      <span aria-current="page" title={displayName(step.img, t)}>{step.label}</span>
                    ) : (
                      <button type="button" title={displayName(step.img, t)} onClick={() => setTrail((all) => all.slice(0, i + 1))}>
                        {step.label}
                      </button>
                    )}
                  </span>
                ))}
              </nav>
            )}
            <div className="viewer-head" {...sheetDrag}>
              <h2 className="viewer-name">{displayName(current, t)}</h2>
              <IconButton
                className={`viewer-star${starred ? " is-starred" : ""}`}
                size="md"
                icon="favorite"
                filled={starred}
                label={starred ? t("unfavorite") : t("favorite")}
                aria-pressed={starred}
                onClick={toggleStar}
              />
              <IconButton
                size="md"
                icon="download"
                label={t("download")}
                onClick={() => downloadImage(current)}
              />
              {moreMenu}
              <IconButton
                className="viewer-close"
                size="md"
                icon="close"
                label={t("close")}
                onClick={close}
              />
            </div>
            <div className="viewer-meta" {...sheetDrag}>
              <span className={`badge source-badge ${source}`}>
                <Icon name={source === "upload" ? "uploaded" : "generated"} size="sm" />
                {recordKind === "imported"
                  ? t("imported_badge")
                  : source === "upload" ? t("tag_upload") : t("tag_generated")}
              </span>
              <span>{current.width}×{current.height}</span>
              <span className="sep">·</span>
              <span>
                {format}
                {current.byte_size ? ` · ${fmtBytes(current.byte_size)}` : ""}
              </span>
              <span className="sep">·</span>
              <span>{fmtTime(current.created_at)}</span>
            </div>
            <div className="viewer-actions">
              {canRemoveRef(current.id) ? (
                <Button icon="remove" onClick={() => toggleRef(current)}>
                  {t("remove_ref")}
                </Button>
              ) : (
                <Button variant="primary" icon="addToRefs" onClick={() => toggleRef(current)}>
                  {isRef(current.id) ? t("ref_added") : t("add_to_input")}
                </Button>
              )}
              {onReuse && gen && (
                <Button icon="reuse" onClick={() => onReuse(gen)}>
                  {t("reuse")}
                </Button>
              )}
            </div>
            <div className="viewer-phone-actions">
              {onReuse && gen && (
                <button type="button" onClick={() => onReuse(gen)}>
                  <Icon name="reuse" />
                  {t("reuse")}
                </button>
              )}
              {canRemoveRef(current.id) ? (
                <button type="button" onClick={() => toggleRef(current)}>
                  <Icon name="remove" />
                  {t("remove_ref")}
                </button>
              ) : (
                <button type="button" className="prim" onClick={() => toggleRef(current)}>
                  <Icon name="addToRefs" />
                  {isRef(current.id) ? t("ref_added") : t("phone_use_as_ref")}
                </button>
              )}
              <button type="button" className={starred ? "is-starred" : undefined} aria-pressed={starred} onClick={toggleStar}>
                <Icon name="favorite" filled={starred} />
                {starred ? t("unfavorite") : t("favorite")}
              </button>
              <button type="button" onClick={() => downloadImage(current)}>
                <Icon name="download" />
                {t("download")}
              </button>
            </div>
          </div>

          <div className="viewer-sections">
            {seriesBlock}
            {gen?.prompt && (
              <section className="viewer-section">
                <div className="viewer-section-head">
                  <h3>{t("prompt_label")}</h3>
                  <Button
                    variant="ghost"
                    size="sm"
                    icon={copied ? "check" : "copy"}
                    title={t("copy_prompt")}
                    onClick={copyPrompt}
                  >
                    {copied ? t("copied") : t("copy")}
                  </Button>
                </div>
                <p className="viewer-prompt-text">{gen.prompt}</p>
                <button type="button" className="viewer-prompt-more" aria-expanded={expanded} onClick={() => setExpanded((v) => !v)}>
                  {expanded ? t("phone_show_less_prompt") : t("phone_show_full_prompt")}
                  <Icon name="chevronDown" size="sm" />
                </button>
                <span className="viewer-params">{params}</span>
              </section>
            )}

            {gen?.inputs && gen.inputs.length > 0 && (
              <section className="viewer-section">
                <h3>{t("viewer_inputs", { n: gen.inputs.length })}</h3>
                <div className="viewer-inputs">
                  {gen.inputs.map((im, i) =>
                    im.deleted_at ? (
                      <span key={im.id} className="deleted-tile" title={t("deleted_label")}>
                        <Icon name="imageMissing" />
                      </span>
                    ) : (
                      <span key={im.id} className="viewer-input-wrap">
                        <button
                          type="button"
                          className="viewer-input"
                          aria-label={`${displayName(im, t)} · ${t("viewer_open_input")}`}
                          title={t("viewer_open_input")}
                          {...peekProps(im, t("peek_input", { n: i + 1 }))}
                          onClick={() => {
                            hidePeek();
                            setTrail((all) => [...all, { img: im, label: t("peek_input", { n: i + 1 }) }]);
                          }}
                          onContextMenu={(event) =>
                            openContextMenuFromEvent(event, (trigger, x, y) =>
                              openViewerImageMenu(im, true, trigger, x, y),
                            )
                          }
                          onKeyDown={(event) =>
                            openContextMenuFromKeyboard(event, (trigger, x, y) =>
                              openViewerImageMenu(im, true, trigger, x, y),
                            )
                          }
                        >
                          <img src={imgThumbUrl(im)} alt="" />
                          <span className="pos">{i + 1}</span>
                        </button>
                        <button
                          type="button"
                          className={`viewer-input-add${isRef(im.id) ? " on" : ""}`}
                          aria-label={`${displayName(im, t)} · ${canRemoveRef(im.id) ? t("remove_ref") : t("add_to_input")}`}
                          title={canRemoveRef(im.id) ? t("remove_ref") : isRef(im.id) ? t("ref_added") : t("add_to_input")}
                          aria-pressed={isRef(im.id)}
                          onClick={() => toggleRef(im)}
                        >
                          <Icon name={isRef(im.id) ? "check" : "add"} size="sm" />
                        </button>
                      </span>
                    ),
                  )}
                </div>
              </section>
            )}

            {derivedTotal > 0 && (
              <section className="viewer-section">
                <h3>{t("viewer_derived", { n: derivedTotal })}</h3>
                <div className="viewer-inputs viewer-derived">
                  {derived.map((d, i) => {
                    const out = d.outputImage;
                    if (!out) {
                      const status = derivedStatusLabel(d);
                      const failed = d.status === "blocked" || d.status === "error";
                      return (
                        <span
                          key={d.id}
                          role="img"
                          className={`viewer-derived-status ${d.status}`}
                          aria-label={derivedTitle(d, status)}
                          title={derivedTitle(d, status)}
                        >
                          <Icon
                            name={d.status === "blocked" ? "shield" : failed ? "warning" : d.status === "running" ? "refresh" : "imageMissing"}
                            size="sm"
                          />
                          <span className="small">{status}</span>
                        </span>
                      );
                    }
                    const inBin = !!out.deleted_at;
                    const label = t("peek_derived", { n: i + 1 });
                    return (
                      <button
                        key={d.id}
                        type="button"
                        className={`viewer-input${inBin ? " in-bin" : ""}`}
                        aria-label={`${displayName(out, t)} · ${t("viewer_open_derived")}${inBin ? ` · ${t("viewer_derived_in_bin")}` : ""}`}
                        title={derivedTitle(d, inBin ? t("viewer_derived_in_bin") : undefined)}
                        {...peekProps(out, inBin ? `${label} · ${t("viewer_derived_in_bin")}` : label)}
                        onClick={() => {
                          hidePeek();
                          setTrail((all) => [...all, { img: out, label }]);
                        }}
                        onContextMenu={(event) =>
                          openContextMenuFromEvent(event, (trigger, x, y) =>
                            openViewerImageMenu(out, true, trigger, x, y),
                          )
                        }
                        onKeyDown={(event) =>
                          openContextMenuFromKeyboard(event, (trigger, x, y) =>
                            openViewerImageMenu(out, true, trigger, x, y),
                          )
                        }
                      >
                        <img src={imgThumbUrl(out)} alt="" />
                        {inBin && (
                          <span className="viewer-derived-bin" aria-hidden="true">
                            <Icon name="bin" size="sm" />
                          </span>
                        )}
                      </button>
                    );
                  })}
                  {derived.length < derivedTotal && (
                    <button
                      type="button"
                      className="viewer-derived-more"
                      disabled={derivedLoading}
                      title={t("viewer_derived_more")}
                      onClick={() => void loadMoreDerived()}
                    >
                      +{derivedTotal - derived.length}
                    </button>
                  )}
                </div>
              </section>
            )}

            {(current.tags ?? []).length > 0 && (
              <div className="viewer-phone-tags">
                {(current.tags ?? []).map((tg) => <span key={tg.id}>{tg.name}</span>)}
              </div>
            )}

            {source === "generated" && (
              <section className="viewer-section viewer-section-edit">
                <label htmlFor="viewer-note" className="viewer-section-label">{t("note_label")}</label>
                <textarea
                  id="viewer-note"
                  className="viewer-note"
                  rows={2}
                  value={note}
                  placeholder={t("note_placeholder")}
                  onChange={(e) => setNote(e.target.value)}
                  onBlur={saveNote}
                />
              </section>
            )}

            <section className="viewer-section viewer-section-edit">
              <h3>{t("tags_label")}</h3>
              <TagPicker selected={tagIds} onChange={applyTags} />
            </section>
          </div>
        </aside>
      </div>

      {seriesCardLayer}
      {seriesPickerLayer}
      {seriesActions.dialog}
      {editingGen && (
        <AddHistoryModal
          existing={editingGen}
          onClose={() => setEditingGen(null)}
          onSaved={() => {
            setEditingGen(null);
            refreshGeneration();
            loadRecordKind(current.id);
            onChanged?.();
          }}
        />
      )}
      {creatingRecord && (
        <AddHistoryModal
          initialOutput={current}
          onClose={() => setCreatingRecord(false)}
          onSaved={() => {
            setCreatingRecord(false);
            setSource("generated");
            current.source = "generated";
            loadRecordKind(current.id);
            refreshGeneration();
            onChanged?.();
          }}
        />
      )}
      {duplicatingGen && (
        <AddHistoryModal
          duplicate={duplicatingGen}
          onClose={() => setDuplicatingGen(null)}
          onSaved={() => {
            setDuplicatingGen(null);
            onChanged?.();
          }}
        />
      )}
    </div>
  );
}

const DERIVED_PAGE = 24;

function fmtBytes(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${Math.round(n / 1024)} KB`;
  return `${(n / 1024 / 1024).toFixed(1)} MB`;
}

// "10-19 14:32" in local time; earlier years keep the year.
function fmtTime(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(0, 16);
  const p = (x: number) => String(x).padStart(2, "0");
  const md = `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
  return d.getFullYear() === new Date().getFullYear() ? md : `${d.getFullYear()}-${md}`;
}
