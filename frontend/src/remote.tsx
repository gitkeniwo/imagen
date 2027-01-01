import {
  createContext,
  type ReactNode,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import {
  ApiError,
  cloudAuthApi,
  isCloudGatewayDetail,
  remoteApi,
  type SessionInfo,
} from "./api";
import CloudGate from "./components/cloud/CloudGate";
import Connect from "./pages/Connect";

// Which listener this page came from: the Mac's own window (remote = false),
// a LAN device (remote = true), or a cloud session (kind = "cloud").
// Both LAN and cloud pages track whether the server is still reachable.
const HEARTBEAT_MS = 10_000;
const RETRY_MS = 5_000;
const OFFLINE_AFTER_MS = 30_000;

export type ConnectionState = "ok" | "reconnecting" | "lost";

// Mac app on a cloud library: something the user has to fix by hand.
export type CloudIssue =
  | { kind: "token" }
  | { kind: "version"; app: number | null; server: number | null };

export function cloudIssueOf(error: ApiError): CloudIssue | null {
  if (error.detail === "cloud_token_invalid") return { kind: "token" };
  if (error.detail === "cloud_version_mismatch") {
    const data = error.data as { app_api_version?: number; server_api_version?: number } | null;
    return {
      kind: "version",
      app: data?.app_api_version ?? null,
      server: data?.server_api_version ?? null,
    };
  }
  return null;
}

// Only the Mac app's gateway grants switch_library.
export function isCloudAppSession(info: SessionInfo | null): boolean {
  return info?.kind === "cloud" && (info.capabilities?.includes("switch_library") ?? false);
}

export interface RemoteValue {
  remote: boolean;
  hostName: string;
  device: SessionInfo["device"];
  role: SessionInfo["role"];
  canManage: boolean;
  conn: "ok" | "lost";
  connState: ConnectionState;
  // Seconds until the next automatic retry while reconnecting or offline.
  retryIn: number;
  retry: () => void;
  signOut: () => Promise<void>;
  // Network-level failures from any request flag the link as degraded/down.
  reportNetworkError: () => void;
  session: SessionInfo | null;
  refreshSession: () => Promise<void>;
  /** The Mac app is showing a cloud library through its local gateway. */
  cloudApp: boolean;
  cloudIssue: CloudIssue | null;
}

const LOCAL: RemoteValue = {
  remote: false,
  hostName: "",
  device: null,
  role: "owner",
  canManage: true,
  conn: "ok",
  connState: "ok",
  retryIn: 0,
  retry: () => {},
  signOut: async () => {},
  reportNetworkError: () => {},
  session: null,
  refreshSession: async () => {},
  cloudApp: false,
  cloudIssue: null,
};

// Dev-only: `?fakeRemote=<host name>` pretends this page is a LAN device so the
// remote UI can be checked against a local dev server. Stripped from prod builds.
const FAKE_REMOTE: string | null = import.meta.env.DEV
  ? new URLSearchParams(location.search).get("fakeRemote")
  : null;
const FAKE_ROLE: SessionInfo["role"] = import.meta.env.DEV &&
  new URLSearchParams(location.search).get("fakeRole") === "admin"
  ? "admin"
  : "member";

const RemoteContext = createContext<RemoteValue>(LOCAL);

export function useRemote() {
  return useContext(RemoteContext);
}

export function RemoteProvider({ children }: { children: ReactNode }) {
  const [info, setInfo] = useState<SessionInfo | null>(null);
  const [loaded, setLoaded] = useState(false);
  const [connState, setConnState] = useState<ConnectionState>("ok");
  const [retryIn, setRetryIn] = useState(0);
  const [cloudIssue, setCloudIssue] = useState<CloudIssue | null>(null);
  const cloudIssueRef = useRef<CloudIssue | null>(null);
  cloudIssueRef.current = cloudIssue;
  // The cloud library could not be opened at all when the page loaded.
  const [gate, setGate] = useState<ApiError | null>(null);
  // Mirrors `connState` so the 1s timer can read it without being re-created.
  const connStateRef = useRef<ConnectionState>("ok");
  connStateRef.current = connState;
  const firstFailAt = useRef<number | null>(null);
  const nextAt = useRef(0);
  const probing = useRef(false);
  const libraryKey = useRef<string | null>(null);

  const acceptLibraryKey = useCallback((next: string | null | undefined) => {
    if (!next) return;
    if (libraryKey.current && next !== libraryKey.current) {
      location.reload();
      return;
    }
    libraryKey.current = next;
  }, []);

  useEffect(() => {
    if (FAKE_REMOTE !== null) {
      setInfo({
        remote: true,
        host_name: FAKE_REMOTE || "Whirling-In-Rags",
        device: null,
        role: FAKE_ROLE,
        library_key: "dev-library",
      });
      setLoaded(true);
      return;
    }
    // Not reachable (older backend, Docker, dev) means plain local mode.
    remoteApi
      .session()
      .then((next) => {
        setInfo(next);
        if (next.remote || next.kind === "cloud") {
          acceptLibraryKey(next.library_key);
        }
      })
      .catch((error) => {
        if (error instanceof ApiError && isCloudGatewayDetail(error.detail)) setGate(error);
        setInfo(null);
      })
      .finally(() => setLoaded(true));
  }, [acceptLibraryKey]);

  const remote = !!info?.remote;
  const isCloud = info?.kind === "cloud";
  const monitorLink = remote || isCloud;

  const markFailure = useCallback(() => {
    const now = Date.now();
    if (firstFailAt.current === null) {
      firstFailAt.current = now;
    }
    const offline = now - firstFailAt.current >= OFFLINE_AFTER_MS;
    setConnState(offline ? "lost" : "reconnecting");
    nextAt.current = now + RETRY_MS;
  }, []);

  const probe = useCallback(async () => {
    if (probing.current || FAKE_REMOTE !== null) return;
    probing.current = true;
    try {
      const next = await remoteApi.session();
      if (next.remote || next.kind === "cloud") {
        acceptLibraryKey(next.library_key);
      }
      const wasDegraded = connStateRef.current !== "ok" || cloudIssueRef.current !== null;
      setCloudIssue(null);
      firstFailAt.current = null;
      setInfo(next);
      setConnState("ok");
      setRetryIn(0);
      nextAt.current = Date.now() + HEARTBEAT_MS;
      if (wasDegraded) {
        window.dispatchEvent(new CustomEvent("imagen:connection-recovered"));
      }
    } catch (e) {
      // A 401 already redirected to /login; anything else is "can't reach".
      const detail = e instanceof ApiError ? e.detail : (e as Error).message;
      const issue = e instanceof ApiError ? cloudIssueOf(e) : null;
      if (issue) {
        // The gateway answers: only the server or the token needs attention.
        firstFailAt.current = null;
        setCloudIssue(issue);
        setConnState("ok");
        nextAt.current = Date.now() + HEARTBEAT_MS;
      } else if (detail !== "remote_auth_required" && detail !== "auth_required") {
        markFailure();
      } else {
        nextAt.current = Date.now() + RETRY_MS;
      }
    } finally {
      probing.current = false;
    }
  }, [acceptLibraryKey, markFailure]);

  useEffect(() => {
    if (!monitorLink) return;
    nextAt.current = Date.now() + HEARTBEAT_MS;
    const id = window.setInterval(() => {
      const now = Date.now();
      if (
        firstFailAt.current !== null &&
        connStateRef.current === "reconnecting" &&
        now - firstFailAt.current >= OFFLINE_AFTER_MS
      ) {
        setConnState("lost");
      }
      const left = Math.max(0, Math.ceil((nextAt.current - now) / 1000));
      // The countdown is only shown while degraded; don't re-render each second otherwise.
      if (connStateRef.current !== "ok") setRetryIn(left);
      if (left === 0) void probe();
    }, 1000);
    // Safari suspends timers in a backgrounded tab; check as soon as it's back.
    const onVisible = () => {
      if (document.visibilityState === "visible") void probe();
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      window.clearInterval(id);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [monitorLink, probe]);

  useEffect(() => {
    if (!monitorLink) return;
    const onCloudError = () => void probe();
    window.addEventListener("imagen:cloud-error", onCloudError);
    return () => window.removeEventListener("imagen:cloud-error", onCloudError);
  }, [monitorLink, probe]);

  const retry = useCallback(() => void probe(), [probe]);
  const reportNetworkError = useCallback(() => {
    if (!monitorLink) return;
    markFailure();
  }, [monitorLink, markFailure]);

  const signOut = useCallback(async () => {
    try {
      if (info?.kind === "cloud") {
        await cloudAuthApi.logout();
      } else {
        await remoteApi.logout();
      }
    } finally {
      location.href = "/login";
    }
  }, [info?.kind]);

  const refreshSession = useCallback(async () => {
    if (FAKE_REMOTE !== null) return;
    try {
      const next = await remoteApi.session();
      setInfo(next);
      if (next.remote || next.kind === "cloud") {
        acceptLibraryKey(next.library_key);
      }
    } catch {
      /* ignore */
    }
  }, [acceptLibraryKey]);

  const role = info?.role ?? "owner";
  const hostName = info?.host_name || "Mac";
  const device = info?.device ?? null;
  const conn: "ok" | "lost" = connState === "lost" ? "lost" : "ok";

  const value = useMemo<RemoteValue>(
    () =>
      monitorLink
        ? {
            remote,
            hostName,
            device,
            role,
            canManage: role !== "member",
            conn,
            connState,
            retryIn,
            retry,
            signOut,
            reportNetworkError,
            session: info,
            refreshSession,
            cloudApp: isCloudAppSession(info),
            cloudIssue,
          }
        : { ...LOCAL, session: info, refreshSession, signOut },
    [
      monitorLink,
      remote,
      hostName,
      device,
      role,
      conn,
      connState,
      retryIn,
      retry,
      signOut,
      reportNetworkError,
      info,
      refreshSession,
      cloudIssue,
    ],
  );
  const opened = useCallback(
    (next: SessionInfo) => {
      acceptLibraryKey(next.library_key);
      setInfo(next);
      setGate(null);
    },
    [acceptLibraryKey],
  );
  if (!loaded) return null;
  if (gate) return <CloudGate initial={gate} onOpened={opened} />;
  // A gateway started without a library, or the shell asking for the form.
  if ((isCloudAppSession(info) && !info?.library_id) || location.pathname === "/connect") {
    return <Connect session={info} />;
  }
  return <RemoteContext.Provider value={value}>{children}</RemoteContext.Provider>;
}
