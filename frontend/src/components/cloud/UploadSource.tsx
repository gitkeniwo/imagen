import { useState } from "react";
import { storageApi, type UploadSource as Source } from "../../api";
import { useI18n } from "../../i18n";
import { useRemote } from "../../remote";
import { useToast } from "../Toast";
import Icon from "../ui/Icon";

// Settings › Storage of a cloud library (browser and Mac app): which local
// library uploads to it, and whether it takes only that one.
export default function UploadSource({ initial }: { initial: Source }) {
  const { t, lang } = useI18n();
  const toast = useToast();
  const { session } = useRemote();
  const [source, setSource] = useState(initial);
  const [busy, setBusy] = useState(false);
  const canEdit = session?.auth?.type === "passkey" || session?.auth?.type === "token";
  const { binding, single_source: single } = source;
  const when = binding?.last_upload_at ?? binding?.first_bound_at;

  const toggle = async () => {
    setBusy(true);
    try {
      setSource(await storageApi.setSingleSource(!single));
    } catch (e) {
      toast(t("us_failed", { msg: (e as Error).message }));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="settings-group">
      <h4>{t("us_title")}</h4>
      <div className="rm-rows">
        <div className="rm-row">
          <Icon name="cloudUpload" size="sm" />
          <div className="rm-row-text">
            <b>
              {binding
                ? t("us_source", {
                    source: [
                      binding.library_name,
                      binding.host_name,
                      when &&
                        new Date(when).toLocaleDateString(lang, { month: "short", day: "numeric" }),
                    ]
                      .filter(Boolean)
                      .join(" · "),
                  })
                : t("us_none")}
            </b>
            <span>{t(binding ? "us_source_b" : "us_none_b")}</span>
          </div>
        </div>
        <div className="rm-row">
          <Icon name="lock" size="sm" />
          <div className="rm-row-text">
            <b>{t("us_single_t")}</b>
            <span>{t(single ? "us_single_b" : "us_single_off_b")}</span>
          </div>
          <button
            type="button"
            role="switch"
            aria-checked={single}
            aria-label={t("us_single_t")}
            className={`switch${single ? " on" : ""}`}
            disabled={busy || !canEdit}
            onClick={() => void toggle()}
          >
            <span className="switch-track">
              <span className="switch-knob" />
            </span>
          </button>
        </div>
      </div>
      <p className="muted small m-0 settings-note">{t("us_one_way")}</p>
    </div>
  );
}
