import { useState } from "react";
import { copyText } from "../../clipboard";
import { useI18n } from "../../i18n";
import { useRemote } from "../../remote";
import { shellAction } from "../../shell";
import { useToast } from "../Toast";
import { Button } from "../ui/Button";
import Icon from "../ui/Icon";
import ReplaceTokenDialog from "./ReplaceTokenDialog";

// Settings › Remote access while a cloud library is open.
export default function RemotePaused() {
  const { t, lang } = useI18n();
  const toast = useToast();
  const { session, refreshSession } = useRemote();
  const [replacing, setReplacing] = useState(false);

  const name = session?.library_name || "";
  const url = session?.public_url || "";
  const auth = session?.auth;
  const created = auth?.created_at
    ? new Date(typeof auth.created_at === "number" ? auth.created_at * 1000 : auth.created_at)
    : null;
  const createdText =
    created && !Number.isNaN(created.getTime())
      ? t("paused_token_created", {
          date: created.toLocaleDateString(lang === "zh" ? "zh-CN" : "en-US", { month: "short", day: "numeric" }),
        })
      : "";

  return (
    <div className="settings-body">
      <div className="rm-card">
        <span className="rm-card-icon off"><Icon name="radio" /></span>
        <div className="rm-card-text">
          <span className="rm-card-title">
            {t("settings_section_remote")}
            <span className="rm-chip neutral">{t("paused_chip")}</span>
          </span>
          <span className="muted small">{t("paused_b", { name })}</span>
        </div>
      </div>

      <div className="settings-group">
        <h4>{t("cloud_pop_open_other")}</h4>
        <div className="rm-rows">
          <div className="rm-row">
            <Icon name="globe" size="sm" />
            <div className="rm-row-text">
              <b className="rm-mono cl-address">{url}</b>
              <span>{t("paused_address_b")}</span>
            </div>
            <Button
              size="sm"
              icon="copy"
              onClick={async () => toast((await copyText(url)) ? t("copied") : t("copy_failed"), "info")}
            >
              {t("remote_copy")}
            </Button>
          </div>
        </div>
      </div>

      <div className="settings-group">
        <h4>{t("cloud_pop_this_mac")}</h4>
        <div className="rm-rows">
          <div className="rm-row">
            <Icon name="key" size="sm" />
            <div className="rm-row-text">
              <b>{t("cloud_token_named", { name: auth?.name || "—" })}</b>
              <span>{[createdText, t("paused_token_scope")].filter(Boolean).join(" · ")}</span>
            </div>
            <Button size="sm" disabled={!session?.library_id} onClick={() => setReplacing(true)}>
              {t("paused_replace")}
            </Button>
          </div>
        </div>
      </div>

      <div className="settings-group">
        <h4>{t("paused_manage_t")}</h4>
        <div className="rm-rows">
          <div className="rm-row">
            <Icon name="shield" size="sm" />
            <div className="rm-row-text">
              <b>{t("paused_server_t")}</b>
              <span>{t("paused_server_b")}</span>
            </div>
            <Button size="sm" icon="openSeries" onClick={() => shellAction("open-cloud-web")}>
              {t("paused_manage")}
            </Button>
          </div>
        </div>
      </div>

      <div className="rm-callout info">
        <Icon name="info" size="sm" />
        <span>{t("paused_kept")}</span>
      </div>

      {replacing && session?.library_id && (
        <ReplaceTokenDialog
          libraryId={session.library_id}
          name={name}
          onClose={() => setReplacing(false)}
          onReplaced={() => {
            setReplacing(false);
            toast(t("token_replaced"), "success");
            void refreshSession();
          }}
        />
      )}
    </div>
  );
}
