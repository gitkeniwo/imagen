// The one upload queue: every upload entry point goes through `enqueueUpload`,
// and UploadTray shows it. Files go up one request at a time so each has its
// own byte progress, failure and retry.
//
// Two lanes: drag-to-import ("import") and images attached to a composer,
// draft or record ("library"). Each lane is strictly sequential, which keeps
// the server's ids in upload order (see importOrder.ts); the lanes run side by
// side so a reference never waits behind a large import.
//
// It lives outside React: uploads continue when the component that started
// them closes.

import { useSyncExternalStore } from "react";
import { api, ApiError, type ImageRow } from "./api";
import { reverseImportOrder } from "./importOrder";

// A quick upload (a local library) finishes before the tray would show.
const SHOW_AFTER_MS = 1000;
const DONE_LINGER_MS = 4000;
const ETA_AFTER_MS = 3000;

export type UploadStatus = "waiting" | "uploading" | "done" | "skipped" | "failed";
type Lane = "import" | "library";

export interface UploadResult {
  /** Rows that arrived since the last call, in the order the files were given. */
  images: ImageRow[];
  imported: number;
  skipped: number;
  failed: number;
  /** An upload was cancelled mid-request, so the server may have kept it. */
  aborted: boolean;
  /** False when a retry settles the batch again. */
  first: boolean;
  /** Whether the tray is on screen (callers stay quiet then). */
  shown: boolean;
}

type Options = { onSettle: (result: UploadResult) => void } & (
  | { kind: "import"; tagId: number | null }
  // `reversed`: upload back to front, for drops (see importOrder.ts).
  | { kind: "library"; reversed: boolean }
);

interface Batch {
  options: Options;
  /** In the order the files were given. */
  items: Item[];
  settled: boolean;
  settledOnce: boolean;
  aborted: boolean;
}

interface Item {
  id: number;
  batch: Batch;
  lane: Lane;
  file: File;
  status: UploadStatus;
  loaded: number;
  error: string | null;
  row: ImageRow | null;
  delivered: boolean;
}

export interface UploadItemView {
  id: number;
  file: File;
  kind: Lane;
  status: UploadStatus;
  /** 0–1; held below 1 until the server answers. */
  progress: number;
  error: string | null;
  row: ImageRow | null;
}

export interface UploadSnapshot {
  visible: boolean;
  /** In upload order. */
  items: UploadItemView[];
  pending: number;
  failed: number;
  cancelled: number;
  /** Bytes, 0–1. */
  progress: number;
  etaSeconds: number | null;
}

const EMPTY: UploadSnapshot = {
  visible: false,
  items: [],
  pending: 0,
  failed: 0,
  cancelled: 0,
  progress: 0,
  etaSeconds: null,
};

let items: Item[] = [];
let snapshot = EMPTY;
let visible = false;
let cancelled = 0;
let nextId = 1;
let showTimer: number | undefined;
let clearTimer: number | undefined;
// Bytes sent and the clock since the queue last went from idle to busy.
let sentBytes = 0;
let busySince = 0;
// The session expired: the page is leaving for sign-in, don't hold it back.
let signedOut = false;
const active = new Map<Lane, { item: Item; abort: AbortController }>();
const listeners = new Set<() => void>();

const isPending = (item: Item) => item.status === "waiting" || item.status === "uploading";
const pendingCount = () => items.reduce((n, item) => n + (isPending(item) ? 1 : 0), 0);

function emit() {
  let total = 0;
  let loaded = 0;
  let failed = 0;
  const views = items.map((item) => {
    const size = item.file.size || 1;
    total += size;
    loaded += isPending(item) ? item.loaded : size;
    if (item.status === "failed") failed++;
    return {
      id: item.id,
      file: item.file,
      kind: item.lane,
      status: item.status,
      progress: item.status === "uploading" ? Math.min(0.99, item.loaded / size) : 0,
      error: item.error,
      row: item.row,
    };
  });
  const elapsed = Date.now() - busySince;
  const pending = pendingCount();
  const etaSeconds =
    pending && elapsed >= ETA_AFTER_MS && sentBytes > 0
      ? Math.ceil(((total - loaded) / sentBytes) * (elapsed / 1000))
      : null;
  snapshot = {
    visible,
    items: views,
    pending,
    failed,
    cancelled,
    progress: total ? loaded / total : 0,
    etaSeconds,
  };
  listeners.forEach((listener) => listener());
}

function reset() {
  window.clearTimeout(showTimer);
  window.clearTimeout(clearTimer);
  showTimer = clearTimer = undefined;
  items = [];
  visible = false;
  cancelled = 0;
}

/** Called whenever something settles or is removed. */
function afterChange() {
  const pending = pendingCount();
  if (items.some((item) => item.status === "failed")) visible = true;
  const finished = pending === 0;
  const batches = new Set(items.map((item) => item.batch));
  for (const batch of batches) settle(batch);
  if (finished && !items.some((item) => item.status === "failed")) {
    window.clearTimeout(showTimer);
    if (!visible || (items.length === 0 && cancelled === 0)) reset();
    else {
      window.clearTimeout(clearTimer);
      clearTimer = window.setTimeout(() => {
        reset();
        emit();
      }, DONE_LINGER_MS);
    }
  }
  emit();
}

/** Hands a batch's new results to its caller once nothing in it is pending. */
function settle(batch: Batch) {
  if (batch.settled || batch.items.some(isPending)) return;
  batch.settled = true;
  const fresh = batch.items.filter(
    (item) => !item.delivered && (item.status === "done" || item.status === "skipped"),
  );
  fresh.forEach((item) => (item.delivered = true));
  const first = !batch.settledOnce;
  batch.settledOnce = true;
  batch.options.onSettle({
    images: fresh.flatMap((item) => (item.row ? [item.row] : [])),
    imported: fresh.filter((item) => item.status === "done").length,
    skipped: fresh.filter((item) => item.status === "skipped").length,
    failed: batch.items.filter((item) => item.status === "failed").length,
    aborted: batch.aborted,
    first,
    shown: visible,
  });
}

async function pump(lane: Lane) {
  if (active.has(lane)) return;
  const item = items.find((i) => i.lane === lane && i.status === "waiting");
  if (!item) return;
  const abort = new AbortController();
  active.set(lane, { item, abort });
  item.status = "uploading";
  emit();
  let lastEmit = 0;
  const onProgress = (fraction: number) => {
    const loaded = fraction * item.file.size;
    sentBytes += Math.max(0, loaded - item.loaded);
    item.loaded = loaded;
    if (Date.now() - lastEmit < 100) return;
    lastEmit = Date.now();
    emit();
  };
  try {
    const { options } = item.batch;
    if (options.kind === "import") {
      const res = await api.importImage(item.file, options.tagId, onProgress, abort.signal);
      item.status = res.failed ? "failed" : res.skipped ? "skipped" : "done";
    } else {
      const { images } = await api.uploadImage(item.file, onProgress, abort.signal);
      item.row = images[0] ?? null;
      item.status = item.row ? "done" : "failed";
    }
    item.error = item.status === "failed" ? "unreadable" : null;
  } catch (e) {
    if (!abort.signal.aborted) {
      item.status = "failed";
      item.error = e instanceof ApiError ? e.detail : "network";
      if (e instanceof ApiError && e.status === 401) signedOut = true;
    }
  }
  active.delete(lane);
  if (!abort.signal.aborted) afterChange();
  void pump(lane);
}

function start() {
  window.clearTimeout(clearTimer);
  clearTimer = undefined;
  if (pendingCount() === 0) {
    sentBytes = 0;
    busySince = Date.now();
    signedOut = false;
  }
}

export function enqueueUpload(files: File[], options: Options) {
  if (files.length === 0) return;
  // A finished, successful run still on screen makes way for the new one.
  if (pendingCount() === 0 && !items.some((item) => item.status === "failed")) reset();
  start();
  const lane: Lane = options.kind;
  const batch: Batch = { options, items: [], settled: false, settledOnce: false, aborted: false };
  batch.items = files.map((file) => ({
    id: nextId++,
    batch,
    lane,
    file,
    status: "waiting" as const,
    loaded: 0,
    error: null,
    row: null,
    delivered: false,
  }));
  const reversed = options.kind === "import" || options.reversed;
  items.push(...(reversed ? reverseImportOrder(batch.items) : batch.items));
  if (!visible && showTimer === undefined) {
    showTimer = window.setTimeout(() => {
      showTimer = undefined;
      if (pendingCount() === 0) return;
      visible = true;
      emit();
    }, SHOW_AFTER_MS);
  }
  emit();
  void pump(lane);
}

/** Retry one failed file, or all of them. */
export function retryUploads(id?: number) {
  const again = items.filter((i) => i.status === "failed" && (id === undefined || i.id === id));
  if (again.length === 0) return;
  start();
  for (const item of again) {
    item.status = "waiting";
    item.loaded = 0;
    item.error = null;
    item.batch.settled = false;
  }
  emit();
  void pump("import");
  void pump("library");
}

/** Drop everything not yet uploaded, including the requests in flight. */
export function cancelUploads() {
  const dropped = items.filter(isPending);
  if (dropped.length === 0) return;
  for (const { item, abort } of active.values()) {
    item.batch.aborted = true;
    abort.abort();
  }
  cancelled += dropped.length;
  const batches = new Set(dropped.map((item) => item.batch));
  for (const batch of batches) batch.items = batch.items.filter((item) => !isPending(item));
  items = items.filter((item) => !isPending(item));
  // A batch with nothing left is no longer reachable from `items`.
  for (const batch of batches) settle(batch);
  afterChange();
}

/** Forget the failed files. */
export function dismissFailed() {
  const batches = new Set(items.map((item) => item.batch));
  for (const batch of batches) batch.items = batch.items.filter((i) => i.status !== "failed");
  items = items.filter((item) => item.status !== "failed");
  if (pendingCount() === 0) reset();
  emit();
}

const subscribe = (listener: () => void) => {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
};

export function useUploadQueue(): UploadSnapshot {
  return useSyncExternalStore(subscribe, () => snapshot);
}

/** Files still to upload; re-renders only when the number changes. */
export function usePendingUploads(): number {
  return useSyncExternalStore(subscribe, () => snapshot.pending);
}

if (typeof window !== "undefined") {
  // Closing or reloading the page would lose what is still queued. (The Mac
  // app's ⌘Q is guarded by the shell; see quit.rs.)
  window.addEventListener("beforeunload", (e) => {
    if (signedOut || pendingCount() === 0) return;
    e.preventDefault();
    e.returnValue = "";
  });
}
