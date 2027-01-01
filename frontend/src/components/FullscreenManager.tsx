import { useEffect, useState } from "react";
import { Generation, ImageRow, TaskSpec } from "../api";
import { useI18n } from "../i18n";
import Library from "../pages/Library";
import History from "../pages/History";
import Favorites from "../pages/Favorites";
import Bin from "../pages/Bin";
import Drafts from "../pages/Drafts";
import PanelTabs from "./ui/PanelTabs";
import type { PanelCounts } from "../usePanelCounts";
import { IconButton } from "./ui/Button";
import { useBackLayer } from "../backStack";

export type ManagerPanel = "library" | "history" | "favorites" | "drafts" | "bin";

// Full-screen overlay that hosts Library / History / Bin in their non-compact
// "full" mode, so the same components (and all their features) render large.
// Sits below the image lightbox (z-index) so thumbnails still open on top.
export default function FullscreenManager({
  initialPanel,
  onClose,
  addToTray,
  trayIds,
  onRemoveFromTray,
  onOpenViewer,
  onReuse,
  onRerun,
  refreshKey,
  onChanged,
  draftRefreshKey,
  onQueueDraft,
  onUnqueueTask,
  historyLive,
  counts,
  onCountsChanged,
}: {
  initialPanel: ManagerPanel;
  onClose: () => void;
  addToTray: (img: ImageRow) => void;
  trayIds: number[];
  onRemoveFromTray: (img: ImageRow) => void;
  onOpenViewer: (img: ImageRow, list: ImageRow[]) => void;
  onReuse: (g: Generation) => void;
  onRerun?: (g: Generation) => void;
  refreshKey: number;
  onChanged?: () => void;
  draftRefreshKey: number;
  onQueueDraft: (task: TaskSpec) => string;
  onUnqueueTask?: (id: string) => void;
  historyLive: boolean;
  counts: PanelCounts;
  onCountsChanged: () => void;
}) {
  const { t } = useI18n();
  const [panel, setPanel] = useState<ManagerPanel>(initialPanel);
  useBackLayer(true, onClose);

  // Esc closes; lock background scroll while open.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      // Defer to the lightbox or a dialog on top, so one Esc closes only that.
      if (e.key === "Escape" && !document.querySelector(".viewer-overlay, .overlay")) {
        onClose();
      }
    };
    window.addEventListener("keydown", onKey);
    document.body.classList.add("manager-open");
    return () => {
      window.removeEventListener("keydown", onKey);
      document.body.classList.remove("manager-open");
    };
  }, [onClose]);

  // Reuse fills the composer behind the overlay; close so the user sees it.
  const handleReuse = (g: Generation) => {
    onReuse(g);
    onClose();
  };

  return (
    <div className="manager-overlay library-manager" role="dialog" aria-modal="true">
      <div className="manager-island">
        <div className="manager-island-head">
          <PanelTabs
            className="manager-tabs"
            value={panel}
            onChange={setPanel}
            tabs={[
              { id: "library", label: t("tab_library"), icon: "library", count: counts.library },
              { id: "history", label: t("tab_history"), icon: "history", count: counts.history },
              { id: "favorites", label: t("tab_favorites"), icon: "favorite", count: counts.favorites },
              { id: "drafts", label: t("tab_drafts"), icon: "drafts", count: counts.drafts },
              { id: "bin", label: t("tab_bin"), icon: "bin", count: counts.bin },
            ]}
          />
          <IconButton
            className="manager-close"
            variant="outline"
            size="md"
            icon="close"
            label={t("close")}
            onClick={onClose}
          />
        </div>
        <div className={`manager-body${panel === "library" ? " library-body" : ""}`}>
          {panel === "library" ? (
            <Library
              addToTray={addToTray}
              trayIds={trayIds}
              onRemoveFromTray={onRemoveFromTray}
              onOpenViewer={onOpenViewer}
              refreshKey={refreshKey}
              onChanged={onChanged}
            />
          ) : panel === "history" ? (
            <History
              onReuse={handleReuse}
              onRerun={onRerun}
              onUseAsRef={addToTray}
              trayIds={trayIds}
              onRemoveFromTray={onRemoveFromTray}
              onOpenViewer={onOpenViewer}
              refreshKey={refreshKey}
              live={historyLive}
              onChanged={onChanged}
            />
          ) : panel === "favorites" ? (
            <Favorites
              onReuse={handleReuse}
              onRerun={onRerun}
              onUseAsRef={addToTray}
              trayIds={trayIds}
              onRemoveFromTray={onRemoveFromTray}
              onOpenViewer={onOpenViewer}
              refreshKey={refreshKey}
              onChanged={onChanged}
            />
          ) : panel === "drafts" ? (
            <Drafts
              onChanged={onCountsChanged}
              refreshKey={draftRefreshKey}
              onQueue={onQueueDraft}
              onUnqueue={onUnqueueTask}
              onAddToTray={addToTray}
              trayIds={trayIds}
              onRemoveFromTray={onRemoveFromTray}
              onOpenViewer={onOpenViewer}
            />
          ) : (
            <Bin
              onOpenViewer={onOpenViewer}
              refreshKey={refreshKey}
              onChanged={onChanged}
            />
          )}
        </div>
      </div>
    </div>
  );
}
