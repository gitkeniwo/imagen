import { useCallback } from "react";
import { cloudUploadApi, desktopActivity } from "../../api";
import { useI18n } from "../../i18n";
import { useRemote } from "../../remote";
import { useConfirm } from "../ConfirmDialog";

export interface QueueCounts {
  running: number;
  queued: number;
}

// Whether leaving the open local library would stop an upload to the cloud.
export async function uploadRunning(): Promise<boolean> {
  const status = await cloudUploadApi.status().catch(() => null);
  return status?.state === "running";
}

// The confirmations before the Mac app moves between a local and a cloud
// library. Local to local stays with the shell, as before.
export function useSwitchConfirm(queue: QueueCounts) {
  const { t } = useI18n();
  const { cloudApp } = useRemote();
  const ask = useConfirm();

  return useCallback(
    async (target: "cloud" | "local", name: string): Promise<boolean> => {
      const cleared = queue.queued > 0 ? t("switch_unsent") : "";
      if (cloudApp) {
        return ask({
          title: t(target === "cloud" ? "switch_cloud_t" : "switch_local_t", { name }),
          message: [
            t("switch_cloud_keeps"),
            cleared,
            target === "local" ? t("switch_remote_back") : "",
          ]
            .filter(Boolean)
            .join(t("sentence_join")),
          confirmLabel: t("connect_open"),
        });
      }
      // Devices on the LAN generate through this backend too.
      const activity = await desktopActivity().catch(() => ({ generating: 0 }));
      const running = Math.max(queue.running, activity.generating);
      const uploading = await uploadRunning();
      return ask({
        title: t("switch_cloud_t", { name }),
        message: [
          running > 0
            ? t(running === 1 ? "switch_running_one" : "switch_running", { n: running })
            : cleared,
          uploading ? t("switch_upload") : "",
          t("switch_remote_pauses"),
        ]
          .filter(Boolean)
          .join(t("sentence_join")),
        confirmLabel: t(running > 0 ? "switch_stop_open" : "connect_open"),
      });
    },
    [ask, cloudApp, queue.queued, queue.running, t],
  );
}
