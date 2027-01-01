import { generatedDate, isDefaultGeneratedName } from "./displayName";
import type {
  AuthenticationCredentialJSON,
  RegistrationCredentialJSON,
  WebAuthnCreationOptionsJSON,
  WebAuthnRequestOptionsJSON,
} from "./webauthn";

// Thin fetch wrapper around the FastAPI backend.

export type SeriesMark = "pick" | "reject";

export interface TagRef {
  id: number;
  name: string;
  color: string | null;
}

export interface Tag extends TagRef {
  cover_image_id: number | null;
  count: number;
  created_at: string;
}

export interface ImageRow {
  id: number;
  sha256?: string;
  filename: string;
  mime: string;
  width: number;
  height: number;
  byte_size?: number;
  source: "upload" | "generated";
  starred: number;
  note?: string | null;
  created_at: string;
  deleted_at?: string | null;
  tags?: TagRef[];
  // Set on History output thumbnails so the viewer can restore the exact grid
  // page even when the page also contains records without output images.
  generation_offset?: number;
  // Set on data scoped to one series (series-v2 marks).
  mark?: SeriesMark | null;
}

// Which records produce an image (GET /api/images/records): `none` = no
// record (Uploaded or an orphan output), `imported` = manual records only,
// `app` = made in the app. `latest` is the newest record id.
export type ImageRecordKind = "none" | "imported" | "app";
export interface ImageRecordInfo {
  id: number;
  kind: ImageRecordKind;
  latest: number | null;
}

export interface ConvertSkipped {
  missing: number;
  has_records: number;
  in_app: number;
  no_records: number;
}
// Opaque: handed back to undoConvert as-is.
export type ConvertSnapshot = Record<string, unknown>;
export interface ConvertResult {
  converted: number;
  skipped: ConvertSkipped;
  snapshots?: ConvertSnapshot[];
}

// Batch edit of records (newest record per image).
export interface BatchField<T> {
  mixed: boolean;
  value: T | null;
}
export interface BatchRecordSummary {
  records: number;
  noRecord: number;
  fields: {
    prompt: BatchField<string>;
    model: BatchField<string>;
    aspectRatio: BatchField<string>;
    resolution: BatchField<string>;
    provider: BatchField<ProviderId>;
    status: BatchField<Generation["status"]>;
    seriesId: BatchField<number>;
    inputIds: BatchField<number[]>;
  };
}
export interface BatchRecordEdit {
  imageIds: number[];
  prompt?: { mode: "replace" | "append"; text: string };
  model?: string;
  aspectRatio?: string;
  resolution?: string;
  provider?: ProviderId;
  status?: "success" | "blocked" | "error";
  seriesId?: number | null;
  inputs?: { mode: "replace" | "append"; imageIds: number[] };
}

export interface Generation {
  id: number;
  prompt: string;
  // Missing on rows from an older backend: treat as "vertex" (providerOf).
  provider?: ProviderId;
  model: string;
  aspect_ratio: string | null;
  resolution: string | null;
  status: "running" | "success" | "blocked" | "error" | "aborted" | "note";
  error_message: string | null;
  raw_finish: string | null;
  output_image_id: number | null;
  created_at: string;
  source: "vertex" | "manual";
  client_task_id: string | null;
  marker_color: MarkerColor | null;
  duration_ms: number | null;
  attempts: number | null;
  // Series the record is filed under (missing on an older backend).
  series_id?: number | null;
  inputs?: ImageRow[];
  outputImage?: ImageRow | null;
  generation_offset?: number;
  // Position in the distinct live-output-image sequence used by the viewer.
  output_index?: number;
  // Set when the API returns a record inside a series.
  mark?: SeriesMark | null;
}

// A later generation that used an image as one of its inputs (reverse
// lineage, GET /api/images/{id}/derived). `prompt` is capped server-side.
export interface DerivedGeneration {
  id: number;
  status: Generation["status"];
  prompt: string;
  promptTruncated: boolean;
  model: string;
  provider?: ProviderId;
  source: "vertex" | "manual";
  error_message: string | null;
  raw_finish: string | null;
  created_at: string;
  // null for blocked / failed / running records and purged outputs; an output
  // in the recycle bin keeps its row with `deleted_at` set.
  outputImage: ImageRow | null;
}

export interface DerivedPage {
  generations: DerivedGeneration[];
  total: number;
  limit: number;
  offset: number;
}

export type HistoryResult = "success" | "blocked" | "error";

export type MarkerColor = "red" | "orange" | "yellow" | "green" | "blue" | "purple" | "pink";

export const MARKER_COLORS: Array<{ id: MarkerColor; hex: string }> = [
  { id: "red", hex: "#ef4444" },
  { id: "orange", hex: "#f97316" },
  { id: "yellow", hex: "#eab308" },
  { id: "green", hex: "#22c55e" },
  { id: "blue", hex: "#3b82f6" },
  { id: "purple", hex: "#8b5cf6" },
  { id: "pink", hex: "#ec4899" },
];

export type TaskStatus =
  | "pending"
  | "running"
  | "cancelling"
  | "success"
  | "blocked"
  | "error"
  | "aborted"
  | "skipped";

// The durable, reusable part of a generation task. Composer, drafts and queue
// all exchange this shape so fields cannot silently drift between features.
export interface TaskSpec {
  prompt: string;
  provider: ProviderId;
  model: string;
  aspectRatio: string;
  resolution: string | null;
  format: string;
  inputs: ImageRow[];
  outputImages?: ImageRow[];
  tagIds: number[];
  skipIfPrecedingSucceeds?: boolean;
  markerColor?: MarkerColor | null;
  // Series the generation is filed under (null/undefined = none).
  seriesId?: number | null;
}

// A client-side queued generation task (snapshot of the composer at submit time).
export interface QueueTask extends TaskSpec {
  id: string;
  status: TaskStatus;
  // When (ms epoch) this task may actually be dispatched to the backend. Until
  // then it sits in the "undo send" countdown window and can be cancelled with
  // a guaranteed no-charge (the request is never sent).
  dispatchAt: number;
  // Live backend phase while running (polled); undefined until first poll.
  phase?: TaskPhase;
  // Remote only: the connection dropped while this ran. The Mac keeps going;
  // the result is reconciled from history once the connection is back.
  interrupted?: boolean;
  // Cloud only: paused on 429 daily_limit (no auto-retry; user resumes).
  pausedReason?: "daily_limit" | null;
  limitInfo?: { used?: number; limit?: number; resetsAt?: string } | null;
  message?: string | null;
  text?: string | null;
  rawFinish?: string | null;
  durationMs?: number | null;
  attempts?: number | null;
  outputImage?: ImageRow | null;
}

export interface Draft {
  id: number;
  prompt: string;
  provider?: ProviderId;
  model: string;
  aspect_ratio: string | null;
  resolution: string | null;
  output_format: string;
  skip_if_preceding_succeeds: number;
  pinned: number;
  legacy_generation_id: number | null;
  created_at: string;
  updated_at: string;
  inputImages: ImageRow[];
  outputImages: ImageRow[];
  tags: TagRef[];
  series_id?: number | null;
}

export interface DraftBody {
  prompt: string;
  provider: ProviderId;
  model: string;
  aspectRatio?: string | null;
  resolution?: string | null;
  outputFormat: string;
  skipIfPrecedingSucceeds: boolean;
  pinned?: boolean;
  inputImageIds: number[];
  outputImageIds: number[];
  tagIds: number[];
  seriesId?: number | null;
}

export const draftToTaskSpec = (draft: Draft): TaskSpec => ({
  prompt: draft.prompt,
  provider: providerOf(draft),
  model: normalizeModelId(draft.model),
  aspectRatio: draft.aspect_ratio ?? "1:1",
  resolution: draft.resolution,
  format: draft.output_format,
  inputs: draft.inputImages,
  outputImages: draft.outputImages,
  tagIds: draft.tags.map((tag) => tag.id),
  skipIfPrecedingSucceeds: !!draft.skip_if_preceding_succeeds,
  seriesId: draft.series_id ?? null,
});

export interface GenerateResult {
  status: "success" | "blocked" | "error" | "aborted";
  message: string | null;
  text: string | null;
  generation: Generation | null;
  outputImage: ImageRow | null;
  inputImageIds: number[];
}

export interface GenerateBody {
  prompt: string;
  provider: ProviderId;
  model: string;
  aspectRatio?: string | null;
  resolution?: string | null;
  outputFormat: string;
  inputImageIds: number[];
  uploadImageIds: number[];
  tagIds?: number[];
  clientTaskId?: string;
  markerColor?: MarkerColor | null;
  seriesId?: number | null;
}

export interface ManualGenerationBody {
  prompt: string;
  provider: ProviderId;
  model: string;
  aspectRatio?: string | null;
  resolution?: string | null;
  status: "success" | "blocked" | "error";
  source: "vertex" | "manual";
  errorMessage?: string | null;
  inputImageIds: number[];
  outputImageId?: number | null;
  createdAt?: string | null;
  // Omit on PATCH to keep the stored series; explicit null clears it.
  seriesId?: number | null;
}

// Live progress of an in-flight generation (polled while a task is running).
export interface TaskPhase {
  phase: "sent" | "retrying" | "waiting" | "unknown";
  attempt?: number;
  code?: number | null;
  delay?: number;
}

export interface CostBasisRow {
  provider: ProviderId;
  model: string;
  resolution: string | null;
  count: number;
}

export type StatPeriod = "day" | "week" | "month" | "year" | "all";

export interface SeriesPoint {
  label: string;
  total: number;
  success: number;
  blocked: number;
  error: number;
  aborted: number;
  other: number;
  // Per-bucket success counts, so the chart tooltip can price a single bar.
  cost_basis: CostBasisRow[];
}

// All metrics for a single time window — the whole dashboard switches together.
export interface PeriodStats {
  total: number;
  by_status: Record<string, number>;
  by_model: Record<string, number>;
  by_provider: Record<string, number>;
  cost_basis: CostBasisRow[];
  images: { total: number; by_source: Record<string, number>; bytes: number };
  chart: SeriesPoint[];
  // Bucket unit chosen by the backend for this window (the "all" window picks
  // it from the actual data span).
  chart_unit: "hour" | "day" | "week" | "month" | "year";
  // Calendar bounds of this window; "all" uses the data span.
  range: { from: string; to: string } | null;
  // Most common blocked/error causes: `code` is a raw_finish the UI localizes;
  // `message` is the stored text when there is no code.
  failures: { code: string | null; message: string | null; count: number }[];
}

export interface Stats {
  periods: Record<StatPeriod, PeriodStats>;
  tags: number;
  first_at: string | null;
  last_at: string | null;
}

// Row IDs restart at 1 in every library, so the URL carries the content hash:
// an old library's cached bytes for the same ID can never be reused here.
type MediaRef = Pick<ImageRow, "id" | "sha256">;
const mediaVersion = (img: MediaRef) => (img.sha256 ?? "").slice(0, 16);
export const imgFileUrl = (img: MediaRef) => `/api/images/${img.id}/file?v=${mediaVersion(img)}`;
export const imgThumbUrl = (img: MediaRef) => `/api/images/${img.id}/thumb?v=${mediaVersion(img)}`;
export const batchDownloadUrl = (ids: number[]) =>
  `/api/images/batch-download?ids=${ids.join(",")}`;

const DOWNLOAD_EXT: Record<string, string> = {
  "image/png": "png",
  "image/jpeg": "jpg",
  "image/jpg": "jpg",
  "image/webp": "webp",
  "image/gif": "gif",
};

/**
 * User-facing download name, matching the backend Content-Disposition rule.
 * Keeps a valid existing extension (including .jpeg), otherwise appends or
 * replaces it from the image MIME. Colons in generated timestamps become
 * hyphens; the stored filename in the database is unchanged.
 */
export function downloadName(img: ImageRow): string {
  const ext = DOWNLOAD_EXT[(img.mime || "").toLowerCase()] ?? "png";
  const generated = isDefaultGeneratedName(img) ? generatedDate(img.filename) : null;
  if (generated) {
    const pad = (n: number) => String(n).padStart(2, "0");
    return `imagen-${generated.getFullYear()}${pad(generated.getMonth() + 1)}${pad(generated.getDate())}-${pad(generated.getHours())}${pad(generated.getMinutes())}${pad(generated.getSeconds())}.${ext}`;
  }
  const raw = (img.filename || "")
    .trim()
    .replace(/\\/g, "/")
    .split("/")
    .pop()
    ?.replace(/[\u0000-\u001f\u007f]/g, "") ?? "";
  if (!raw || raw === "." || raw === "..") {
    return `imagen-${img.id}.${ext}`;
  }

  const dot = raw.lastIndexOf(".");
  const suffix = dot > 0 ? raw.slice(dot + 1).toLowerCase() : "";
  const valid = ext === "jpg" ? ["jpg", "jpeg"] : [ext];
  let name: string;
  if (valid.includes(suffix)) {
    name = raw;
  } else if (dot > 0) {
    name = `${raw.slice(0, dot)}.${ext}`;
  } else {
    name = `${raw}.${ext}`;
  }
  return name.replace(/:/g, "-");
}

const MODEL_ALIASES: Record<string, string> = {
  "gemini-3-pro-image-preview": "gemini-3-pro-image",
};

export const normalizeModelId = (model: string) => MODEL_ALIASES[model] ?? model;

// --- Providers --------------------------------------------------------------

export type ProviderId = "vertex" | "gemini";

export const PROVIDER_IDS: ProviderId[] = ["vertex", "gemini"];

export const isProviderId = (value: unknown): value is ProviderId =>
  PROVIDER_IDS.includes(value as ProviderId);

// Rows written before providers existed (or by an older backend) are Vertex.
export const providerOf = (row: { provider?: string | null }): ProviderId =>
  isProviderId(row.provider) ? row.provider : "vertex";

// One model as a provider serves it. Empty lists disable that control.
export interface ModelSpec {
  id: string;
  label: string;
  resolutions: string[];
  aspectRatios: string[];
  outputFormats: string[];
  // Formats produced by converting locally (the API itself can't return them).
  transcodes: string[];
}

export interface ProviderInfo {
  id: ProviderId;
  label: string;
  enabled: boolean;
  configured: boolean;
  // Non-secret, provider-specific. LAN devices get neither project nor keyLast4.
  detail: {
    project?: string | null;
    location?: string;
    keySource?: "env" | "saved" | null;
    keyLast4?: string | null;
    keyStorage?: string;
  };
  models: ModelSpec[];
}

export interface ProviderCheck {
  ok: boolean;
  message: string;
  models: string[];
  // Gemini only: whether each model's expected wire id is visible to the key.
  expected?: { id: string; wireId: string; found: boolean }[];
}

export class ApiError extends Error {
  detail: string;
  data: unknown;
  status: number;

  constructor(detail: string, data: unknown, status: number) {
    super(detail);
    this.name = "ApiError";
    this.detail = detail;
    this.data = data;
    this.status = status;
  }
}

// Errors only the Mac app's local gateway sends (see the API notes: never 401,
// which would send the app to the web sign-in page).
export function isCloudGatewayDetail(detail: unknown): boolean {
  return (
    detail === "cloud_unreachable" ||
    detail === "cloud_token_invalid" ||
    detail === "cloud_version_mismatch" ||
    detail === "cloud_library_mismatch"
  );
}

async function handle<T>(res: Response): Promise<T> {
  if (!res.ok) {
    let detail = res.statusText;
    let data: unknown = null;
    try {
      data = await res.json();
      detail = (data as { detail?: string }).detail ?? detail;
    } catch {
      /* ignore */
    }
    // LAN session expired or was revoked on the Mac: back to the code page.
    if (res.status === 401 && detail === "remote_auth_required") {
      location.href = "/login";
    }
    if (
      res.status === 401 &&
      detail === "auth_required" &&
      location.pathname !== "/login" &&
      location.pathname !== "/setup"
    ) {
      location.href = "/login";
    }
    if (
      res.status === 403 &&
      detail === "setup_required" &&
      location.pathname !== "/setup"
    ) {
      location.href = "/setup";
    }
    // Mac app on a cloud library: let the connection state react at once
    // instead of waiting for the next heartbeat.
    if (isCloudGatewayDetail(detail)) {
      window.dispatchEvent(new CustomEvent("imagen:cloud-error"));
    }
    throw new ApiError(detail, data, res.status);
  }
  return res.json() as Promise<T>;
}

// fetch() can't report upload progress, so uploads use XHR and hand the
// answer to `handle` like any other request.
function postWithProgress<T>(
  url: string,
  body: FormData,
  onProgress: (fraction: number) => void,
  signal: AbortSignal,
): Promise<T> {
  return new Promise<Response>((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    const abort = () => xhr.abort();
    xhr.open("POST", url);
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable && e.total > 0) onProgress(e.loaded / e.total);
    };
    xhr.onload = () =>
      resolve(new Response(xhr.responseText, { status: xhr.status, statusText: xhr.statusText }));
    xhr.onerror = () => reject(new TypeError("network error"));
    xhr.onabort = () => reject(new DOMException("aborted", "AbortError"));
    xhr.onloadend = () => signal.removeEventListener("abort", abort);
    signal.addEventListener("abort", abort);
    xhr.send(body);
  }).then((res) => handle<T>(res));
}

export interface VertexConfig {
  project: string | null;
  location: string;
  configured: boolean;
}

export interface LibraryInfo {
  path: string;
  name: string;
  desktop: boolean;
  images: number;
  bytes: number;
  history: number;
  // Opaque per-library id (a path hash). Namespaces the local composer draft.
  key: string;
  // Mac app with a local library: the folder is in iCloud Drive.
  icloud?: boolean;
  // Mac app with a cloud library open.
  library_id?: string;
  url?: string | null;
  // Desktop only: recently opened libraries (current one excluded). `index`
  // is the shell's own list position used by imagen-action://open-recent/<n>.
  recent: {
    index: number;
    path?: string;
    id?: string;
    name: string;
    opened_at: number | null;
    exists: boolean;
  }[];
}

const jsonInit = (method: string, body?: unknown): RequestInit => ({
  method,
  headers: { "Content-Type": "application/json" },
  body: body === undefined ? undefined : JSON.stringify(body),
});

// Short-lived tags cache: Library/History/TagPicker all request /api/tags on
// mount and on every refresh, usually within the same second. The TTL is kept
// short because tag *counts* change as images are tagged/removed elsewhere.
let tagsCache: { at: number; promise: Promise<{ tags: Tag[] }> } | null = null;
const TAGS_CACHE_TTL_MS = 5000;

function invalidateTags() {
  tagsCache = null;
}

// Filters shared by the Library list, its ids and its timeline.
export interface LibraryFilters {
  source?: string;
  tag?: number;
  starred?: boolean;
  q?: string;
}

export interface ImageTimeline {
  // Drafts: records pinned above the calendar section.
  pinned?: number;
  days: { day: string; count: number; first_index: number }[];
  // [start_index, day] wherever the day changes, in list order (first at 0).
  runs: [number, string][];
  total: number;
}

export interface GenerationFilters {
  tag?: number;
  q?: string;
  starred?: boolean;
  kind?: "vertex" | "manual";
  // Outcome: "error" also matches cancelled requests.
  status?: HistoryResult;
  model?: string;
  provider?: ProviderId;
  withOutput?: boolean;
  // A series id, or "none" for records outside every series.
  series?: number | "none";
}

export interface DraftFilters {
  q?: string;
}

function libraryFilterQuery(params: LibraryFilters): URLSearchParams {
  const q = new URLSearchParams();
  if (params.source) q.set("source", params.source);
  if (params.tag) q.set("tag", String(params.tag));
  if (params.starred) q.set("starred", "true");
  if (params.q && params.q.trim()) q.set("q", params.q.trim());
  return q;
}

function generationFilterQuery(params: GenerationFilters): URLSearchParams {
  const q = new URLSearchParams();
  if (params.tag) q.set("tag", String(params.tag));
  if (params.q && params.q.trim()) q.set("q", params.q.trim());
  if (params.starred) q.set("starred", "true");
  if (params.kind) q.set("kind", params.kind);
  if (params.status) q.set("status", params.status);
  if (params.model) q.set("model", params.model);
  if (params.provider) q.set("provider", params.provider);
  if (params.withOutput) q.set("with_output", "true");
  if (params.series !== undefined) q.set("series", String(params.series));
  return q;
}

function draftFilterQuery(params: DraftFilters): URLSearchParams {
  const q = new URLSearchParams();
  if (params.q && params.q.trim()) q.set("q", params.q.trim());
  return q;
}

// Detached generations: POST /api/generate answers 202 at once and every
// running task's result (and live phase) comes back through ONE long-poll,
// GET /api/generate/wait. Holding a streaming POST per task used up the
// browser's ~6 connections per origin: at five running tasks thumbnails and
// API calls shared one socket, and a sixth long request stalled the page.
interface WaitResponse {
  revision: number;
  results: Record<string, GenerateResult>;
  progress: Record<string, TaskPhase>;
  unknown: string[];
}
type Waiter = { resolve: (r: GenerateResult) => void; reject: (e: unknown) => void };
const waiters = new Map<string, Waiter>();
const progressListeners = new Set<(progress: Record<string, TaskPhase>) => void>();
let waitLoopRunning = false;

function settle(id: string, outcome: { result: GenerateResult } | { error: unknown }) {
  const w = waiters.get(id);
  if (!w) return;
  waiters.delete(id);
  if ("result" in outcome) w.resolve(outcome.result);
  else w.reject(outcome.error);
}

async function runWaitLoop() {
  waitLoopRunning = true;
  let since = -1;
  let failures = 0;
  while (waiters.size > 0) {
    const ids = [...waiters.keys()];
    let res: WaitResponse;
    try {
      const q = new URLSearchParams({ ids: ids.join(","), since: String(since) });
      res = await handle<WaitResponse>(await fetch(`/api/generate/wait?${q.toString()}`));
      failures = 0;
    } catch (err) {
      // The Mac app's gateway reports a dropped link as a 502, not a TypeError.
      const dropped = !(err instanceof ApiError) || err.detail === "cloud_unreachable";
      // A dropped link fails these tasks as a dropped streaming request did
      // (App marks remote ones "interrupted"), after two quiet retries.
      if (dropped && ++failures < 3) {
        await new Promise((r) => setTimeout(r, 1000));
        continue;
      }
      failures = 0;
      ids.forEach((id) => settle(id, { error: err }));
      continue;
    }
    since = res.revision;
    for (const [id, result] of Object.entries(res.results)) settle(id, { result });
    for (const id of res.unknown) {
      settle(id, { error: new ApiError("The server no longer knows this generation.", null, 404) });
    }
    progressListeners.forEach((listener) => listener(res.progress));
  }
  waitLoopRunning = false;
}

function awaitDetached(cid: string): Promise<GenerateResult> {
  return new Promise((resolve, reject) => {
    waiters.set(cid, { resolve, reject });
    if (!waitLoopRunning) void runWaitLoop();
  });
}

export const api = {
  async getProviders(): Promise<{ providers: ProviderInfo[] }> {
    return handle(await fetch("/api/providers", { cache: "no-store" }));
  },
  async setProviderEnabled(id: ProviderId, enabled: boolean): Promise<{ providers: ProviderInfo[] }> {
    return handle(await fetch(`/api/providers/${id}`, jsonInit("PUT", { enabled })));
  },
  async setGeminiKey(key: string): Promise<{ providers: ProviderInfo[] }> {
    return handle(await fetch("/api/providers/gemini/key", jsonInit("PUT", { key })));
  },
  async deleteGeminiKey(): Promise<{ providers: ProviderInfo[] }> {
    return handle(await fetch("/api/providers/gemini/key", { method: "DELETE" }));
  },
  async checkProvider(id: ProviderId): Promise<ProviderCheck> {
    return handle(await fetch(`/api/providers/${id}/check`, { method: "POST" }));
  },
  async getVertex(): Promise<VertexConfig> {
    return handle(await fetch("/api/settings/vertex"));
  },
  async getLibrary(): Promise<LibraryInfo> {
    return handle(await fetch("/api/settings/library"));
  },
  async setVertex(project: string, location: string): Promise<VertexConfig> {
    return handle(
      await fetch("/api/settings/vertex", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ project, location }),
      }),
    );
  },
  // One file per request; `uploadQueue.ts` is the only caller.
  async uploadImage(
    file: File,
    onProgress: (fraction: number) => void,
    signal: AbortSignal,
  ): Promise<{ images: ImageRow[] }> {
    const fd = new FormData();
    fd.append("files", file);
    return postWithProgress("/api/images", fd, onProgress, signal);
  },
  // Drag-to-import: a new file becomes Imported (bare manual record, optional
  // tag); a file already in the library is skipped untouched.
  async importImage(
    file: File,
    tagId: number | null,
    onProgress: (fraction: number) => void,
    signal: AbortSignal,
  ): Promise<{ imported: number; skipped: number; failed: number; ids: number[] }> {
    const fd = new FormData();
    fd.append("files", file);
    if (tagId !== null) fd.append("tagId", String(tagId));
    return postWithProgress("/api/images/import", fd, onProgress, signal);
  },
  async imageRecords(ids: number[]): Promise<{ items: ImageRecordInfo[] }> {
    if (ids.length === 0) return { items: [] };
    return handle(await fetch(`/api/images/records?ids=${ids.join(",")}`, { cache: "no-store" }));
  },
  async convertImages(imageIds: number[], to: "imported" | "upload"): Promise<ConvertResult> {
    return handle(await fetch("/api/images/convert", jsonInit("POST", { imageIds, to })));
  },
  async undoConvert(snapshots: ConvertSnapshot[]): Promise<{ restored: number }> {
    return handle(await fetch("/api/images/convert/undo", jsonInit("POST", { snapshots })));
  },
  async listImages(
    params: LibraryFilters & { limit?: number; offset?: number } = {},
    signal?: AbortSignal,
  ): Promise<{ images: ImageRow[]; total: number }> {
    const q = libraryFilterQuery(params);
    if (params.limit) q.set("limit", String(params.limit));
    if (params.offset) q.set("offset", String(params.offset));
    return handle(await fetch(`/api/images?${q.toString()}`, { signal }));
  },
  // Ids only, same filters and order as `listImages` (range / select-all).
  async listImageIds(
    params: LibraryFilters & { offset?: number; limit?: number },
    signal?: AbortSignal,
  ): Promise<{ ids: number[]; total: number }> {
    const q = libraryFilterQuery(params);
    if (params.limit) q.set("limit", String(params.limit));
    if (params.offset) q.set("offset", String(params.offset));
    return handle(await fetch(`/api/images/ids?${q.toString()}`, { signal }));
  },
  // Per-day counts; `first_index` is the day's first position in list order.
  async imageTimeline(params: LibraryFilters): Promise<ImageTimeline> {
    const q = libraryFilterQuery(params);
    q.set("tz", String(-new Date().getTimezoneOffset()));
    return handle(await fetch(`/api/images/timeline?${q.toString()}`));
  },
  // Restore saved composer references: live rows only, in the requested order.
  async lookupImages(ids: number[]): Promise<{ images: ImageRow[] }> {
    if (ids.length === 0) return { images: [] };
    return handle(await fetch(`/api/images/lookup?ids=${ids.join(",")}`));
  },
  async patchImage(
    id: number,
    body: {
      starred?: boolean;
      filename?: string;
      note?: string;
      source?: "upload" | "generated";
    },
  ) {
    return handle(
      await fetch(`/api/images/${id}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      }),
    );
  },
  async deleteImage(id: number) {
    return handle(await fetch(`/api/images/${id}`, { method: "DELETE" }));
  },
  async listBin(
    params: { limit?: number; offset?: number } = {},
  ): Promise<{ images: ImageRow[]; total: number }> {
    const q = new URLSearchParams();
    if (params.limit) q.set("limit", String(params.limit));
    if (params.offset) q.set("offset", String(params.offset));
    return handle(await fetch(`/api/images/bin?${q.toString()}`));
  },
  async restoreImage(id: number) {
    return handle(await fetch(`/api/images/${id}/restore`, { method: "POST" }));
  },
  async purgeImage(id: number) {
    return handle(await fetch(`/api/images/${id}/purge`, { method: "DELETE" }));
  },
  async emptyBin(): Promise<{ purged: number }> {
    return handle(await fetch(`/api/images/bin/empty`, { method: "POST" }));
  },
  async generate(body: GenerateBody, signal?: AbortSignal): Promise<GenerateResult> {
    // With a clientTaskId the request is detached (202) and the result
    // arrives through the shared wait loop; without one it streams as before.
    const detach = Boolean(body.clientTaskId);
    const res = await handle<GenerateResult | { accepted: true; clientTaskId: string }>(
      await fetch("/api/generate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...body, model: normalizeModelId(body.model), detach }),
        signal,
      }),
    );
    return "accepted" in res ? awaitDetached(res.clientTaskId) : res;
  },
  /** Live phases of detached tasks, delivered with every wait response. */
  onGenerateProgress(listener: (progress: Record<string, TaskPhase>) => void): () => void {
    progressListeners.add(listener);
    return () => progressListeners.delete(listener);
  },
  async cancelGenerate(cid: string): Promise<{ ok: boolean }> {
    return handle(
      await fetch(`/api/generate/cancel/${cid}`, { method: "POST" }),
    );
  },
  async updateGenerationMarker(cid: string, markerColor: MarkerColor | null) {
    return handle(
      await fetch(`/api/generations/by-client/${encodeURIComponent(cid)}/marker`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ markerColor }),
      }),
    );
  },
  async getStats(): Promise<Stats> {
    return handle(await fetch("/api/stats"));
  },
  async listDrafts(
    params: DraftFilters & { limit?: number; offset?: number; pinned?: boolean } = {},
    signal?: AbortSignal,
  ): Promise<{ drafts: Draft[]; total: number }> {
    const q = draftFilterQuery(params);
    if (params.limit) q.set("limit", String(params.limit));
    if (params.offset) q.set("offset", String(params.offset));
    if (params.pinned !== undefined) q.set("pinned", String(params.pinned));
    return handle(await fetch(`/api/drafts?${q.toString()}`, { signal }));
  },
  async draftsTimeline(params: DraftFilters): Promise<ImageTimeline> {
    const q = draftFilterQuery(params);
    q.set("tz", String(-new Date().getTimezoneOffset()));
    return handle(await fetch(`/api/drafts/timeline?${q.toString()}`));
  },
  async createDraft(body: DraftBody): Promise<Draft> {
    return handle(
      await fetch("/api/drafts", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      }),
    );
  },
  async updateDraft(id: number, body: Partial<DraftBody>): Promise<Draft> {
    return handle(
      await fetch(`/api/drafts/${id}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      }),
    );
  },
  async deleteDraft(id: number): Promise<{ deleted: number }> {
    return handle(await fetch(`/api/drafts/${id}`, { method: "DELETE" }));
  },
  async listGenerations(
    params: GenerationFilters & {
      limit?: number;
      offset?: number;
      uniqueOutputs?: boolean;
    } = {},
    signal?: AbortSignal,
  ): Promise<{
    generations: Generation[];
    total: number;
    output_total: number;
    output_offset: number;
  }> {
    const q = generationFilterQuery(params);
    if (params.limit) q.set("limit", String(params.limit));
    if (params.offset) q.set("offset", String(params.offset));
    if (params.uniqueOutputs) q.set("unique_outputs", "true");
    return handle(await fetch(`/api/generations?${q.toString()}`, { signal }));
  },
  async generationTimeline(params: GenerationFilters): Promise<ImageTimeline> {
    const q = generationFilterQuery(params);
    q.set("tz", String(-new Date().getTimezoneOffset()));
    return handle(await fetch(`/api/generations/timeline?${q.toString()}`));
  },
  async listGenerationIds(
    params: GenerationFilters & { offset?: number; limit?: number },
    signal?: AbortSignal,
  ): Promise<{ ids: number[]; total: number }> {
    const q = generationFilterQuery(params);
    if (params.limit) q.set("limit", String(params.limit));
    if (params.offset) q.set("offset", String(params.offset));
    return handle(await fetch(`/api/generations/ids?${q.toString()}`, { signal }));
  },
  async derivedGenerations(imageId: number, offset = 0, limit = 24): Promise<DerivedPage> {
    return handle(await fetch(`/api/images/${imageId}/derived?offset=${offset}&limit=${limit}`));
  },
  async generationByOutput(imageId: number): Promise<Generation | null> {
    return handle(await fetch(`/api/generations/by-output/${imageId}`));
  },
  async getGeneration(id: number): Promise<Generation> {
    return handle(await fetch(`/api/generations/${id}`, { cache: "no-store" }));
  },
  // series-v2 B1a: every record that uses an image (output or input).
  async generationsByImage(imageId: number): Promise<{ generations: ImageUse[] }> {
    return handle(await fetch(`/api/generations/by-image/${imageId}`, { cache: "no-store" }));
  },
  async imageSeries(imageIds: number[]): Promise<{ items: { imageId: number; series: ImageSeriesEntry[] }[] }> {
    return handle(await fetch(`/api/generations/image-series?ids=${imageIds.join(",")}`, { cache: "no-store" }));
  },
  async seriesPositions(generationIds: number[]): Promise<{ items: SeriesPosition[] }> {
    return handle(await fetch(`/api/generations/series-position?ids=${generationIds.join(",")}`, { cache: "no-store" }));
  },
  async batchRecordSummary(imageIds: number[]): Promise<BatchRecordSummary> {
    return handle(await fetch("/api/generations/batch-summary", jsonInit("POST", { imageIds })));
  },
  async batchEditRecords(
    body: BatchRecordEdit,
  ): Promise<{ updated: number; skipped: number; series: number[] }> {
    return handle(await fetch("/api/generations/batch-edit", jsonInit("POST", body)));
  },
  async createManualGeneration(body: ManualGenerationBody): Promise<Generation> {
    return handle(
      await fetch("/api/generations/manual", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      }),
    );
  },
  async updateGeneration(id: number, body: ManualGenerationBody): Promise<Generation> {
    return handle(
      await fetch(`/api/generations/${id}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      }),
    );
  },
  async listTags(): Promise<{ tags: Tag[] }> {
    if (tagsCache && Date.now() - tagsCache.at < TAGS_CACHE_TTL_MS) {
      return tagsCache.promise;
    }
    const promise = fetch("/api/tags").then((res) => handle<{ tags: Tag[] }>(res));
    tagsCache = { at: Date.now(), promise };
    promise.catch(invalidateTags); // never cache a failure
    return promise;
  },
  async createTag(name: string, color?: string): Promise<Tag> {
    const tag = await handle<Tag>(
      await fetch("/api/tags", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name, color }),
      }),
    );
    invalidateTags();
    return tag;
  },
  async updateTag(
    id: number,
    body: { name?: string; color?: string; coverImageId?: number },
  ): Promise<Tag> {
    const tag = await handle<Tag>(
      await fetch(`/api/tags/${id}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      }),
    );
    invalidateTags();
    return tag;
  },
  async deleteTag(id: number) {
    const res = await handle(await fetch(`/api/tags/${id}`, { method: "DELETE" }));
    invalidateTags();
    return res;
  },
  async batchTag(imageIds: number[], tagIds: number[], op: "add" | "remove") {
    const res = await handle(
      await fetch("/api/tags/batch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ imageIds, tagIds, op }),
      }),
    );
    invalidateTags();
    return res;
  },
};

// --- Series -------------------------------------------------------------------

export type SeriesKind = "theme" | "series";
export type SeriesStatus = "success" | "blocked" | "error" | "aborted";

export interface SeriesStats {
  tries: number;
  success: number;
  blocked: number;
  error: number;
  aborted: number;
  running: number;
  records: number;
  drafts: number;
  picks: number;
  last_at: string | null;
  // Most recent finished attempts, oldest first (status bar).
  strip: SeriesStatus[];
  // Collage: explicit cover, picks in series order, then newest successes.
  cover: ImageRow[];
}

export interface SeriesNode extends SeriesStats {
  id: number;
  kind: SeriesKind;
  parent_id: number | null;
  name: string;
  color: string | null;
  /** Explicit cover; null = automatic fallback. */
  cover_image_id: number | null;
  archived: number;
  created_at: string;
  updated_at: string;
  next_seq: number;
}

export interface ThemeNode extends SeriesNode {
  series: SeriesNode[];
}

export interface SeriesTree {
  themes: ThemeNode[];
  unthemed: SeriesNode[];
}

export interface SeriesDetail extends SeriesNode {
  theme: { id: number; name: string; color: string | null; archived: number } | null;
  outputs: { generation_id: number; image: ImageRow }[];
  /** Resolved cover (explicit or automatic). */
  cover_image: ImageRow | null;
}

export interface SeriesPrevious {
  id: number;
  seq: number;
  prompt: string;
  provider: ProviderId;
  model: string;
  aspect_ratio: string | null;
  resolution: string | null;
  status: Generation["status"];
  input_ids: number[];
}

export interface SeriesGeneration extends Generation {
  seq: number;
  previous: SeriesPrevious | null;
}

export interface SeriesTimeline {
  generations: SeriesGeneration[];
  total: number;
  counts: {
    all: number; success: number; blocked: number; error: number;
    picks: number; rejects: number;
  };
}

// series-v2 B3: versions = consecutive attempts with the same configuration.
export interface SeriesVersionParams {
  model: string | null;
  aspect_ratio: string | null;
  resolution: string | null;
  input_ids: number[];
}

export interface SeriesVersionAttempt {
  id: number;
  seq: number;
  status: Generation["status"];
  provider: ProviderId;
  source: Generation["source"];
  created_at: string;
  error_message: string | null;
  raw_finish: string | null;
  duration_ms: number | null;
  attempts: number | null;
  marker_color: MarkerColor | null;
  output_image_id: number | null;
  outputImage: ImageRow | null;
  mark: SeriesMark | null;
}

export type SeriesVersionParam = "model" | "aspect_ratio" | "resolution" | "inputs";

export interface SeriesVersion {
  version: number;
  key: string;
  first_seq: number;
  last_seq: number;
  prompt: string;
  params: SeriesVersionParams;
  changed_params: SeriesVersionParam[];
  prompt_changed: boolean;
  base_version: number | null;
  base_prompt: string | null;
  base_params: SeriesVersionParams | null;
  base_hidden: boolean;
  inputs: ImageRow[];
  /** Attempts left by the status filter, in series order (at most 200). */
  attempts: SeriesVersionAttempt[];
  attempts_total: number;
  counts: { all: number; success: number; blocked: number; error: number; aborted: number };
  hidden: boolean;
}

export interface SeriesVersions {
  versions: SeriesVersion[];
  total: number;
  next_cursor: number | null;
  order_custom: boolean;
}

// series-v2 B4: the whole series order (small) and the reorder endpoints.
export interface SeriesOrderItem {
  id: number;
  seq: number;
  version: number;
  /** Index into `SeriesOrder.keys` (the version configuration). */
  k: number;
  status: Generation["status"];
  created_at: string;
  output_image_id: number | null;
}

export interface SeriesOrder {
  items: SeriesOrderItem[];
  keys: string[];
  order_custom: boolean;
}

export interface SeriesReorderResult {
  order_custom: boolean;
  /** Every record whose #N changed, in new order. */
  changed: { id: number; seq: number; old_seq: number | null }[];
  /** reset only: the full order before, for Undo. */
  previous_order?: number[];
}

export interface SeriesImportPreview {
  tagId: number;
  found: number;
  inOtherSeries: number;
  failedSamePrompt: number;
  failedInOtherSeries: number;
  total: number;
}

// --- series-v2 B1a: series context of records and images ---------------------

/** One series an image belongs to. `role` = how that series' records use it. */
export interface ImageSeriesEntry {
  seriesId: number;
  generationId: number;
  role: "output" | "input";
  seq: number | null;
  total: number | null;
  /** vK of that record (series-v2 B3); missing on an older backend. */
  version?: number | null;
  /** This image's mark in that series, when it is an output. */
  mark?: SeriesMark | null;
}

/** A record's place in its series (#N · vK). */
export interface SeriesPosition {
  generationId: number;
  seriesId: number | null;
  seq: number | null;
  total: number | null;
  version: number | null;
  mark?: SeriesMark | null;
}

export interface ImageUse extends Omit<Generation, "inputs" | "outputImage"> {
  role: "output" | "input";
  seq: number | null;
}

export interface SeriesAssignBody {
  generationIds?: number[];
  draftIds?: number[];
  imageIds?: number[];
}

export interface SeriesPatch {
  name?: string;
  color?: string | null;
  parentId?: number | null;
  archived?: boolean;
  coverImageId?: number | null;
}

export type SeriesRecordFilter = HistoryResult | SeriesMark;

export const seriesApi = {
  async tree(archived: "0" | "1" | "all" = "all"): Promise<SeriesTree> {
    return handle(await fetch(`/api/series?archived=${archived}`, { cache: "no-store" }));
  },
  async get(id: number): Promise<SeriesDetail> {
    return handle(await fetch(`/api/series/${id}`, { cache: "no-store" }));
  },
  async create(body: {
    kind: SeriesKind;
    name: string;
    parentId?: number | null;
    color?: string | null;
  }): Promise<SeriesDetail> {
    return handle(await fetch("/api/series", jsonInit("POST", body)));
  },
  async update(id: number, patch: SeriesPatch): Promise<SeriesDetail> {
    return handle(await fetch(`/api/series/${id}`, jsonInit("PATCH", patch)));
  },
  async remove(id: number): Promise<{ deleted: number; movedSeries: number; clearedGenerations: number }> {
    return handle(await fetch(`/api/series/${id}`, { method: "DELETE" }));
  },
  async assign(
    id: number,
    body: SeriesAssignBody,
  ): Promise<{ generations: number; drafts: number; moved: number }> {
    return handle(await fetch(`/api/series/${id}/assign`, jsonInit("POST", body)));
  },
  async unassign(body: SeriesAssignBody): Promise<{ generations: number; drafts: number }> {
    return handle(await fetch("/api/series/unassign", jsonInit("POST", body)));
  },
  async timeline(
    id: number,
    params: { status?: SeriesRecordFilter; limit?: number; offset?: number } = {},
  ): Promise<SeriesTimeline> {
    const q = new URLSearchParams();
    if (params.status) q.set("status", params.status);
    if (params.limit) q.set("limit", String(params.limit));
    if (params.offset) q.set("offset", String(params.offset));
    return handle(await fetch(`/api/series/${id}/generations?${q.toString()}`, { cache: "no-store" }));
  },
  // series-v2 B3: the Changes view, paged by version (newest first).
  async versions(
    id: number,
    params: { status?: SeriesRecordFilter; cursor?: number | null; limit?: number } = {},
  ): Promise<SeriesVersions> {
    const q = new URLSearchParams();
    if (params.status) q.set("status", params.status);
    if (params.cursor) q.set("cursor", String(params.cursor));
    if (params.limit) q.set("limit", String(params.limit));
    return handle(await fetch(`/api/series/${id}/versions?${q.toString()}`, { cache: "no-store" }));
  },
  // series-v2 B4: custom order.
  async order(id: number): Promise<SeriesOrder> {
    return handle(await fetch(`/api/series/${id}/order`, { cache: "no-store" }));
  },
  async reorder(
    id: number,
    body: { generationIds: number[]; before?: number; after?: number },
  ): Promise<SeriesReorderResult> {
    return handle(await fetch(`/api/series/${id}/reorder`, jsonInit("POST", body)));
  },
  async reorderReset(id: number): Promise<SeriesReorderResult> {
    return handle(await fetch(`/api/series/${id}/reorder/reset`, { method: "POST" }));
  },
  async reorderRestore(id: number, generationIds: number[]): Promise<SeriesReorderResult> {
    return handle(await fetch(`/api/series/${id}/reorder/restore`, jsonInit("POST", { generationIds })));
  },
  async setMark(
    id: number,
    imageId: number,
    kind: SeriesMark | null,
  ): Promise<{
    series_id: number;
    image_id: number;
    kind: SeriesMark | null;
    created_at: string | null;
  }> {
    return handle(await fetch(`/api/series/${id}/marks/${imageId}`, jsonInit("PUT", { kind })));
  },
  async clearPicks(id: number): Promise<{ cleared: number }> {
    return handle(await fetch(`/api/series/${id}/marks/clear`, jsonInit("POST", { kind: "pick" })));
  },
  async membership(
    imageIds: number[],
  ): Promise<{ items: { imageId: number; generationIds: number[]; seriesIds: number[] }[] }> {
    return handle(await fetch(`/api/series/membership?imageIds=${imageIds.join(",")}`));
  },
  async importPreview(tagId: number): Promise<SeriesImportPreview> {
    return handle(await fetch(`/api/series/import/preview?tag=${tagId}`));
  },
  async importFromTag(body: {
    tagId: number;
    name: string;
    parentId?: number | null;
    color?: string | null;
    includeFailed: boolean;
  }): Promise<{ series: SeriesDetail; assigned: number; preview: SeriesImportPreview }> {
    return handle(await fetch("/api/series/import", jsonInit("POST", body)));
  },
};

// The catalog (GET /api/providers) is the source of truth for what each model
// accepts. These are display fallbacks only: full names for tooltips, and
// labels for records whose provider is off or whose catalog hasn't loaded.
export const DEFAULT_MODEL = "gemini-3-pro-image";
// Shown while the catalog loads, so the option rows don't jump in later.
export const FALLBACK_ASPECT_RATIOS = [
  "1:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4", "9:16", "16:9", "21:9",
];
export const FALLBACK_RESOLUTIONS = ["1K", "2K", "4K"];

export const MODEL_LABELS: Record<string, string> = {
  "gemini-3-pro-image": "Nano Banana Pro (3 Pro)",
  "gemini-2.5-flash-image": "Nano Banana (2.5 Flash)",
};

export const PROVIDER_LABELS: Record<ProviderId, string> = {
  vertex: "Vertex AI",
  gemini: "Gemini API",
};

export const OUTPUT_FORMATS = [
  { id: "image/jpeg", label: "JPG" },
  { id: "image/png", label: "PNG" },
];

// Upper bound for "enqueue this task N times" (a retry group).
export const MAX_TASK_ATTEMPTS = 20;

// --- Remote (LAN) & Cloud session -------------------------------------------

export type SessionKind = "local" | "cloud";
export type CloudAuthType = "passkey" | "token" | "recovery" | "setup";

export interface CloudAuthPrincipal {
  type: CloudAuthType;
  id: string;
  name: string | null;
  created_at: string | number;
}

export interface SessionInfo {
  remote: boolean;
  host_name: string | null;
  role: "owner" | "admin" | "member";
  // Opaque current-library identity; lets the heartbeat detect library
  // changes without running the full library summary query.
  library_key?: string | null;
  kind?: SessionKind;
  api_version?: number;
  library_id?: string | null;
  library_name?: string | null;
  public_url?: string | null;
  capabilities?: string[];
  auth?: CloudAuthPrincipal | null;
  device: {
    name: string;
    created_at: number;
    role?: "admin" | "member";
    role_since?: number | null;
    remember?: boolean;
  } | null;
}

export interface RemoteAddress {
  iface: string;
  ip: string;
  kind: "wifi" | "ethernet" | "tailscale" | "other";
}

export interface RemoteDevice {
  id: string;
  name: string;
  ip: string;
  created_at: number;
  last_seen: number;
  active: boolean;
  running: number;
  role: "admin" | "member";
  role_since: number | null;
  remember: boolean;
}

export type RemoteState = "off" | "idle" | "active" | "no_code" | "blocked";

export interface RemoteStatus {
  available: boolean;
  enabled: boolean;
  state: RemoteState;
  // blocked: firewall | port_in_use | no_network; off: too_many_attempts.
  reason: string | null;
  port: number;
  require_code: boolean;
  code: string | null;
  addresses: RemoteAddress[];
  local_name: string | null;
  host_name: string;
  devices: RemoteDevice[];
  // Open LAN (no code): someone is using it, but there are no sessions to list.
  anon_active: boolean;
  anon_running: number;
  failed_last_hour: number;
  keep_awake: boolean;
  awake_now: boolean;
  firewall: "ok" | "blocked" | "unknown";
}

export interface RemoteConfigPatch {
  enabled?: boolean;
  port?: number;
  require_code?: boolean;
  keep_awake?: boolean;
}

export type RemoteLoginResult =
  | { ok: true }
  | { ok: false; error: "wrong_code"; remaining: number }
  | { ok: false; error: "locked"; retryAfter: number }
  | { ok: false; error: "network" };

// --- Desktop shell bridge ---------------------------------------------------

export interface DesktopClientState {
  queued: number;
  running: number;
  // Files not yet uploaded: quitting would lose them.
  uploading: number;
  lang: "zh" | "en";
}

export const desktopApi = {
  // Host window only: report the in-memory queue so the menubar icon and the
  // quit guard can count pending work. 404 on LAN/older backends — ignore.
  async reportClient(state: DesktopClientState): Promise<{ ok: boolean }> {
    return handle(await fetch("/api/desktop/client", jsonInit("PUT", state)));
  },
};

export const settingsApi = {
  async switchLibrary(index: number, id: string, force = false): Promise<{ ok: true }> {
    return handle(
      await fetch(
        "/api/settings/library/switch",
        jsonInit("POST", { index, id, force }),
      ),
    );
  },
};

export const remoteApi = {
  async session(): Promise<SessionInfo> {
    return handle(await fetch("/api/session", { cache: "no-store" }));
  },
  async hello(): Promise<{ host_name: string; require_code: boolean; server?: boolean }> {
    return handle(await fetch("/api/remote/hello", { cache: "no-store" }));
  },
  async login(code: string, name: string, remember: boolean): Promise<RemoteLoginResult> {
    let res: Response;
    try {
      res = await fetch("/api/remote/login", jsonInit("POST", { code, name, remember }));
    } catch {
      return { ok: false, error: "network" };
    }
    if (res.ok) return { ok: true };
    try {
      const body = await res.json();
      if (body.error === "wrong_code") {
        return { ok: false, error: "wrong_code", remaining: Number(body.remaining) || 0 };
      }
      if (body.error === "locked") {
        return { ok: false, error: "locked", retryAfter: Number(body.retry_after) || 60 };
      }
    } catch {
      /* fall through */
    }
    return { ok: false, error: "network" };
  },
  async logout(): Promise<void> {
    await handle(await fetch("/api/remote/logout", jsonInit("POST")));
  },
  // Host-only management calls (404 on the LAN listener).
  async status(): Promise<RemoteStatus> {
    return handle(await fetch("/api/remote/status", { cache: "no-store" }));
  },
  async configure(patch: RemoteConfigPatch): Promise<RemoteStatus> {
    return handle(await fetch("/api/remote/config", jsonInit("PUT", patch)));
  },
  async regenerateCode(): Promise<RemoteStatus> {
    return handle(await fetch("/api/remote/code/regenerate", jsonInit("POST")));
  },
  async signOutDevice(id: string): Promise<RemoteStatus> {
    return handle(await fetch(`/api/remote/sessions/${id}`, { method: "DELETE" }));
  },
  async signOutAll(): Promise<RemoteStatus> {
    return handle(await fetch("/api/remote/sessions", { method: "DELETE" }));
  },
  async setRole(id: string, role: "admin" | "member"): Promise<RemoteStatus> {
    return handle(
      await fetch(`/api/remote/sessions/${id}/role`, jsonInit("PUT", { role })),
    );
  },
};

// --- Cloud authentication, storage & limits ---------------------------------

export interface CloudAuthState {
  setup_required: boolean;
  library_name: string;
}

export interface CloudPasskey {
  id: string;
  name: string;
  transports: string[] | null;
  backed_up: boolean;
  created_at: string;
  last_used_at: string | null;
}

export interface CloudSessionItem {
  id: string;
  kind: "setup" | "passkey" | "recovery";
  passkey_id: string | null;
  name: string | null;
  created_at: string;
  expires_at: string;
  last_seen_at: string | null;
  is_current: boolean;
}

export interface CloudTokenItem {
  id: string;
  name: string;
  last4: string;
  created_at: string;
  expires_at: string | null;
  last_used_at: string | null;
}

export interface CreatedCloudToken extends CloudTokenItem {
  token: string;
}

export interface CloudAccessInfo {
  passkeys: CloudPasskey[];
  sessions: CloudSessionItem[];
  tokens: CloudTokenItem[];
  current_session_id: string;
  recovery_configured: boolean;
}

export interface StorageBucketCounts {
  count: number;
  bytes: number;
}

export interface LocalStorageInfo {
  kind: "local";
  path: string;
  originals: StorageBucketCounts;
  thumbs: StorageBucketCounts;
  backups: StorageBucketCounts;
  db_bytes: number;
}

// The local library a cloud library takes uploads from.
export interface UploadBinding {
  library_name: string;
  host_name: string;
  first_bound_at: string;
  last_upload_at: string | null;
  // Only when a local library asks: the recorded one is that library.
  mine?: boolean;
}

export interface UploadSource {
  single_source: boolean;
  binding: UploadBinding | null;
}

export interface CloudStorageInfo {
  kind: "cloud";
  upload_source: UploadSource;
  library_name: string;
  public_url: string;
  bucket: string;
  endpoint: string;
  region: string;
  access_key_last4: string;
  separate_backup_bucket: boolean;
  originals: StorageBucketCounts;
  thumbs: StorageBucketCounts;
  db_bytes: number;
  pending_deletes: StorageBucketCounts;
  backup: {
    status: string;
    last_backup_at: string | null;
    last_write_at: string | null;
  };
}

export type StorageInfo = LocalStorageInfo | CloudStorageInfo;

export interface CloudLimits {
  daily_limit: number;
  used_today: number;
  resets_at: string;
  concurrency: number;
  running: number;
  waiting: number;
}

export const cloudAuthApi = {
  async state(): Promise<CloudAuthState> {
    return handle(await fetch("/api/auth/state", { cache: "no-store" }));
  },
  async setupBegin(code: string): Promise<{ ok: true }> {
    return handle(await fetch("/api/auth/setup/begin", jsonInit("POST", { code })));
  },
  async setupFinish(remember = false): Promise<{ ok: true }> {
    return handle(await fetch("/api/auth/setup/finish", jsonInit("POST", { remember })));
  },
  async registerOptions(): Promise<{
    challenge_id: string;
    options: WebAuthnCreationOptionsJSON;
  }> {
    return handle(await fetch("/api/auth/register/options", jsonInit("POST")));
  },
  async registerVerify(
    challenge_id: string,
    credential: RegistrationCredentialJSON,
    name?: string | null,
  ): Promise<CloudPasskey> {
    return handle(
      await fetch(
        "/api/auth/register/verify",
        jsonInit("POST", { challenge_id, credential, name }),
      ),
    );
  },
  async loginOptions(): Promise<{
    challenge_id: string;
    options: WebAuthnRequestOptionsJSON;
  }> {
    return handle(await fetch("/api/auth/login/options", jsonInit("POST")));
  },
  async loginVerify(
    challenge_id: string,
    credential: AuthenticationCredentialJSON,
    remember: boolean,
  ): Promise<{ ok: true }> {
    return handle(
      await fetch(
        "/api/auth/login/verify",
        jsonInit("POST", { challenge_id, credential, remember }),
      ),
    );
  },
  async recoveryLogin(
    code: string,
    remember = false,
  ): Promise<{ ok: true; recovery: true }> {
    return handle(await fetch("/api/auth/recovery", jsonInit("POST", { code, remember })));
  },
  async regenerateRecovery(): Promise<{ code: string }> {
    return handle(await fetch("/api/auth/recovery/regenerate", jsonInit("POST")));
  },
  async logout(): Promise<{ ok: true }> {
    return handle(await fetch("/api/auth/logout", jsonInit("POST")));
  },
  async getAccess(): Promise<CloudAccessInfo> {
    return handle(await fetch("/api/auth/access", { cache: "no-store" }));
  },
  async renamePasskey(id: string, name: string): Promise<CloudPasskey> {
    return handle(
      await fetch(`/api/auth/passkeys/${encodeURIComponent(id)}`, jsonInit("PATCH", { name })),
    );
  },
  async deletePasskey(id: string): Promise<{ ok: true }> {
    return handle(
      await fetch(`/api/auth/passkeys/${encodeURIComponent(id)}`, { method: "DELETE" }),
    );
  },
  async revokeSession(id: string): Promise<{ ok: true }> {
    return handle(
      await fetch(`/api/auth/sessions/${encodeURIComponent(id)}`, { method: "DELETE" }),
    );
  },
  async revokeOtherSessions(): Promise<{ ok: true; revoked: number }> {
    return handle(await fetch("/api/auth/sessions?others=1", { method: "DELETE" }));
  },
  async createToken(
    name: string,
    expires_days: null | 90 | 365,
  ): Promise<CreatedCloudToken> {
    return handle(await fetch("/api/auth/tokens", jsonInit("POST", { name, expires_days })));
  },
  async revokeToken(id: string): Promise<{ ok: true }> {
    return handle(
      await fetch(`/api/auth/tokens/${encodeURIComponent(id)}`, { method: "DELETE" }),
    );
  },
};

export const storageApi = {
  async get(): Promise<StorageInfo> {
    return handle(await fetch("/api/storage", { cache: "no-store" }));
  },
  async test(): Promise<{ ok: true; latency_ms: number }> {
    return handle(await fetch("/api/storage/test", { method: "POST" }));
  },
  async setSingleSource(value: boolean): Promise<UploadSource> {
    return handle(await fetch("/api/storage/upload-source", jsonInit("PUT", { single_source: value })));
  },
  async setName(name: string): Promise<{ library_name: string }> {
    return handle(await fetch("/api/storage/name", jsonInit("PATCH", { name })));
  },
};

export const limitsApi = {
  async get(): Promise<CloudLimits> {
    return handle(await fetch("/api/limits", { cache: "no-store" }));
  },
  async setDailyLimit(daily_limit: number): Promise<CloudLimits> {
    return handle(await fetch("/api/limits", jsonInit("PUT", { daily_limit })));
  },
};

// --- Mac app: saved cloud libraries and their image cache --------------------
// Answered by the local backend or gateway itself; never proxied to a server.

export interface CloudLibrary {
  id: string;
  name: string;
  url: string;
  opened_at: string | number;
  has_token: boolean;
  cache_bytes: number;
}

export type CloudCheckStatus =
  | "ok"
  | "unauthorized"
  | "unreachable"
  | "not_imagen"
  | "app_too_old"
  | "server_too_old";

export interface CloudCheck {
  status: CloudCheckStatus;
  library_id: string | null;
  library_name: string | null;
  api_version: number;
  server_api_version: number | null;
  images?: number;
  history?: number;
}

export type CacheKind = "originals" | "thumbs";
export type CacheLimitGb = 1 | 2 | 5 | 10 | null;
export type CacheIdleDays = 7 | 30 | 90 | null;

export interface CloudCacheSummary {
  total_bytes: number;
  by_kind: Record<CacheKind, { count: number; bytes: number }>;
  by_library: { library_id: string; name: string; total_bytes: number }[];
  disk: { total_bytes: number; free_bytes: number };
  settings: { limit_gb: CacheLimitGb; max_idle_days: CacheIdleDays };
}

const libraryPath = (id: string) => `/api/cloud-libraries/${encodeURIComponent(id)}`;

export const cloudLibraryApi = {
  async list(): Promise<CloudLibrary[]> {
    return handle(await fetch("/api/cloud-libraries", { cache: "no-store" }));
  },
  async check(url: string, token: string): Promise<CloudCheck> {
    return handle(await fetch("/api/cloud-libraries/check", jsonInit("POST", { url, token })));
  },
  async add(url: string, token: string): Promise<CloudLibrary> {
    return handle(await fetch("/api/cloud-libraries", jsonInit("POST", { url, token })));
  },
  async replaceToken(id: string, token: string): Promise<CloudLibrary> {
    return handle(await fetch(`${libraryPath(id)}/token`, jsonInit("PUT", { token })));
  },
  async remove(id: string): Promise<{ ok: true; freed_bytes: number }> {
    return handle(await fetch(libraryPath(id), { method: "DELETE" }));
  },
};

// Copying the open local library to a cloud library (Mac app backend only).
export interface CloudUploadCounts {
  images: number;
  generations: number;
  drafts: number;
  tags: number;
  series: number;
}

export interface CloudUploadSkipped {
  images: number;
  generations: number;
  drafts: number;
}

export interface CloudUploadSkippedFile {
  id: number;
  name: string;
  file: string;
  reason: "missing" | "unreadable" | "too_large" | "refused";
}

export interface CloudUploadPreview {
  library_id: string;
  library_name: string;
  first: boolean;
  since: string | null;
  counts: CloudUploadCounts;
  bytes: number;
  up_to_date: boolean;
  skipped: CloudUploadSkipped;
  skipped_files?: CloudUploadSkippedFile[];
  binding: UploadBinding | null;
  single_source: boolean;
  // The cloud takes uploads from another library only.
  mismatch: boolean;
}

export interface CloudUploadStatus {
  state: "idle" | "running" | "done" | "error" | "cancelled" | "interrupted";
  phase: "preparing" | "uploading" | "committing" | null;
  library_id: string | null;
  library_name: string | null;
  counts: CloudUploadCounts | null;
  files_total: number;
  files_done: number;
  bytes_total: number;
  bytes_done: number;
  skipped: CloudUploadSkipped;
  skipped_files?: CloudUploadSkippedFile[];
  error: { code: string; update_side?: "local" | "cloud" } | null;
}

export interface OriginalFile {
  id: number;
  name: string;
  file: string;
}

export interface OriginalsScan {
  total: number;
  checked: number;
  next: number | null;
  changed: OriginalFile[];
  broken: OriginalFile[];
}

export const originalsApi = {
  async scan(after: number): Promise<OriginalsScan> {
    return handle(await fetch(`/api/originals/scan?after=${after}`, { method: "POST" }));
  },
  async refresh(ids: number[]): Promise<{ refreshed: number; duplicates: number }> {
    return handle(await fetch("/api/originals/refresh", jsonInit("POST", { ids })));
  },
};

export const cloudUploadApi = {
  async status(): Promise<CloudUploadStatus> {
    return handle(await fetch("/api/cloud-upload", { cache: "no-store" }));
  },
  async preview(libraryId: string): Promise<CloudUploadPreview> {
    return handle(await fetch("/api/cloud-upload/preview", jsonInit("POST", { library_id: libraryId })));
  },
  async start(libraryId: string): Promise<CloudUploadStatus> {
    return handle(await fetch("/api/cloud-upload", jsonInit("POST", { library_id: libraryId })));
  },
  async cancel(): Promise<CloudUploadStatus> {
    return handle(await fetch("/api/cloud-upload", { method: "DELETE" }));
  },
  async rebind(libraryId: string): Promise<{ binding: UploadBinding }> {
    return handle(await fetch("/api/cloud-upload/rebind", jsonInit("POST", { library_id: libraryId })));
  },
};

export const cloudCacheApi = {
  async get(): Promise<CloudCacheSummary> {
    return handle(await fetch("/api/cloud-cache", { cache: "no-store" }));
  },
  async update(
    patch: Partial<CloudCacheSummary["settings"]>,
  ): Promise<CloudCacheSummary> {
    return handle(await fetch("/api/cloud-cache", jsonInit("PUT", patch)));
  },
  async clear(target: { kinds?: CacheKind[]; library?: string }): Promise<{ freed_bytes: number }> {
    const q = new URLSearchParams();
    if (target.kinds) q.set("kinds", target.kinds.join(","));
    if (target.library) q.set("library", target.library);
    return handle(await fetch(`/api/cloud-cache?${q.toString()}`, { method: "DELETE" }));
  },
};

// Every generation this backend is running right now, LAN devices included.
export async function desktopActivity(): Promise<{ generating: number }> {
  return handle(await fetch("/api/desktop/activity", { cache: "no-store" }));
}
