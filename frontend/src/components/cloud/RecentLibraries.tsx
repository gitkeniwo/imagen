import { useCallback, useEffect, useState } from "react";
import { cloudLibraryApi, type CloudLibrary, type LibraryInfo } from "../../api";
import { copyText } from "../../clipboard";
import { useI18n } from "../../i18n";
import { useRemote } from "../../remote";
import { shellAction } from "../../shell";
import { useConfirm } from "../ConfirmDialog";
import { useToast } from "../Toast";
import { Button, IconButton } from "../ui/Button";
import { type ContextMenuItem, useContextMenu } from "../ui/ContextMenu";
import Icon from "../ui/Icon";
import ConnectCloud from "./ConnectCloud";
import { formatSize, hostOf } from "./format";
import ReplaceTokenDialog from "./ReplaceTokenDialog";
import { type QueueCounts, uploadRunning, useSwitchConfirm } from "./useSwitchConfirm";

const seconds = (value: string | number): number => {
  if (typeof value === "number") return value;
  const ms = Date.parse(value);
  return Number.isFinite(ms) ? ms / 1000 : 0;
};

// Settings › Library on the Mac: folders the shell remembers and saved cloud
// libraries in one list, plus the "Connect to cloud" dialog.
export default function RecentLibraries({
  recent,
  queue,
  picking,
  connecting,
  onCloseConnect,
  when,
}: {
  recent: LibraryInfo["recent"];
  queue: QueueCounts;
  picking: boolean;
  connecting: boolean;
  onCloseConnect: () => void;
  when: (secs: number | null) => string;
}) {
  const { t } = useI18n();
  const toast = useToast();
  const { cloudApp, session } = useRemote();
  const askConfirm = useConfirm();
  const confirmSwitch = useSwitchConfirm(queue);
  const { open: openMenu } = useContextMenu();
  const [clouds, setClouds] = useState<CloudLibrary[]>([]);
  const [replacing, setReplacing] = useState<CloudLibrary | null>(null);

  const load = useCallback(() => {
    cloudLibraryApi.list().then(setClouds).catch(() => setClouds([]));
  }, []);
  useEffect(load, [load]);

  const activeId = cloudApp ? session?.library_id : null;

  const openCloud = async (library: CloudLibrary) => {
    if (await confirmSwitch("cloud", library.name)) shellAction(`open-cloud/${library.id}`);
  };
  const openLocal = async (item: LibraryInfo["recent"][number]) => {
    // Local to local is the shell's business, unless an upload would stop.
    if (cloudApp) {
      if (!(await confirmSwitch("local", item.name))) return;
    } else if (await uploadRunning()) {
      const ok = await askConfirm({
        title: t("switch_local_t", { name: item.name }),
        message: t("switch_upload"),
        confirmLabel: t("connect_open"),
      });
      if (!ok) return;
    }
    shellAction(`open-recent/${item.index}`);
  };

  const remove = async (library: CloudLibrary) => {
    const ok = await askConfirm({
      title: t("cloud_remove_t", { name: library.name }),
      message: library.cache_bytes > 0
        ? t("cloud_remove_b", { size: formatSize(library.cache_bytes) })
        : t("cloud_remove_b_nocache"),
      confirmLabel: t("cloud_passkey_remove"),
      danger: true,
    });
    if (!ok) return;
    try {
      await cloudLibraryApi.remove(library.id);
    } catch (e) {
      toast(t("cloud_remove_failed", { msg: (e as Error).message }));
    }
    load();
  };

  const copy = async (text: string) => {
    toast((await copyText(text)) ? t("copied") : t("copy_failed"), "info");
  };

  const menu = (trigger: HTMLElement, title: string, items: ContextMenuItem[]) => {
    const rect = trigger.getBoundingClientRect();
    openMenu({ x: rect.right, y: rect.bottom + 4, trigger, images: [], title, sections: [items] });
  };

  const rows = [
    ...clouds
      .filter((library) => library.id !== activeId)
      .map((library) => ({ at: seconds(library.opened_at), cloud: library, local: null })),
    ...recent.map((item) => ({ at: item.opened_at ?? 0, cloud: null, local: item })),
  ].sort((a, b) => b.at - a.at);

  return (
    <>
      {rows.length > 0 && (
        <div className="settings-group">
          <h4>{t("library_recent")}</h4>
          <div className="settings-recent cl-recent">
            {rows.map(({ at, cloud, local }) =>
              cloud ? (
                <div key={cloud.id} className="settings-recent-row">
                  <Icon name="cloud" size="sm" />
                  <span className="settings-recent-text">
                    <span className="cl-name">
                      {cloud.name}
                      <span className="rm-chip neutral">{t("cloud_chip")}</span>
                    </span>
                    <span className="settings-mono" title={cloud.url}>{hostOf(cloud.url)}</span>
                  </span>
                  <span className="muted small">{when(at || null)}</span>
                  <Button size="sm" disabled={picking} onClick={() => void openCloud(cloud)}>
                    {t("library_recent_open")}
                  </Button>
                  <IconButton
                    icon="more"
                    label={t("cloud_row_more", { name: cloud.name })}
                    onClick={(e) =>
                      menu(e.currentTarget, cloud.name, [
                        { label: t("cloud_copy_address"), icon: "copy", onSelect: () => copy(cloud.url) },
                        { label: t("token_replace_menu"), icon: "key", onSelect: () => setReplacing(cloud) },
                        { label: t("cloud_remove_menu"), icon: "delete", danger: true, onSelect: () => remove(cloud) },
                      ])
                    }
                  />
                </div>
              ) : (
                <div key={`local-${local!.index}`} className="settings-recent-row">
                  <Icon name="libraryFolder" size="sm" />
                  <span className="settings-recent-text">
                    <span className="cl-name">{local!.name}</span>
                    <span className="settings-mono" title={local!.path}>{local!.path}</span>
                  </span>
                  <span className="muted small">
                    {local!.exists ? when(local!.opened_at) : t("library_recent_missing")}
                  </span>
                  <Button size="sm" disabled={!local!.exists || picking} onClick={() => void openLocal(local!)}>
                    {t("library_recent_open")}
                  </Button>
                  <IconButton
                    icon="more"
                    label={t("cloud_row_more", { name: local!.name })}
                    onClick={(e) =>
                      menu(e.currentTarget, local!.name, [
                        { label: t("cloud_copy_path"), icon: "copy", onSelect: () => copy(local!.path ?? "") },
                      ])
                    }
                  />
                </div>
              ),
            )}
          </div>
        </div>
      )}

      {connecting && (
        <ConnectCloud
          onCancel={onCloseConnect}
          onSaved={() => {
            onCloseConnect();
            load();
          }}
          onOpen={async (library) => {
            onCloseConnect();
            load();
            // Reconnecting the open library only updates its token.
            if (library.id !== activeId) await openCloud(library);
          }}
        />
      )}
      {replacing && (
        <ReplaceTokenDialog
          libraryId={replacing.id}
          name={replacing.name}
          onClose={() => setReplacing(null)}
          onReplaced={() => {
            setReplacing(null);
            load();
            toast(t("token_replaced"), "success");
          }}
        />
      )}
    </>
  );
}
