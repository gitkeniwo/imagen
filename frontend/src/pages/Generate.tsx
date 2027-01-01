import { useCallback, useEffect, useRef, useState } from "react";
import { Prefill } from "../App";
import {
  ImageRow,
  MAX_TASK_ATTEMPTS,
  MODEL_LABELS,
  normalizeModelId,
  OUTPUT_FORMATS,
  QueueTask,
  TaskSpec,
} from "../api";
import { ComposerDraft, WorkspaceRecord } from "../composerDraft";
import { useI18n } from "../i18n";
import { useProviders } from "../useProviders";
import Popover from "../components/ui/Popover";
import ReferenceTray from "../components/ReferenceTray";
import QueueList from "../components/QueueList";
import LibraryPickerModal from "../components/LibraryPickerModal";
import { useSeries } from "../seriesStore";
import { AttemptsStepper, ComposerParams, Switch } from "../components/ComposerControls";
import { Button, IconButton } from "../components/ui/Button";
import Icon from "../components/ui/Icon";
import Sheet from "../components/ui/Sheet";
import CloudIndicator from "../components/CloudIndicator";
import { RemoteChip } from "../components/RemoteIndicator";
import appIcon from "../assets/app-icon.png";
import { useRemote } from "../remote";
import ComposerTabs from "../components/ComposerTabs";

const ATTEMPTS_KEY = "imagen-task-attempts";

export default function Generate({
  tray,
  draft,
  workspaces,
  activeId,
  workspaceLimit,
  composerUndocked,
  onSelectWorkspace,
  onCreateWorkspace,
  onDuplicateWorkspace,
  onRenameWorkspace,
  onCloseWorkspace,
  updateDraft,
  clearComposer,
  prefill,
  consumePrefill,
  addManyToTray,
  bindTray,
  trayIds,
  onRemoveFromTray,
  removeFromTray,
  moveInTray,
  keyConfigured,
  queue,
  enqueue,
  onSaveDraft,
  removeTask,
  abortTask,
  resumeTask,
  clearDone,
  onReuseTask,
  onReuseGenerateTask,
  onSaveQueueTaskAsDraft,
  onSetTaskMarker,
  onOpenViewer,
  concurrency,
  setConcurrency,
  maxConcurrency,
  phone = false,
}: {
  tray: ImageRow[];
  draft: ComposerDraft;
  workspaces: WorkspaceRecord[];
  activeId: string;
  workspaceLimit: number;
  composerUndocked: boolean;
  onSelectWorkspace: (id: string) => void;
  onCreateWorkspace: () => boolean;
  onDuplicateWorkspace: (id: string) => boolean;
  onRenameWorkspace: (id: string, name: string) => void;
  onCloseWorkspace: (id: string) => boolean;
  updateDraft: (patch: Partial<ComposerDraft>) => void;
  clearComposer: () => void;
  prefill: Prefill | null;
  consumePrefill: () => void;
  addManyToTray: (imgs: ImageRow[]) => void;
  bindTray: () => (imgs: ImageRow[]) => void;
  trayIds: number[];
  onRemoveFromTray: (img: ImageRow) => void;
  removeFromTray: (id: number) => void;
  moveInTray: (from: number, to: number) => void;
  keyConfigured: boolean;
  queue: QueueTask[];
  enqueue: (task: TaskSpec, count?: number) => void;
  onSaveDraft: (task: TaskSpec) => Promise<boolean>;
  removeTask: (id: string) => void;
  abortTask: (id: string) => void;
  resumeTask?: (id: string) => void;
  clearDone: () => void;
  onReuseTask: (task: QueueTask) => void;
  onReuseGenerateTask: (task: QueueTask) => void;
  onSaveQueueTaskAsDraft: (task: QueueTask, move: boolean) => void;
  onSetTaskMarker: (id: string, color: import("../api").MarkerColor | null) => void;
  onOpenViewer: (img: ImageRow, list: ImageRow[]) => void;
  concurrency: number;
  setConcurrency: (n: number) => void;
  maxConcurrency: number;
  phone?: boolean;
}) {
  const { t } = useI18n();
  const [saveOpen, setSaveOpen] = useState(false);
  const { conn, remote, session } = useRemote();
  const isCloud = session?.kind === "cloud";
  const {
    enabled: enabledProviders,
    isReady,
    loaded: catalogLoaded,
    spec: specOf,
  } = useProviders();
  // The draft itself lives in App so one place owns loading/saving it.
  const {
    prompt,
    provider,
    model,
    aspectRatio,
    resolution,
    format,
    tagIds,
    skipIfPrecedingSucceeds,
    seriesId,
  } = draft;
  const setSeriesId = (id: number | null) => updateDraft({ seriesId: id });
  const seriesStore = useSeries();
  const seriesNode = seriesStore.node(seriesId);
  const seriesArchived = !!seriesStore.get(seriesId)?.archived;
  const setPrompt = (v: string) => updateDraft({ prompt: v });
  const setProvider = (v: TaskSpec["provider"]) => updateDraft({ provider: v });
  const setModel = (v: string) => updateDraft({ model: v });
  const setAspectRatio = (v: string) => updateDraft({ aspectRatio: v });
  const setResolution = (v: string) => updateDraft({ resolution: v });
  const setFormat = (v: string) => updateDraft({ format: v });
  const setTagIds = (ids: number[]) => updateDraft({ tagIds: ids });
  const setSkipIfPrecedingSucceeds = (v: boolean) =>
    updateDraft({ skipIfPrecedingSucceeds: v });
  const [pickingRefs, setPickingRefs] = useState(false);
  const [optionsOpen, setOptionsOpen] = useState(false);
  const [clearOpen, setClearOpen] = useState(false);
  const composerRef = useRef<HTMLDivElement>(null);
  const promptRef = useRef<HTMLTextAreaElement>(null);
  // The upload bar sits on top of the dock, whose height varies (a warning
  // line above the button): publish how far up from the window it reaches.
  const dockRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const dock = dockRef.current;
    if (!dock) return;
    const publish = () => {
      // Hidden while another tab is showing: keep the last real value.
      if (!dock.offsetHeight) return;
      const reach = window.innerHeight - dock.getBoundingClientRect().top;
      document.documentElement.style.setProperty("--phone-dock-reach", `${Math.round(reach)}px`);
    };
    const observer = new ResizeObserver(publish);
    observer.observe(dock);
    window.addEventListener("resize", publish);
    return () => {
      observer.disconnect();
      window.removeEventListener("resize", publish);
    };
  }, [phone]);
  const createWorkspaceAndFocus = () => {
    const created = onCreateWorkspace();
    if (created) {
      window.setTimeout(() => promptRef.current?.focus(), 0);
    }
    return created;
  };
  // "Try up to N times": one submit enqueues N copies of the task as a retry
  // group (copies 2..N are auto-skip, so the first success cancels the rest).
  const [attempts, setAttempts] = useState(() => {
    const raw = Number(localStorage.getItem(ATTEMPTS_KEY));
    return Number.isInteger(raw) && raw >= 1 && raw <= MAX_TASK_ATTEMPTS
      ? raw
      : 1;
  });

  useEffect(() => {
    localStorage.setItem(ATTEMPTS_KEY, String(attempts));
  }, [attempts]);

  // Apply a "reuse" prefill coming from the History tab (or the queue).
  useEffect(() => {
    if (prefill) {
      updateDraft({
        prompt: prefill.prompt,
        provider: prefill.provider,
        model: normalizeModelId(prefill.model),
        ...(prefill.aspectRatio ? { aspectRatio: prefill.aspectRatio } : {}),
        ...(prefill.resolution ? { resolution: prefill.resolution } : {}),
      });
      consumePrefill();
    }
  }, [prefill, consumePrefill, updateDraft]);

  const spec = specOf(provider, model);
  const hasResolution = (spec?.resolutions.length ?? 0) > 0;
  const canSubmit = keyConfigured && (!!prompt.trim() || tray.length > 0);
  const providerLabel = t(`provider_short_${provider}`);
  const generateLabel =
    conn === "lost"
      ? t("remote_waiting")
      : attempts > 1
        ? t("generate_n", { n: attempts })
        : t("generate");
  const openProviderSettings = () => {
    window.dispatchEvent(
      new CustomEvent("imagen:open-settings", {
        detail: `providers:${provider}`,
      }),
    );
  };

  // Phone summary line: "Pro · 1K · JPG · 1:1" (resolution only when the model
  // has one), prefixed with the provider once more than one is on.
  const modelShort = (spec?.label ?? MODEL_LABELS[model] ?? model)
    .replace(/\s*\(.*\)$/, "")
    .replace(/^Nano Banana (?=\S)/, "");
  const formatLabel = OUTPUT_FORMATS.find((f) => f.id === format)?.label ?? format;
  const providerShort = enabledProviders.length > 1 ? providerLabel : null;
  const optionsSummary = [
    providerShort,
    modelShort,
    hasResolution ? resolution : null,
    formatLabel,
    aspectRatio,
    seriesNode?.name ?? null,
  ]
    .filter(Boolean)
    .join(" · ");

  const currentTask = (): TaskSpec => ({
    prompt,
    provider,
    model,
    aspectRatio,
    resolution: hasResolution ? resolution : null,
    format,
    inputs: [...tray],
    outputImages: [],
    tagIds: [...tagIds],
    skipIfPrecedingSucceeds,
    seriesId,
  });

  // Submit: snapshot the composer into the queue. Keep the prompt in place so
  // repeated generations and small edits don't require retyping it.
  const submit = () => {
    enqueue(currentTask(), attempts);
  };

  const useAsRef = useCallback(
    (img: ImageRow) => addManyToTray([img]),
    [addManyToTray],
  );

  return (
    <div className={phone ? "composer-phone phone-page" : undefined}>
      {phone && (
        <header className="phone-head">
          <img className="phone-logo" src={appIcon} alt="" />
          <h1>{t("tab_generate")}</h1>
          {isCloud ? <CloudIndicator /> : remote ? <RemoteChip /> : null}
          <Popover
            fixed
            align="end"
            open={saveOpen}
            onClose={() => setSaveOpen(false)}
            panelClassName="confirm-bubble"
            panelProps={{ role: "dialog", "aria-label": t("save_draft") }}
            trigger={
              <IconButton
                icon="archive"
                label={t("save_draft")}
                aria-expanded={saveOpen}
                onClick={() => setSaveOpen((v) => !v)}
              />
            }
          >
            <p>{t("save_draft_confirm")}</p>
            <div className="confirm-bubble-actions">
              <Button size="sm" onClick={() => setSaveOpen(false)}>
                {t("cancel")}
              </Button>
              <Button
                size="sm"
                variant="primary"
                onClick={() => {
                  setSaveOpen(false);
                  onSaveDraft(currentTask());
                }}
              >
                {t("save_draft")}
              </Button>
            </div>
          </Popover>
        </header>
      )}
      <div
        className={
          phone
            ? "phone-body composer-phone-body"
            : `panel composer${composerUndocked ? "" : " docked"}`
        }
        ref={composerRef}
      >
        <div className={phone ? "composer-phone-card" : "composer-input"}>
          {phone && (
            <ComposerTabs
              phone
              workspaces={workspaces}
              activeId={activeId}
              limit={workspaceLimit}
              undocked={false}
              onSelect={onSelectWorkspace}
              onCreate={createWorkspaceAndFocus}
              onDuplicate={onDuplicateWorkspace}
              onRename={onRenameWorkspace}
              onClose={onCloseWorkspace}
            />
          )}
          <ReferenceTray
            compact
            phone={phone}
            dropTarget={composerRef}
            tray={tray}
            onAdd={addManyToTray}
            bindUploadTarget={bindTray}
            onRemove={removeFromTray}
            onMove={moveInTray}
            onPickLibrary={() => setPickingRefs(true)}
            onOpen={(img) => onOpenViewer(img, tray)}
          />
          <div className="composer-prompt-wrap">
            <textarea
              ref={promptRef}
              className="composer-prompt"
              aria-label={t("prompt")}
              value={prompt}
              onChange={(e) => setPrompt(e.target.value)}
              onKeyDown={(e) => {
                // Cmd/Ctrl+Enter enqueues, same as the generate button.
                if ((e.metaKey || e.ctrlKey) && e.key === "Enter" && canSubmit) {
                  e.preventDefault();
                  submit();
                }
              }}
              placeholder={t("prompt_placeholder")}
            />
            <div className="composer-clear-wrap">
              <Popover
                fixed
                align="end"
                open={clearOpen}
                onClose={() => setClearOpen(false)}
                panelClassName="confirm-bubble"
                panelProps={{ role: "dialog", "aria-label": t("composer_clear") }}
                trigger={
                  <IconButton
                    icon="clear"
                    label={t("composer_clear")}
                    aria-expanded={clearOpen}
                    disabled={prompt === "" && tray.length === 0}
                    onClick={() => setClearOpen((v) => !v)}
                  />
                }
              >
                <p>{t("composer_clear_confirm")}</p>
                <div className="confirm-bubble-actions">
                  <Button size="sm" onClick={() => setClearOpen(false)}>
                    {t("cancel")}
                  </Button>
                  <Button
                    size="sm"
                    variant="danger"
                    onClick={() => {
                      setClearOpen(false);
                      clearComposer();
                      // Let the popover unmount before moving focus back.
                      window.setTimeout(() => promptRef.current?.focus(), 0);
                    }}
                  >
                    {t("composer_clear")}
                  </Button>
                </div>
              </Popover>
            </div>
          </div>
          {phone && (
            <div className="composer-phone-optrow">
              <button
                type="button"
                className="composer-phone-optbtn"
                aria-haspopup="dialog"
                aria-expanded={optionsOpen}
                onClick={() => setOptionsOpen(true)}
              >
                <Icon name="editSettings" size="sm" />
                <span>{optionsSummary}</span>
                <Icon name="chevronDown" size="sm" />
              </button>
            </div>
          )}
        </div>
        {!phone && (
          <>
            <ComposerParams
              provider={provider}
              model={model}
              setProvider={setProvider}
              setModel={setModel}
              aspectRatio={aspectRatio}
              setAspectRatio={setAspectRatio}
              resolution={resolution}
              setResolution={setResolution}
              format={format}
              setFormat={setFormat}
              tagIds={tagIds}
              setTagIds={setTagIds}
              seriesId={seriesId}
              setSeriesId={setSeriesId}
            />
            <div className="composer-foot">
              <AttemptsStepper attempts={attempts} setAttempts={setAttempts} />
              <Switch
                checked={skipIfPrecedingSucceeds}
                onChange={setSkipIfPrecedingSucceeds}
                label={t("skip_switch")}
                title={t("skip_if_preceding_succeeds_title")}
              />
              <div className="spacer" />
              {catalogLoaded && !isReady(provider) && (
                isCloud ? (
                  <span className="muted small cloud-no-gen-note">
                    {t("cloud_no_credentials_banner")}
                  </span>
                ) : (
                  <button
                    type="button"
                    className="provider-missing-link"
                    onClick={openProviderSettings}
                  >
                    {t("provider_not_set_up_link", { provider: providerLabel })}
                  </button>
                )
              )}
              <Button icon="saveDraft" onClick={() => onSaveDraft(currentTask())} title={t("save_draft_hint")}>
                {t("save_draft")}
              </Button>
              <button
                type="button"
                className="primary composer-generate"
                aria-label={generateLabel}
                onClick={submit}
                disabled={!canSubmit}
                title={
                  isCloud && catalogLoaded && !isReady(provider)
                    ? t("cloud_no_credentials_banner")
                    : t("submit_shortcut_hint")
                }
              >
                {generateLabel}
                {conn !== "lost" && <kbd className="kbd">⌘↵</kbd>}
              </button>
              {seriesNode && (
                <span
                  className={`series-next-hint${seriesArchived ? " archived" : ""}`}
                  title={t("series_next_hint_title")}
                >
                  {seriesArchived && <Icon name="archive" size="sm" />}
                  <span className="series-next-hint-text">
                    {t("series_next_hint", { n: seriesNode.next_seq, name: seriesNode.name })}
                  </span>
                </span>
              )}
            </div>
          </>
        )}

        {phone && (
          <QueueList
            phone
            queue={queue}
            onRemove={removeTask}
            onAbort={abortTask}
            onResume={resumeTask}
            onClearDone={clearDone}
            onUseAsRef={useAsRef}
            trayIds={trayIds}
            onRemoveFromTray={onRemoveFromTray}
            onReuse={onReuseTask}
            onReuseGenerate={onReuseGenerateTask}
            onSaveDraft={onSaveQueueTaskAsDraft}
            onSetMarker={onSetTaskMarker}
            onOpenViewer={onOpenViewer}
            concurrency={concurrency}
            setConcurrency={setConcurrency}
            maxConcurrency={maxConcurrency}
          />
        )}
      </div>

      {phone && (
        <>
          <div className="phone-dock" ref={dockRef}>
            {catalogLoaded && !isReady(provider) && (
              isCloud ? (
                <span className="phone-dock-note muted small">
                  {t("cloud_no_credentials_banner")}
                </span>
              ) : (
                <button
                  type="button"
                  className="phone-dock-note provider-missing-link"
                  onClick={openProviderSettings}
                >
                  {t("provider_not_set_up_link", { provider: providerLabel })}
                </button>
              )
            )}
            <AttemptsStepper attempts={attempts} setAttempts={setAttempts} />
            <button
              type="button"
              className="primary composer-generate phone-generate"
              aria-label={generateLabel}
              onClick={submit}
              disabled={!canSubmit}
              title={
                isCloud && catalogLoaded && !isReady(provider)
                  ? t("cloud_no_credentials_banner")
                  : t("submit_shortcut_hint")
              }
            >
              <Icon name="generated" size="sm" />
              {generateLabel}
            </button>
          </div>
          {optionsOpen && (
            <Sheet
              title={t("phone_options")}
              onClose={() => setOptionsOpen(false)}
              footer={
                <Button
                  variant="primary"
                  className="phone-sheet-done"
                  onClick={() => setOptionsOpen(false)}
                >
                  {t("done")}
                </Button>
              }
            >
              <ComposerParams
                provider={provider}
                model={model}
                setProvider={setProvider}
                setModel={setModel}
                aspectRatio={aspectRatio}
                setAspectRatio={setAspectRatio}
                resolution={resolution}
                setResolution={setResolution}
                format={format}
                setFormat={setFormat}
                tagIds={tagIds}
                setTagIds={setTagIds}
                seriesId={seriesId}
                setSeriesId={setSeriesId}
              />
              <Switch
                checked={skipIfPrecedingSucceeds}
                onChange={setSkipIfPrecedingSucceeds}
                label={t("skip_switch")}
                title={t("skip_if_preceding_succeeds_title")}
              />
            </Sheet>
          )}
        </>
      )}

      {pickingRefs && (
        <LibraryPickerModal
          mode="multi"
          onPick={(img) => addManyToTray([img])}
          pickedIds={tray.map((img) => img.id)}
          onUnpick={(img) => removeFromTray(img.id)}
          onClose={() => setPickingRefs(false)}
        />
      )}

      {!phone && (
        <QueueList
          queue={queue}
          onRemove={removeTask}
          onAbort={abortTask}
          onResume={resumeTask}
          onClearDone={clearDone}
          onUseAsRef={useAsRef}
          trayIds={trayIds}
          onRemoveFromTray={onRemoveFromTray}
          onReuse={onReuseTask}
          onReuseGenerate={onReuseGenerateTask}
          onSaveDraft={onSaveQueueTaskAsDraft}
          onSetMarker={onSetTaskMarker}
          onOpenViewer={onOpenViewer}
          concurrency={concurrency}
          setConcurrency={setConcurrency}
          maxConcurrency={maxConcurrency}
        />
      )}
    </div>
  );
}
