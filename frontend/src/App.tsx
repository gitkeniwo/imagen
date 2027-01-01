import {
  type CSSProperties,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { queueCounts } from "./queueReport";
import {
  api,
  ApiError,
  desktopApi,
  DraftBody,
  ImageRow,
  Generation,
  MarkerColor,
  MAX_TASK_ATTEMPTS,
  PROVIDER_LABELS,
  ProviderId,
  providerOf,
  QueueTask,
  type Tag,
  TaskSpec,
} from "./api";
import { useSideImportDrop } from "./components/SideImportDrop";
import type { ComposerDraft } from "./composerDraft";
import { fitSettings, useProviders } from "./useProviders";
import { useI18n } from "./i18n";
import Generate from "./pages/Generate";
import Library from "./pages/Library";
import History from "./pages/History";
import Favorites from "./pages/Favorites";
import SettingsModal, {
  type SettingsSection,
} from "./components/SettingsModal";
import RemoteIndicator, { RemoteChip } from "./components/RemoteIndicator";
import CloudIndicator from "./components/CloudIndicator";
import { useRemote } from "./remote";
import AddHistoryModal from "./components/AddHistoryModal";
import UsageDashboard from "./components/UsageDashboard";
import ImageViewer, { loadSeriesViewerContext, type ViewerPager, type ViewerSeriesContext } from "./components/ImageViewer";
import { SeriesNavProvider } from "./seriesContext";
import HoverPeek from "./components/HoverPeek";
import UploadTray from "./components/UploadTray";
import { usePendingUploads } from "./uploadQueue";
import FullscreenManager, { type ManagerPanel } from "./components/FullscreenManager";
import Drafts from "./pages/Drafts";
import Bin from "./pages/Bin";
import PhoneTabBar, { type PhoneTab } from "./components/PhoneTabBar";
import MoreMenu, { type MorePage } from "./components/MoreMenu";
import { useIsPhone } from "./useIsPhone";
import { useBackLayer } from "./backStack";
import PanelTabs from "./components/ui/PanelTabs";
import ComposerTabs from "./components/ComposerTabs";
import { usePanelCounts } from "./usePanelCounts";
import { useToast } from "./components/Toast";
import Icon from "./components/ui/Icon";
import { Button, IconButton } from "./components/ui/Button";
import appIcon from "./assets/app-icon.png";
import { isRefDrag } from "./imageDrag";
import { uuid } from "./uuid";
import { useComposerWorkspaces } from "./useComposerWorkspaces";
import { shellAction } from "./shell";
import Series from "./pages/Series";
import { SeriesContextProvider, useSeriesState } from "./seriesStore";

export type SidebarPanel = "library" | "history" | "favorites" | "drafts" | "series";

export interface Prefill {
  prompt: string;
  provider: ProviderId;
  model: string;
  aspectRatio: string | null;
  resolution: string | null;
}

// Concurrency is user-adjustable (see CONCURRENCY_KEY). Default 1 = serial:
// preview models like Nano Banana Pro have very low quota, and several requests
// in flight mutually starve the quota bucket → all get 429 → all stall. Serial
// lets a single request land within quota. Running tasks hold no connection
// each (api.generate submits detached and shares one wait long-poll), so the
// cap is about quota, not the browser's ~6 connections per origin.
const CONCURRENCY_KEY = "imagen-max-concurrency";
const CLOUD_CONCURRENCY_KEY = "imagen-server-concurrency";
const DEFAULT_CONCURRENCY = 1;
const MAX_CONCURRENCY = 5;
const CLOUD_DEFAULT_CONCURRENCY = 10;
const CLOUD_MAX_CONCURRENCY = 10;
// "Undo send" window: a submitted task counts down this many seconds before the
// request is actually dispatched to Vertex. Cancelling within the window is a
// guaranteed no-charge (nothing was sent). 0 = send immediately.
const UNDO_SECONDS_KEY = "imagen-undo-send-seconds";
const DEFAULT_UNDO_SECONDS = 5;
const SIDEBAR_WIDTH_KEY = "imagen-sidebar-width";
const PHONE_TAB_KEY = "imagen-phone-tab";
const DEFAULT_SIDEBAR_WIDTH = 340;
const MIN_SIDEBAR_WIDTH = 260;
const SIDEBAR_MAX_RATIO = 0.7;

// 640–920px (tablet split view, narrow desktop windows): start narrower so the
// main column keeps usable width. Only the unset default is affected; a width
// the user dragged and saved is used as-is.
function defaultSidebarWidth() {
  if (window.innerWidth < 920) {
    return Math.max(
      MIN_SIDEBAR_WIDTH,
      Math.min(DEFAULT_SIDEBAR_WIDTH, Math.round(window.innerWidth * 0.45)),
    );
  }
  return DEFAULT_SIDEBAR_WIDTH;
}

function initialSidebarWidth() {
  // Number(null) is 0, so an unset key must be caught before coercion or the
  // default is silently replaced by the clamp floor.
  const raw = localStorage.getItem(SIDEBAR_WIDTH_KEY);
  if (raw === null) return defaultSidebarWidth();
  const saved = Number(raw);
  return Number.isFinite(saved) && saved > 0
    ? Math.max(MIN_SIDEBAR_WIDTH, saved)
    : defaultSidebarWidth();
}

function initialPhoneTab(): PhoneTab {
  const saved = localStorage.getItem(PHONE_TAB_KEY);
  return saved === "create" || saved === "history" || saved === "series" || saved === "more"
    ? saved
    : "library";
}

function initialConcurrency() {
  const v = Number(localStorage.getItem(CONCURRENCY_KEY));
  return Number.isInteger(v) && v >= 1 && v <= MAX_CONCURRENCY
    ? v
    : DEFAULT_CONCURRENCY;
}

function initialCloudConcurrency() {
  const v = Number(localStorage.getItem(CLOUD_CONCURRENCY_KEY));
  return Number.isInteger(v) && v >= 1 && v <= CLOUD_MAX_CONCURRENCY
    ? v
    : CLOUD_DEFAULT_CONCURRENCY;
}

function initialUndoSeconds() {
  // An unset key must yield the default: Number(null) is 0, which would pass
  // the range check and silently disable the undo-send window for new users.
  const raw = localStorage.getItem(UNDO_SECONDS_KEY);
  if (raw === null) return DEFAULT_UNDO_SECONDS;
  const v = Number(raw);
  return Number.isFinite(v) && v >= 0 && v <= 60 ? v : DEFAULT_UNDO_SECONDS;
}

export default function App() {
  const { t, lang } = useI18n();
  const toast = useToast();
  const [sidebarPanel, setSidebarPanel] = useState<SidebarPanel>("library");
  const [managerOpen, setManagerOpen] = useState(false);
  const [managerPanel, setManagerPanel] = useState<ManagerPanel>("library");
  const openManager = (panel: ManagerPanel) => {
    setManagerPanel(panel);
    setManagerOpen(true);
  };
  const [libraryKey, setLibraryKey] = useState<string | null>(null);
  const composer = useComposerWorkspaces(libraryKey);
  const {
    workspaces,
    activeId,
    draft,
    tray,
    updateDraft,
    fitDraft,
    clearComposer,
    addToTray,
    addManyToTray,
    bindTray,
    removeFromTray,
    moveInTray,
    replaceReferences,
    selectWorkspace,
    createWorkspace,
    duplicateWorkspace,
    renameWorkspace,
    closeWorkspace,
    workspaceLimit,
  } = composer;
  const [prefill, setPrefill] = useState<Prefill | null>(null);
  const {
    anyReady,
    fit: fitProvider,
    info: providerInfo,
    isReady,
    loaded: catalogLoaded,
    reload: reloadProviders,
    spec: specOf,
  } = useProviders();
  // The composer can generate when *its* provider is usable.
  const composerReady = isReady(draft.provider);
  const [showSettings, setShowSettings] = useState(false);
  const [settingsSection, setSettingsSection] =
    useState<SettingsSection>("library");
  const { remote, conn, reportNetworkError, session, cloudIssue } = useRemote();
  const isCloud = session?.kind === "cloud";
  const canSwitchLibrary = session?.capabilities?.includes("switch_library") ?? false;
  const isCloudWeb = isCloud && !canSwitchLibrary;
  const [showAddHistory, setShowAddHistory] = useState(false);
  // Bumped by panels whose item totals change without a data refresh (drafts).
  const [countsVersion, setCountsVersion] = useState(0);
  const bumpCounts = useCallback(() => setCountsVersion((v) => v + 1), []);
  const [dashboardOpen, setDashboardOpen] = useState(false);
  const [queue, setQueue] = useState<QueueTask[]>([]);
  const [localConcurrency, setLocalConcurrency] = useState(initialConcurrency);
  const [cloudConcurrency, setCloudConcurrency] = useState(initialCloudConcurrency);
  const concurrency = isCloud ? cloudConcurrency : localConcurrency;
  const setConcurrency = isCloud ? setCloudConcurrency : setLocalConcurrency;
  const maxConcurrency = isCloud ? CLOUD_MAX_CONCURRENCY : MAX_CONCURRENCY;
  const [undoSeconds, setUndoSeconds] = useState(initialUndoSeconds);
  // Bumped once when the earliest undo-send countdown elapses, so the
  // processor re-evaluates exactly then. The visible per-card countdown ticks
  // locally inside QueueItem — App must not re-render 4×/sec for it.
  const [dispatchTick, setDispatchTick] = useState(0);
  const [sidebarWidth, setSidebarWidth] = useState(initialSidebarWidth);
  const [resizingSidebar, setResizingSidebar] = useState(false);
  const workspaceRef = useRef<HTMLDivElement>(null);
  const mainColRef = useRef<HTMLDivElement>(null);
  const [mainScrolled, setMainScrolled] = useState(false);
  const isPhone = useIsPhone();
  const [phoneTab, setPhoneTab] = useState<PhoneTab>(initialPhoneTab);
  const [morePage, setMorePage] = useState<MorePage | null>(null);
  // Library's select mode is internal; the phone shell hides the tab bar while
  // it is on so Library can show the floating selection capsule instead.
  // Image viewer (lightbox) + a bump counter to refresh data after tag edits.
  const [viewer, setViewer] = useState<{
    image: ImageRow;
    list: ImageRow[];
    pager?: ViewerPager;
    onIndexChange?: (globalIndex: number, image?: ImageRow) => void;
    series?: ViewerSeriesContext;
  } | null>(null);
  const [dataVersion, setDataVersion] = useState(0);
  const [draftVersion, setDraftVersion] = useState(0);
  const [seriesOpenId, setSeriesOpenId] = useState<number | null>(null);
  // Series ids restart in every library: never reopen the old one after a
  // switch. The first key (null → key at startup) is not a switch.
  const seriesLibraryKey = useRef<string | null>(null);
  useEffect(() => {
    if (libraryKey === null) return;
    if (seriesLibraryKey.current !== null && seriesLibraryKey.current !== libraryKey) setSeriesOpenId(null);
    seriesLibraryKey.current = libraryKey;
  }, [libraryKey]);
  const seriesStore = useSeriesState(libraryKey, dataVersion);
  // Stable handle for callbacks that must not re-create on every reload.
  const seriesStoreRef = useRef(seriesStore);
  seriesStoreRef.current = seriesStore;
  // series-v2 B1a: `context.seriesId` (from a series detail) pages through
  // every attempt of that series that has an output, in series order.
  const viewerRequest = useRef(0);
  const openViewer = useCallback(
    (
      image: ImageRow,
      list: ImageRow[] = [],
      pager?: ViewerPager,
      onIndexChange?: (globalIndex: number, image?: ImageRow) => void,
      context?: { seriesId: number },
    ) => {
      const request = ++viewerRequest.current;
      if (!context) {
        setViewer({ image, list, pager, onIndexChange });
        return;
      }
      loadSeriesViewerContext(context.seriesId)
        .then((series) => {
          if (viewerRequest.current !== request) return;
          const inSeries = series.images.some((img) => img.id === image.id);
          setViewer(
            inSeries
              ? { image, list: series.images, onIndexChange, series }
              : { image, list, pager, onIndexChange, series },
          );
        })
        .catch(() => {
          if (viewerRequest.current === request) setViewer({ image, list, pager, onIndexChange });
        });
    },
    [],
  );
  const bumpData = useCallback(() => setDataVersion((v) => v + 1), []);
  // Left panel drag-to-import: the visible page reports its selected tag.
  const [importTag, setImportTag] = useState<Tag | null>(null);
  const sideImport = useSideImportDrop({ tag: importTag, onImported: bumpData });
  const trayIds = useMemo(() => tray.map((img) => img.id), [tray]);
  const removeFromTrayRow = useCallback(
    (img: ImageRow) => removeFromTray(img.id),
    [removeFromTray],
  );

  // Back from a dropped link: results finished meanwhile are already in
  // History, so reload the panels.
  const prevConn = useRef(conn);
  useEffect(() => {
    if (prevConn.current === "lost" && conn === "ok") bumpData();
    prevConn.current = conn;
  }, [conn, bumpData]);
  useEffect(() => {
    const onRecovered = () => bumpData();
    window.addEventListener("imagen:connection-recovered", onRecovered);
    return () => window.removeEventListener("imagen:connection-recovered", onRecovered);
  }, [bumpData]);
  const consumePrefill = useCallback(() => setPrefill(null), []);

  // --- Desktop shell bridge -------------------------------------------------
  // The host window reports its in-memory queue so the menubar icon, the
  // popover and the ⌘Q guard know whether anything is still running. Remote
  // pages and older backends (404) skip this silently.
  const [isDesktopHost, setIsDesktopHost] = useState(false);

  // One getLibrary() call serves both desktop-host detection and the composer
  // key (the LAN branch returns the same key). The composer hook owns loading,
  // repair and write-through from that point on.
  useEffect(() => {
    let cancelled = false;
    const loadLibrary = async () => {
      try {
        const info = await api.getLibrary();
        if (cancelled) return;
        setIsDesktopHost(!remote && info.desktop);
        if (info.key) setLibraryKey(info.key);
      } catch {
        // Offline / unauthorized: keep the memory-only composer this session.
      }
    };
    void loadLibrary();
    return () => {
      cancelled = true;
    };
  }, [remote]);

  const { queued: queuedCount, running: runningCount } = queueCounts(queue);
  const waitingCount = queue.filter(
    (task) => task.status === "running" && task.phase?.phase === "waiting",
  ).length;
  // Latest values for the heartbeat interval, which must not re-arm on change.
  const uploading = usePendingUploads();
  const clientState = useRef({ queued: 0, running: 0, uploading: 0, lang });
  clientState.current = { queued: queuedCount, running: runningCount, uploading, lang };

  useEffect(() => {
    if (!isDesktopHost) return;
    // Debounced: enqueueing a batch changes the counts once, not N times.
    const id = window.setTimeout(() => {
      desktopApi.reportClient(clientState.current).catch(() => {});
    }, 300);
    return () => window.clearTimeout(id);
  }, [isDesktopHost, queuedCount, runningCount, uploading, lang]);

  useEffect(() => {
    if (!isDesktopHost) return;
    const report = () => desktopApi.reportClient(clientState.current).catch(() => {});
    report();
    // The backend treats a report older than 20 s as "no local queue".
    const id = window.setInterval(report, 10_000);
    return () => window.clearInterval(id);
  }, [isDesktopHost]);

  // Shell deep link: ⌘, (app menu › 设置…) opens the modal generically, while
  // the menubar popover asks for a specific Settings section.
  useEffect(() => {
    const onOpenSettings = (event: Event) => {
      const detail = (event as CustomEvent<unknown>).detail;
      if (typeof detail !== "string") return;
      if (detail === "settings") {
        // Generic ⌘,: open at the section the UI last requested (Library by
        // default) instead of forcing one.
        setShowSettings(true);
        return;
      }
      const providerMatch = /^providers:(vertex|gemini)$/.test(detail);
      if (
        detail !== "library" &&
        detail !== "storage" &&
        detail !== "remote" &&
        detail !== "cloudAccess" &&
        detail !== "providers" &&
        detail !== "vertex" &&
        !providerMatch
      ) {
        return;
      }
      setSettingsSection(detail as SettingsSection);
      setShowSettings(true);
    };
    window.addEventListener("imagen:open-settings", onOpenSettings);
    return () => window.removeEventListener("imagen:open-settings", onOpenSettings);
  }, []);

  // The Tauri shell emits this after an admin switched libraries remotely.
  useEffect(() => {
    const onLibrarySwitched = (event: Event) => {
      const detail = (event as CustomEvent<{
        by?: unknown;
        name?: unknown;
        back?: unknown;
      }>).detail;
      if (!detail || typeof detail.by !== "string" || typeof detail.name !== "string") {
        return;
      }
      const back = typeof detail.back === "number" ? detail.back : null;
      toast(
        t("library_switched_toast", { by: detail.by, name: detail.name }),
        "info",
        {
          durationMs: 12_000,
          action: back === null
            ? undefined
            : {
                label: t("library_switch_back"),
                onClick: () => shellAction(`open-recent/${back}`),
              },
        },
      );
    };
    window.addEventListener("imagen:library-switched", onLibrarySwitched);
    return () => window.removeEventListener("imagen:library-switched", onLibrarySwitched);
  }, [t, toast]);

  // Once the catalog is known, move the active workspace off a provider that
  // is turned off and onto values its model accepts. Runs again whenever the
  // workspace or the catalog changes; a no-op patch writes nothing.
  useEffect(() => {
    if (!catalogLoaded) return;
    const choice = fitProvider({ provider: draft.provider, model: draft.model });
    const patch: Partial<ComposerDraft> = {};
    if (choice.provider !== draft.provider) patch.provider = choice.provider;
    if (choice.model !== draft.model) patch.model = choice.model;
    const spec = specOf(choice.provider, choice.model);
    if (spec) {
      const fitted = fitSettings(spec, draft);
      if (fitted.aspectRatio !== draft.aspectRatio) patch.aspectRatio = fitted.aspectRatio;
      if (fitted.resolution !== draft.resolution) patch.resolution = fitted.resolution;
      if (fitted.format !== draft.format) patch.format = fitted.format;
    }
    if (Object.keys(patch).length > 0) fitDraft(patch);
  }, [catalogLoaded, fitProvider, specOf, fitDraft, draft]);

  // A workspace bound to a series that no longer exists is unbound.
  useEffect(() => {
    if (!seriesStore.loaded || !draft.seriesId) return;
    if (!seriesStore.get(draft.seriesId)) fitDraft({ seriesId: null });
  }, [seriesStore, draft.seriesId, fitDraft]);

  // Reusing a record whose provider is off lands on the first enabled one;
  // say so, since the result may differ from the original.
  const fitReused = useCallback(
    (provider: ProviderId, model: string) => {
      const fitted = fitProvider({ provider, model });
      if (fitted.fellBack) {
        toast(t("provider_fell_back", {
          from: providerInfo(provider)?.label ?? PROVIDER_LABELS[provider],
          to: providerInfo(fitted.provider)?.label ?? PROVIDER_LABELS[fitted.provider],
        }));
      }
      return { provider: fitted.provider, model: fitted.model };
    },
    [fitProvider, providerInfo, t, toast],
  );

  // Drag guard. A file dropped where nothing takes it would make the webview
  // navigate to that file and lose the composer, so unhandled file drags are
  // refused here (targets call preventDefault first). Plain <img> drags are
  // cancelled too: library images drag as rows (imageDrag.ts), not files.
  useEffect(() => {
    const onDragStart = (e: DragEvent) => {
      if (e.target instanceof HTMLImageElement) e.preventDefault();
    };
    const onDragOver = (e: DragEvent) => {
      if (e.defaultPrevented || !isRefDrag(e.dataTransfer)) return;
      e.preventDefault();
      if (e.dataTransfer) e.dataTransfer.dropEffect = "none";
    };
    const onDrop = (e: DragEvent) => {
      if (isRefDrag(e.dataTransfer)) e.preventDefault();
    };
    window.addEventListener("dragstart", onDragStart);
    window.addEventListener("dragover", onDragOver);
    window.addEventListener("drop", onDrop);
    return () => {
      window.removeEventListener("dragstart", onDragStart);
      window.removeEventListener("dragover", onDragOver);
      window.removeEventListener("drop", onDrop);
    };
  }, []);

  // The Tauri shell dispatches this after a download finishes. Browsers never
  // send it, so the same frontend works there without any Tauri JS.
  useEffect(() => {
    const onDownload = (event: Event) => {
      const detail = (event as CustomEvent<{ ok?: boolean; name?: string }>).detail;
      if (!detail || typeof detail.name !== "string" || !detail.name) return;
      const ok = detail.ok === true;
      toast(ok ? t("download_done", { name: detail.name }) : t("download_failed", { name: detail.name }), ok ? "success" : "error");
    };
    window.addEventListener("imagen:download", onDownload);
    return () => window.removeEventListener("imagen:download", onDownload);
  }, [t, toast]);

  useEffect(() => {
    if (!resizingSidebar) return;

    const onPointerMove = (e: PointerEvent) => {
      const rect = workspaceRef.current?.getBoundingClientRect();
      if (!rect) return;
      const next = Math.min(
        rect.width * SIDEBAR_MAX_RATIO,
        Math.max(MIN_SIDEBAR_WIDTH, e.clientX - rect.left),
      );
      setSidebarWidth(next);
    };
    const onPointerUp = () => {
      setResizingSidebar(false);
    };

    document.body.classList.add("resizing-sidebar");
    window.addEventListener("pointermove", onPointerMove);
    window.addEventListener("pointerup", onPointerUp, { once: true });
    return () => {
      document.body.classList.remove("resizing-sidebar");
      window.removeEventListener("pointermove", onPointerMove);
      window.removeEventListener("pointerup", onPointerUp);
    };
  }, [resizingSidebar]);

  useEffect(() => {
    localStorage.setItem(SIDEBAR_WIDTH_KEY, String(Math.round(sidebarWidth)));
  }, [sidebarWidth]);

  useEffect(() => {
    const main = mainColRef.current;
    if (!main) return;
    const onScroll = () => setMainScrolled(main.scrollTop > 0);
    onScroll();
    main.addEventListener("scroll", onScroll, { passive: true });
    return () => main.removeEventListener("scroll", onScroll);
  }, []);

  useEffect(() => {
    localStorage.setItem(PHONE_TAB_KEY, phoneTab);
  }, [phoneTab]);

  const changePhoneTab = useCallback((tab: PhoneTab) => {
    setPhoneTab(tab);
    // Leaving "more" returns its next visit to the list, not the last subpage.
    if (tab !== "more") setMorePage(null);
  }, []);

  // Phone "more" subpages are a layer of their own; leaving the tab closes it
  // (above) and the hook then drops the matching history entry.
  useBackLayer(morePage !== null, () => setMorePage(null));

  // Clamp sidebar width on mount and window resize so it never exceeds 70%.
  useLayoutEffect(() => {
    const clamp = () => {
      const rect = workspaceRef.current?.getBoundingClientRect();
      if (!rect) return;
      const maxWidth = rect.width * SIDEBAR_MAX_RATIO;
      setSidebarWidth((prev) =>
        Math.min(maxWidth, Math.max(MIN_SIDEBAR_WIDTH, prev)),
      );
    };
    clamp();
    window.addEventListener("resize", clamp);
    return () => window.removeEventListener("resize", clamp);
  }, []);

  useEffect(() => {
    localStorage.setItem(CONCURRENCY_KEY, String(localConcurrency));
  }, [localConcurrency]);

  useEffect(() => {
    localStorage.setItem(CLOUD_CONCURRENCY_KEY, String(cloudConcurrency));
  }, [cloudConcurrency]);

  useEffect(() => {
    localStorage.setItem(UNDO_SECONDS_KEY, String(undoSeconds));
  }, [undoSeconds]);

  // Live backend phase (sent / retrying) for in-flight tasks — including
  // "cancelling", whose generation is still running. It arrives with the
  // shared /api/generate/wait long-poll (see api.generate), not a poll per task.
  useEffect(
    () =>
      api.onGenerateProgress((progress) => {
        setQueue((q) => {
          let changed = false;
          const next = q.map((t) => {
            const phase = progress[t.id];
            if (!phase || (t.status !== "running" && t.status !== "cancelling")) return t;
            if (JSON.stringify(phase) === JSON.stringify(t.phase)) return t;
            changed = true;
            return { ...t, phase };
          });
          return changed ? next : q;
        });
      }),
    [],
  );

  // Wake the processor exactly when the earliest undo-send countdown elapses
  // (a one-shot timeout — not a 250ms tick, which would re-render the whole
  // app tree). dispatchTick is a dep so a too-early wake reschedules itself.
  useEffect(() => {
    const waits = queue
      .filter((t) => t.status === "pending" && t.dispatchAt > Date.now())
      .map((t) => t.dispatchAt);
    if (waits.length === 0) return;
    const delay = Math.max(0, Math.min(...waits) - Date.now()) + 20;
    const id = setTimeout(() => setDispatchTick((v) => v + 1), delay);
    return () => clearTimeout(id);
  }, [queue, dispatchTick]);

  // --- Generation queue (lives in App so it survives tab switches) ---
  // Enqueue a task `count` times as one retry group: the first copy keeps the
  // composer's own auto-skip setting, every later copy is opted in, so the first
  // success cancels the remaining retries of *this* task only.
  const enqueue = useCallback(
    (task: TaskSpec, count = 1): string => {
      const n = Math.max(1, Math.min(MAX_TASK_ATTEMPTS, Math.floor(count) || 1));
      const id = uuid();
      setQueue((q) => {
        const dispatchAt = Date.now() + undoSeconds * 1000;
        const added: QueueTask[] = Array.from({ length: n }, (_, i) => ({
          ...task,
          skipIfPrecedingSucceeds:
            i === 0 ? task.skipIfPrecedingSucceeds : true,
          id: i === 0 ? id : uuid(),
          status: "pending",
          dispatchAt,
        }));
        return [...q, ...added];
      });
      return id;
    },
    [undoSeconds],
  );

  // In-flight or cancelling tasks must not be removed by the × / clear-done.
  const isActive = (s: QueueTask["status"]) =>
    s === "running" || s === "cancelling";

  // Latest queue snapshot for stable event handlers (abortTask), so QueueItem
  // can be memoized without its callbacks changing on every queue update.
  const queueRef = useRef<QueueTask[]>(queue);
  useEffect(() => {
    queueRef.current = queue;
  }, [queue]);

  // Guards double-dispatch; entries are pruned when a task settles or leaves
  // the queue so the set doesn't grow for the life of the session.
  const startedRef = useRef<Set<string>>(new Set());

  const removeTask = useCallback((id: string) => {
    setQueue((q) => q.filter((t) => !(t.id === id && !isActive(t.status))));
    startedRef.current.delete(id);
  }, []);

  // Cancel a task. Pending → just drop it (never sent, never billed). Running →
  // send a cancel signal and show "cancelling": the request stays open, the
  // backend finishes the current in-flight attempt (keeping a completed result)
  // then stops retrying, and its real final result (aborted, or success saved to
  // the library) updates the card via the original request's .then.
  const abortTask = useCallback(
    (id: string) => {
      const task = queueRef.current.find((t) => t.id === id);
      if (task && isActive(task.status)) {
        api.cancelGenerate(id).catch(() => {});
        setQueue((q) =>
          q.map((t) => (t.id === id ? { ...t, status: "cancelling" } : t)),
        );
      } else {
        removeTask(id);
      }
    },
    [removeTask],
  );

  const resumeTask = useCallback((id: string) => {
    setQueue((q) =>
      q.map((t) =>
        t.id === id
          ? {
              ...t,
              status: "pending" as const,
              pausedReason: null,
              limitInfo: null,
              dispatchAt: Date.now(),
            }
          : t,
      ),
    );
  }, []);

  const clearDone = useCallback(() => {
    setQueue((q) => {
      const kept = q.filter((t) => t.status === "pending" || isActive(t.status));
      const keptIds = new Set(kept.map((t) => t.id));
      for (const id of startedRef.current) {
        if (!keptIds.has(id)) startedRef.current.delete(id);
      }
      return kept;
    });
  }, []);

  // Bounded FIFO processor: dispatch tasks whose undo-send window has elapsed,
  // up to the user-chosen concurrency, without flooding Vertex.
  useEffect(() => {
    // Alias so the i18n `t` is reachable inside queue .map callbacks that
    // shadow it with a `t` task parameter.
    const translate = t;
    // A cancelling task still holds an open request → keep counting its slot.
    const running = queue.filter((t) => isActive(t.status)).length;
    const slots = concurrency - running;
    if (slots <= 0) return;
    // Remote / cloud client with link offline: hold the queue until it's back.
    if ((remote || isCloud) && (conn === "lost" || cloudIssue)) return;

    const nextTasks = queue
      .filter(
        (t) =>
          t.status === "pending" &&
          !t.pausedReason &&
          !startedRef.current.has(t.id) &&
          t.dispatchAt <= Date.now(),
      )
      .slice(0, slots);
    if (nextTasks.length === 0) return;

    nextTasks.forEach((task) => startedRef.current.add(task.id));
    const nextIds = new Set(nextTasks.map((task) => task.id));
    setQueue((q) =>
      q.map((t) => (nextIds.has(t.id) ? { ...t, status: "running" } : t)),
    );

    nextTasks.forEach((task) => {
      api
        .generate({
          prompt: task.prompt,
          provider: task.provider,
          model: task.model,
          aspectRatio: task.aspectRatio,
          resolution: task.resolution,
          outputFormat: task.format,
          inputImageIds: task.inputs.map((i) => i.id),
          uploadImageIds: [],
          tagIds: task.tagIds,
          clientTaskId: task.id,
          markerColor: task.markerColor,
          // A series deleted after the task was queued is dropped, not a 404.
          seriesId: seriesStoreRef.current.get(task.seriesId) ? task.seriesId : null,
        })
        // The original request stays open through cancellation, so its result
        // (success / aborted / blocked / error) is the true final state and
        // overwrites a "cancelling" placeholder.
        .then((res) => {
          startedRef.current.delete(task.id);
          setQueue((q) => {
            const afterSelf: QueueTask[] = q.map((t) =>
              t.id === task.id
                ? {
                    ...t,
                    status: res.status,
                    message: res.message,
                    text: res.text,
                    rawFinish: res.generation?.raw_finish,
                    durationMs: res.generation?.duration_ms,
                    attempts: res.generation?.attempts,
                    outputImage: res.outputImage,
                  } as QueueTask
                : t,
            );
            // "Retry until one succeeds" is scoped to a group: a non-opted-in
            // task plus the consecutive opted-in tasks right after it. On a
            // successful outcome, skip only the still-pending opted-in tasks
            // in the succeeded task's own group — later groups are independent
            // retries of a different job. On any non-success outcome
            // (blocked/error) we leave those tasks untouched so a later success
            // can still skip them.
            if (res.status === "success") {
              const idx = afterSelf.findIndex((t) => t.id === task.id);
              if (idx === -1) return afterSelf;
              let start = idx;
              while (start > 0 && afterSelf[start].skipIfPrecedingSucceeds)
                start -= 1;
              let end = idx;
              while (
                end + 1 < afterSelf.length &&
                afterSelf[end + 1].skipIfPrecedingSucceeds
              )
                end += 1;
              return afterSelf.map((t, i) =>
                i >= start &&
                i <= end &&
                t.status === "pending" &&
                t.skipIfPrecedingSucceeds
                  ? {
                      ...t,
                      status: "skipped" as const,
                      message: translate("skipped_by_preceding_success"),
                    } as QueueTask
                  : t,
              );
            }
            return afterSelf;
          });
        })
        .catch((err) => {
          startedRef.current.delete(task.id);
          if (
            err instanceof ApiError &&
            err.status === 429 &&
            err.detail === "daily_limit"
          ) {
            const data = (err.data ?? {}) as {
              used?: number;
              limit?: number;
              resets_at?: string;
            };
            setQueue((q) =>
              q.map((t) =>
                t.id === task.id
                  ? {
                      ...t,
                      status: "pending" as const,
                      pausedReason: "daily_limit" as const,
                      limitInfo: {
                        used: data.used,
                        limit: data.limit,
                        resetsAt: data.resets_at,
                      },
                    }
                  : t,
              ),
            );
            return;
          }
          // fetch() rejects with a TypeError when the link drops. On a remote
          // or cloud client the server keeps going, so say so instead of failing.
          const interrupted =
            (remote || isCloud) &&
            (err instanceof TypeError ||
              err instanceof SyntaxError ||
              (err instanceof ApiError && err.detail === "cloud_unreachable"));
          if (interrupted) reportNetworkError();
          setQueue((q) =>
            q.map((t) =>
              t.id === task.id
                ? {
                    ...t,
                    status: "error" as const,
                    interrupted,
                    message: interrupted
                      ? translate(isCloud ? "cloud_interrupted_msg" : "remote_interrupted_msg")
                      : err instanceof ApiError && err.detail === "cloud_token_invalid"
                        ? translate("cloud_err_token")
                        : err instanceof ApiError && err.detail === "cloud_version_mismatch"
                          ? translate("cloud_err_version")
                          : (err as Error).message,
                  } as QueueTask
                : t,
            ),
          );
        });
    });
  }, [queue, dispatchTick, concurrency, remote, isCloud, conn, cloudIssue, reportNetworkError]);

  // Reuse replaces the current workspace's prompt and references, and files
  // the workspace under the record's series (a record without one keeps the
  // workspace's current binding).
  const reuse = useCallback((g: Generation) => {
    replaceReferences(g.inputs ?? []);
    if (g.series_id) {
      updateDraft({ seriesId: g.series_id });
      seriesStoreRef.current.markRecent(g.series_id);
    }
    if (isPhone) setPhoneTab("create");
    setPrefill({
      prompt: g.prompt,
      ...fitReused(providerOf(g), g.model),
      aspectRatio: g.aspect_ratio,
      resolution: g.resolution,
    });
  }, [replaceReferences, fitReused, updateDraft, isPhone]);

  // Reuse a queued task's settings (prompt/model/ratio/resolution + inputs).
  const reuseTask = useCallback((task: QueueTask) => {
    replaceReferences(task.inputs ?? []);
    if (task.seriesId) updateDraft({ seriesId: task.seriesId });
    setPrefill({
      prompt: task.prompt,
      ...fitReused(task.provider, task.model),
      aspectRatio: task.aspectRatio,
      resolution: task.resolution,
    });
  }, [replaceReferences, fitReused, updateDraft]);

  // Reuse a queued task's settings AND enqueue it immediately (skip the form).
  const reuseGenerateTask = useCallback(
    (task: QueueTask) => {
      const fitted = fitReused(task.provider, task.model);
      // Same rule as queueing a draft: never queue for a provider that can't run.
      if (!isReady(fitted.provider)) {
        toast(
          isCloud
            ? t("cloud_no_credentials_banner")
            : t("queue_need_config", {
                provider: providerInfo(fitted.provider)?.label ?? PROVIDER_LABELS[fitted.provider],
              }),
        );
        return;
      }
      enqueue({
        prompt: task.prompt,
        ...fitted,
        aspectRatio: task.aspectRatio,
        resolution: task.resolution,
        format: task.format,
        inputs: task.inputs,
        outputImages: task.outputImages ?? [],
        tagIds: task.tagIds,
        skipIfPrecedingSucceeds: task.skipIfPrecedingSucceeds,
        seriesId: task.seriesId ?? null,
      });
      if (task.seriesId) updateDraft({ seriesId: task.seriesId });
    },
    [enqueue, fitReused, isCloud, isReady, providerInfo, t, toast, updateDraft],
  );

  // Re-run a history record as-is (its live inputs, default format/no tags).
  // Lists only offer it while the record's own provider is ready.
  // Inherits the record's series and binds the current workspace to it.
  const rerunGeneration = useCallback(
    (g: Generation) => {
      enqueue({
        prompt: g.prompt,
        provider: providerOf(g),
        model: g.model,
        aspectRatio: g.aspect_ratio ?? "1:1",
        resolution: g.resolution,
        format: "image/jpeg",
        inputs: (g.inputs ?? []).filter((im) => !im.deleted_at),
        tagIds: [],
        seriesId: g.series_id ?? null,
      });
      if (g.series_id) {
        updateDraft({ seriesId: g.series_id });
        seriesStoreRef.current.markRecent(g.series_id);
      }
    },
    [enqueue, updateDraft],
  );

  const taskToDraftBody = useCallback((task: TaskSpec): DraftBody => ({
    prompt: task.prompt,
    provider: task.provider,
    model: task.model,
    aspectRatio: task.aspectRatio,
    resolution: task.resolution,
    outputFormat: task.format,
    skipIfPrecedingSucceeds: !!task.skipIfPrecedingSucceeds,
    inputImageIds: task.inputs.map((img) => img.id),
    outputImageIds: (task.outputImages ?? []).map((img) => img.id),
    tagIds: task.tagIds,
    seriesId: seriesStoreRef.current.get(task.seriesId) ? task.seriesId ?? null : null,
  }), []);

  const saveTaskAsDraft = useCallback(async (task: TaskSpec) => {
    try {
      await api.createDraft(taskToDraftBody(task));
      setDraftVersion((v) => v + 1);
      toast(t("draft_saved"));
      return true;
    } catch (e) {
      toast(t("op_failed", { msg: (e as Error).message }));
      return false;
    }
  }, [t, taskToDraftBody, toast]);

  const saveQueueTaskAsDraft = useCallback(async (task: QueueTask, move: boolean) => {
    const saved = await saveTaskAsDraft(task);
    if (saved && move && task.status === "pending") removeTask(task.id);
  }, [removeTask, saveTaskAsDraft]);

  const setTaskMarker = useCallback((id: string, markerColor: MarkerColor | null) => {
    const task = queueRef.current.find((item) => item.id === id);
    setQueue((q) => q.map((item) => item.id === id ? { ...item, markerColor } : item));
    if (!task || task.status === "pending") return;
    // The running History placeholder is created just after dispatch. A very
    // fast marker click can beat that INSERT, so retry once after it settles.
    api.updateGenerationMarker(id, markerColor).catch(() => {
      window.setTimeout(() => api.updateGenerationMarker(id, markerColor).catch(() => {}), 1000);
    });
  }, []);

  const completedRefreshKey =
    queue.filter((task) => task.status !== "pending" && task.status !== "running")
      .length + dataVersion;

  const counts = usePanelCounts(
    `${completedRefreshKey}:${draftVersion}:${countsVersion}:${sidebarPanel}`,
  );

  // Finished generations change series counts (and "#N" in the composer).
  // series-v2 B3: only the finished tasks' own series count as changed, so
  // an open series detail refreshes only for its own generations. Other data
  // changes (dataVersion) already reload everything inside useSeriesState.
  const finishedTasks = useRef<Set<string>>(new Set());
  useEffect(() => {
    const seen = finishedTasks.current;
    const touched = new Set<number>();
    let fresh = false;
    for (const task of queue) {
      if (task.status === "pending" || task.status === "running") continue;
      if (seen.has(task.id)) continue;
      seen.add(task.id);
      fresh = true;
      if (task.seriesId) touched.add(task.seriesId);
    }
    if (fresh) void seriesStoreRef.current.reload([...touched]);
  }, [queue]);

  // Series binding: which workspace numbers point at each series.
  const boundSeries = useMemo(() => {
    const map = new Map<number, number[]>();
    for (const ws of workspaces) {
      if (!ws.seriesId) continue;
      map.set(ws.seriesId, [...(map.get(ws.seriesId) ?? []), ws.number].sort((a, b) => a - b));
    }
    return map;
  }, [workspaces]);

  // Open a series in the composer: switch to a workspace already bound to it,
  // otherwise bind the current one.
  const openSeriesInWorkspace = useCallback(
    (id: number) => {
      const existing = workspaces.find((ws) => ws.seriesId === id);
      if (existing) selectWorkspace(existing.id);
      else updateDraft({ seriesId: id });
      seriesStoreRef.current.markRecent(id);
      if (isPhone) setPhoneTab("create");
    },
    [workspaces, selectWorkspace, updateDraft, isPhone],
  );

  // series-v2 B1a: badges, info cards and menus open a series from anywhere.
  const openSeries = useCallback(
    (id: number) => {
      viewerRequest.current++;
      setViewer(null);
      setManagerOpen(false);
      if (isPhone) changePhoneTab("series");
      else setSidebarPanel("series");
      setSeriesOpenId(id);
    },
    [isPhone, changePhoneTab],
  );
  const seriesNav = useMemo(
    () => ({
      openSeries,
      openInWorkspace: (id: number) => {
        viewerRequest.current++;
        setViewer(null);
        setManagerOpen(false);
        openSeriesInWorkspace(id);
      },
      onChanged: bumpData,
      epoch: `${libraryKey ?? ""}:${seriesStore.version}`,
    }),
    [openSeries, openSeriesInWorkspace, bumpData, libraryKey, seriesStore.version],
  );

  const seriesPage = (phone: boolean) => (
    <Series
      phone={phone}
      refreshKey={completedRefreshKey}
      bound={boundSeries}
      openId={seriesOpenId}
      onOpenIdChange={setSeriesOpenId}
      onOpenViewer={(img, list) =>
        openViewer(img, list, undefined, undefined, seriesOpenId ? { seriesId: seriesOpenId } : undefined)
      }
      onReuse={reuse}
      onRerun={rerunGeneration}
      onOpenInWorkspace={openSeriesInWorkspace}
    />
  );

  const phoneActiveCount = queue.filter(
    (task) =>
      task.status === "pending" ||
      task.status === "running" ||
      task.status === "cancelling",
  ).length;

  return (
    <SeriesContextProvider value={seriesStore}>
    <SeriesNavProvider value={seriesNav}>
      {!isPhone && (
      <div
        className={`app-shell${remote ? " remote" : ""}`}
        ref={workspaceRef}
        style={{ "--sidebar-width": `${sidebarWidth}px` } as CSSProperties}
      >
        <aside className="side-panel" {...sideImport.handlers}>
          {sideImport.overlay}
          <div className="side-tabs-row">
            <div className="side-brand">
              <img className="brand-icon" src={appIcon} alt="" />
              <span className="side-brand-name">Imagen</span>
            </div>
            <PanelTabs
              value={sidebarPanel}
              onChange={setSidebarPanel}
              tabs={[
                { id: "library", label: t("tab_library"), icon: "library", count: counts.library },
                { id: "history", label: t("tab_history"), icon: "history", count: counts.history },
                { id: "favorites", label: t("tab_favorites"), icon: "favorite", count: counts.favorites },
                { id: "drafts", label: t("tab_drafts"), icon: "drafts", count: counts.drafts },
                { id: "series", label: t("tab_series"), icon: "series", count: seriesStore.loaded ? seriesStore.leaves.filter((s) => !seriesStore.get(s.id)?.archived).length : undefined },
              ]}
            />
            <IconButton
              className="side-expand"
              variant="outline"
              size="md"
              icon="bin"
              label={counts.bin ? `${t("bin_title")} (${counts.bin})` : t("bin_title")}
              onClick={() => openManager("bin")}
            />
            <IconButton
              className="side-expand"
              variant="outline"
              size="md"
              icon="fullscreen"
              label={t("fullscreen_manage")}
              onClick={() => openManager(sidebarPanel === "series" ? "library" : sidebarPanel)}
            />
          </div>
          <div className="side-scroll">
            {sidebarPanel === "library" ? (
              <Library
                addToTray={addToTray}
                addManyToTray={addManyToTray}
                trayIds={trayIds}
                onRemoveFromTray={removeFromTrayRow}
                compact
                refreshKey={completedRefreshKey}
                onOpenViewer={openViewer}
                onChanged={bumpData}
                onImportTagChange={setImportTag}
              />
            ) : sidebarPanel === "history" ? (
              <History
                onReuse={reuse}
                onRerun={rerunGeneration}
                onUseAsRef={addToTray}
                trayIds={trayIds}
                onRemoveFromTray={removeFromTrayRow}
                compact
                refreshKey={completedRefreshKey}
                onOpenViewer={openViewer}
                live={runningCount > 0}
                onChanged={bumpData}
                onImportTagChange={setImportTag}
              />
            ) : sidebarPanel === "favorites" ? (
              <Favorites
                onReuse={reuse}
                onRerun={rerunGeneration}
                onUseAsRef={addToTray}
                trayIds={trayIds}
                onRemoveFromTray={removeFromTrayRow}
                compact
                refreshKey={completedRefreshKey}
                onOpenViewer={openViewer}
                onChanged={bumpData}
              />
            ) : sidebarPanel === "series" ? (
              seriesPage(false)
            ) : (
              <Drafts
                compact
                onChanged={bumpCounts}
                refreshKey={draftVersion}
                onQueue={enqueue}
                onUnqueue={removeTask}
                onAddToTray={addToTray}
                trayIds={trayIds}
                onRemoveFromTray={removeFromTrayRow}
                onOpenViewer={openViewer}
              />
            )}
          </div>
          <div
            className="resize-handle"
            role="separator"
            tabIndex={0}
            aria-orientation="vertical"
            aria-label={t("resize_sidebar")}
            aria-valuenow={Math.round(sidebarWidth)}
            aria-valuemin={MIN_SIDEBAR_WIDTH}
            aria-valuemax={Math.round(window.innerWidth * SIDEBAR_MAX_RATIO)}
            title={t("resize_sidebar")}
            onPointerDown={(e) => {
              e.preventDefault();
              e.currentTarget.setPointerCapture(e.pointerId);
              setResizingSidebar(true);
            }}
            onKeyDown={(e) => {
              if (e.key === "Home") {
                e.preventDefault();
                setSidebarWidth(DEFAULT_SIDEBAR_WIDTH);
                return;
              }
              if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
              const rect = workspaceRef.current?.getBoundingClientRect();
              if (!rect) return;
              e.preventDefault();
              const step = e.shiftKey ? 64 : 16;
              const delta = e.key === "ArrowLeft" ? -step : step;
              setSidebarWidth((prev) =>
                Math.min(
                  rect.width * SIDEBAR_MAX_RATIO,
                  Math.max(MIN_SIDEBAR_WIDTH, prev + delta),
                ),
              );
            }}
            onDoubleClick={() => setSidebarWidth(DEFAULT_SIDEBAR_WIDTH)}
          />
        </aside>

        {remote && <div className={`rm-topline${conn === "lost" ? " lost" : ""}`} aria-hidden="true" />}
        <div className="main-col" ref={mainColRef}>
          <header className="topbar">
            <ComposerTabs
              workspaces={workspaces}
              activeId={activeId}
              limit={workspaceLimit}
              undocked={anyReady === false || mainScrolled}
              onSelect={selectWorkspace}
              onCreate={() => {
                const created = createWorkspace();
                if (created) {
                  window.setTimeout(
                    () =>
                      document
                        .querySelector<HTMLTextAreaElement>(".composer-prompt")
                        ?.focus(),
                    0,
                  );
                }
                return created;
              }}
              onDuplicate={duplicateWorkspace}
              onRename={renameWorkspace}
              onClose={closeWorkspace}
            />
            <div className="spacer" />
            {isCloud ? (
              <CloudIndicator
                runningCount={runningCount}
                waitingCount={waitingCount}
                onOpenSettings={(section) => {
                  setSettingsSection(section);
                  setShowSettings(true);
                }}
              />
            ) : remote ? (
              <RemoteChip />
            ) : (
              <RemoteIndicator
                onOpenSettings={() => {
                  setSettingsSection("remote");
                  setShowSettings(true);
                }}
              />
            )}
            <Button
              className="topbar-btn"
              icon="add"
              title={t("new_menu")}
              aria-label={t("new_menu")}
              onClick={() => setShowAddHistory(true)}
            >
              <span className="topbar-label">{t("new_menu")}</span>
            </Button>
            <button
              className="topbar-btn"
              onClick={() => setDashboardOpen(true)}
              title={t("usage_title")}
              aria-label={t("usage")}
            >
              <Icon name="usage" />
              <span className="topbar-label">{t("usage")}</span>
            </button>
            <button
              className="topbar-btn"
              onClick={() => {
                setSettingsSection(
                  !isCloud && anyReady === false
                    ? "providers"
                    : isCloudWeb
                      ? "storage"
                      : "library",
                );
                setShowSettings(true);
              }}
              title={isCloud || anyReady !== false ? t("settings") : t("set_api_key")}
              aria-label={isCloud || anyReady !== false ? t("settings") : t("set_api_key")}
            >
              {isCloud || anyReady !== false ? (
                <><Icon name="settings" /> <span className="topbar-label">{t("settings")}</span></>
              ) : (
                <><Icon name="warning" /> <span className="topbar-label">{t("set_api_key")}</span></>
              )}
            </button>
          </header>
          <main className="main-panel">
            {anyReady === false && (
              <div className={`panel notice ${isCloud ? "info" : "error"}`}>
                {isCloud ? t("cloud_no_credentials_banner") : t("no_key_warning")}
              </div>
            )}
            <Generate
              tray={tray}
              draft={draft}
              workspaces={workspaces}
              activeId={activeId}
              workspaceLimit={workspaceLimit}
              composerUndocked={anyReady === false || mainScrolled}
              onSelectWorkspace={selectWorkspace}
              onCreateWorkspace={createWorkspace}
              onDuplicateWorkspace={duplicateWorkspace}
              onRenameWorkspace={renameWorkspace}
              onCloseWorkspace={closeWorkspace}
              updateDraft={updateDraft}
              clearComposer={clearComposer}
              prefill={prefill}
              consumePrefill={consumePrefill}
              addManyToTray={addManyToTray}
              bindTray={bindTray}
              trayIds={trayIds}
              onRemoveFromTray={removeFromTrayRow}
              removeFromTray={removeFromTray}
              moveInTray={moveInTray}
              keyConfigured={composerReady}
              queue={queue}
              enqueue={enqueue}
              onSaveDraft={saveTaskAsDraft}
              removeTask={removeTask}
              abortTask={abortTask}
              resumeTask={resumeTask}
              clearDone={clearDone}
              onReuseTask={reuseTask}
              onReuseGenerateTask={reuseGenerateTask}
              onSaveQueueTaskAsDraft={saveQueueTaskAsDraft}
              onSetTaskMarker={setTaskMarker}
              onOpenViewer={openViewer}
              concurrency={concurrency}
              setConcurrency={setConcurrency}
              maxConcurrency={maxConcurrency}
            />
          </main>
        </div>
      </div>
      )}

      {isPhone && (
        <div className={`app-shell phone-shell${remote ? " remote" : ""}`}>
          {remote && (
            <div className={`rm-topline${conn === "lost" ? " lost" : ""}`} aria-hidden="true" />
          )}
          <div className="phone-stage">
            <div className="phone-panel" hidden={phoneTab !== "library"}>
              <section className="side-panel phone-island">
                <div className="side-scroll phone-island-scroll">
                  <Library
                    addToTray={addToTray}
                    addManyToTray={addManyToTray}
                    trayIds={trayIds}
                    onRemoveFromTray={removeFromTrayRow}
                    compact
                    phone
                    refreshKey={completedRefreshKey}
                    onOpenViewer={openViewer}
                    onChanged={bumpData}
                  />
                </div>
              </section>
            </div>

            <div className="phone-panel" hidden={phoneTab !== "history"}>
              <section className="side-panel phone-island">
                <div className="side-scroll phone-island-scroll">
                  <History
                    onReuse={reuse}
                    onRerun={rerunGeneration}
                    onUseAsRef={addToTray}
                    trayIds={trayIds}
                    onRemoveFromTray={removeFromTrayRow}
                    compact
                    phone
                    refreshKey={completedRefreshKey}
                    onOpenViewer={openViewer}
                    live={runningCount > 0}
                    onChanged={bumpData}
                  />
                </div>
              </section>
            </div>

            <div className="phone-panel" hidden={phoneTab !== "series"}>
              <section className="side-panel phone-island">
                <div className="side-scroll phone-island-scroll">{seriesPage(true)}</div>
              </section>
            </div>

            <div className="phone-panel" hidden={phoneTab !== "create"}>
              <Generate
                tray={tray}
                draft={draft}
                workspaces={workspaces}
                activeId={activeId}
                workspaceLimit={workspaceLimit}
                composerUndocked={false}
                onSelectWorkspace={selectWorkspace}
                onCreateWorkspace={createWorkspace}
                onDuplicateWorkspace={duplicateWorkspace}
                onRenameWorkspace={renameWorkspace}
                onCloseWorkspace={closeWorkspace}
                updateDraft={updateDraft}
                clearComposer={clearComposer}
                prefill={prefill}
                consumePrefill={consumePrefill}
                addManyToTray={addManyToTray}
                bindTray={bindTray}
                trayIds={trayIds}
                onRemoveFromTray={removeFromTrayRow}
                removeFromTray={removeFromTray}
                moveInTray={moveInTray}
                keyConfigured={composerReady}
                queue={queue}
                enqueue={enqueue}
                onSaveDraft={saveTaskAsDraft}
                removeTask={removeTask}
                abortTask={abortTask}
                resumeTask={resumeTask}
                clearDone={clearDone}
                onReuseTask={reuseTask}
                onReuseGenerateTask={reuseGenerateTask}
                onSaveQueueTaskAsDraft={saveQueueTaskAsDraft}
                onSetTaskMarker={setTaskMarker}
                onOpenViewer={openViewer}
                concurrency={concurrency}
                setConcurrency={setConcurrency}
                maxConcurrency={maxConcurrency}
                phone
              />
            </div>

            <div className="phone-panel" hidden={phoneTab !== "more"}>
              {morePage ? (
                <section className="side-panel phone-island">
                  <header className="phone-head phone-subhead">
                    <IconButton
                      icon="prev"
                      label={t("phone_back")}
                      onClick={() => setMorePage(null)}
                    />
                    <h1>
                      {morePage === "favorites"
                        ? t("tab_favorites")
                        : morePage === "drafts"
                          ? t("tab_drafts")
                          : t("tab_bin")}
                    </h1>
                  </header>
                  <div className="side-scroll phone-island-scroll">
                    {morePage === "favorites" ? (
                      <Favorites
                        onReuse={reuse}
                        onRerun={rerunGeneration}
                        onUseAsRef={addToTray}
                        trayIds={trayIds}
                        onRemoveFromTray={removeFromTrayRow}
                        compact
                        phone
                        refreshKey={completedRefreshKey}
                        onOpenViewer={openViewer}
                        onChanged={bumpData}
                      />
                    ) : morePage === "drafts" ? (
                      <Drafts
                        compact
                        phone
                        onChanged={bumpCounts}
                        refreshKey={draftVersion}
                        onQueue={enqueue}
                        onUnqueue={removeTask}
                        onAddToTray={addToTray}
                        trayIds={trayIds}
                        onRemoveFromTray={removeFromTrayRow}
                        onOpenViewer={openViewer}
                      />
                    ) : (
                      <Bin
                        onOpenViewer={openViewer}
                        refreshKey={completedRefreshKey}
                        onChanged={bumpData}
                      />
                    )}
                  </div>
                </section>
              ) : (
                <MoreMenu
                  counts={counts}
                  onOpenPage={setMorePage}
                  onOpenUsage={() => setDashboardOpen(true)}
                  onOpenSettings={() => {
                    setSettingsSection(isCloudWeb ? "storage" : "library");
                    setShowSettings(true);
                  }}
                />
              )}
            </div>
          </div>

          {/* Stays visible in selection: the floating selection bar sits above it. */}
          <PhoneTabBar
            value={phoneTab}
            onChange={changePhoneTab}
            badge={phoneActiveCount}
          />
        </div>
      )}

      {showSettings && (
        <SettingsModal
          initialSection={settingsSection}
          onClose={() => setShowSettings(false)}
          onSaved={() => void reloadProviders()}
          undoSeconds={undoSeconds}
          setUndoSeconds={setUndoSeconds}
          queue={{ running: runningCount, queued: queuedCount }}
        />
      )}

      {showAddHistory && (
        <AddHistoryModal
          onClose={() => setShowAddHistory(false)}
          onSaved={bumpData}
        />
      )}

      {managerOpen && (
        <FullscreenManager
          counts={counts}
          onCountsChanged={bumpCounts}
          initialPanel={managerPanel}
          onClose={() => setManagerOpen(false)}
          addToTray={addToTray}
          trayIds={trayIds}
          onRemoveFromTray={removeFromTrayRow}
          onOpenViewer={openViewer}
          onReuse={reuse}
          onRerun={rerunGeneration}
          refreshKey={completedRefreshKey}
          onChanged={bumpData}
          draftRefreshKey={draftVersion}
          onQueueDraft={enqueue}
          onUnqueueTask={removeTask}
          historyLive={runningCount > 0}
        />
      )}

      {dashboardOpen && (
        <UsageDashboard onClose={() => setDashboardOpen(false)} />
      )}

      <HoverPeek />

      <UploadTray />

      {viewer && (
        <ImageViewer
          image={viewer.image}
          list={viewer.list}
          pager={viewer.pager}
          onIndexChange={viewer.onIndexChange}
          series={viewer.series}
          onClose={() => setViewer(null)}
          onAddToTray={addToTray}
          trayIds={trayIds}
          onRemoveFromTray={removeFromTrayRow}
          onTagsChanged={bumpData}
          onReuse={reuse}
          onChanged={bumpData}
        />
      )}
    </SeriesNavProvider>
    </SeriesContextProvider>
  );
}
